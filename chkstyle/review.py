r"""Collect and triage `chkstyle --smells` and `--metrics` findings without importing reviewed code (design, maintainability, and risk).

notation: /why

### Workflow and scopes

- groups: separate `design` (what work can disappear?), `maintainability` (how hard to follow?), and `risk` (how much depends on it; `--metrics --group risk` only); trace producer → function → callers; question requirements and what breaks; simplify the system, not the warning count
- scopes: under fastship (`ship.toml` or `[tool.fastship]`), only `ship-path` notebooks join the import graph; non-exported cells and non-`default_exp` notebooks under `ship-path` carry `example=1` (measured, skipped by `--smells`), while standalone notebooks outside `ship-path` stay `example=0`; test paths carry `test=1`; pass all paths together for a full import graph (`ignore` filters diagnostics, not `--metrics` columns)
- workspace risk: `workspace_callers`, `external_callers`, `caller_repos` count syntactic candidates. Blank = unknown; zero does not exclude callbacks, tests or lessons
- workspace smells: inspect the caller sites before inlining a private helper, moving an API, dropping defaults or narrowing inputs. Cross-repo duplicates compare statement runs in the supplied paths, not every indexed checkout

### Smells

- `data-munging` and `accumulator-loop`: fix the input first — structured producer output or reusing/extending a parser often removes both (`f'{path}: {n}'` → return `(path, n)`, format at display; CLI or `ls -l` → API, `--json`, or `stat()`); check what the consumer actually needs (a narrow check can skip parsing or tree-building); inspect loop bodies for latent bugs before converting; name and test multi-step per-item work; filtering invalid records ≠ rejecting batch
- syntax edits and streams: replace AST spans (`PySource` + `replace_spans`), not line slices (preserves indentation, CRLF, adjacent code, comments); advance with iterators or cursors instead of slicing remaining text in loops
- `repeated-discovery`: caller+callee and multi-hop sibling calls on one binding (`max_argument_helpers` is metric-only); also check method calls and cross-module reads missed by module-local analysis; verify mutually exclusive branches and intervening writes before sharing
- `duplicate-fragment` and `repeated-dispatch`: check whether both APIs are needed; scan siblings for copies with renamed variables; check whether repeated `if`/`match` chains drifted on edge cases
- `unused-default` and `constant-option`: private helpers only; non-exported cells in the same `default_exp` notebook veto `unused-default` without counting as callers; dropping a default can eliminate fallback code, but check other modules, partials, callbacks, tests, and lessons first (`callers == 0` ≠ dead code)
- `unused-parameter`: defaulted non-`_` parameters on non-stub functions and methods (including `@patch`, `@delegates`, `__init__`); skips bare `store_attr()`/`locals()`/frame calls, protocol dunders, dispatch/route/CLI/magic decorators, sibling `@patch` protocols, nested functions, and callback-referenced module functions; distinguish a dropped-argument bug (forgotten forwarding or hardcoded fallback) from a compatibility or override contract before deleting or wiring it in
- `data-clump` and `long-parameter-list`: compare real calls, group by state lifetime — forwarding wrapper → `@delegates` (watch positional callers, `inspect.signature()`, `docments()`); state reused across calls → small private class or methods on existing owner; one-operation context → local closure; keep per-action options as arguments
- `feature-envy`: methods only (`@patch`, `@patch_to`, attached methods), foreign data attributes excluding calls; move only when the foreign type owns the concept (adapters and transforms may stay)
- `disconnected-methods` and `split_score`: trace object ownership, helper-mediated state, and cleanup lifecycles before splitting    /missing links ≠ separate responsibilities
- `god-class` and `data-class`: check where mutable state lives (especially with `feature-envy`); `wmc` includes `__init__`/`@classmethod` factories while `behavioral_wmc` excludes them — divergence can expose bugs in factory-heavy classes
- `import-cycle` and `package-cycle`: static cycles (with component size) need not fail at runtime (barrel re-exports, native bindings)
- maintainability (`cognitive-complexity`, `long-loop`, `deep-nesting`, `long-function`): separate conversion from state or I/O, flatten with guards, name per-item helpers
- system craft: necessary work ≠ justified implementation (check callers for repeated work, lost structure, missing APIs); eliminate transforms callers undo (`''.join(render(...))` everywhere → return `str`); prefer improving a nearly-fitting tool upstream
- APIs and formats: design shared APIs from callers (unify accidental differences before adding options; keep policy local); consider replacing custom formats with standard ones (weigh hand editing, comment preservation, migration)
- verification: check what requirement each test protects (tests can encode accidents); verify combined edits (`d[k,]` ≠ `d[k]`), required or skipped unread parameters against bodies, and orphaned private helper contracts after migrating a primary caller

### Metrics

- scores (`review_score`, `impact_score`, `split_score`, `maintainability_proxy`): review leads, not calibrated defect probabilities; blank CSV cells = unavailable or inapplicable, not zero
- rank production separately: filter `example==0` and `test==0` before ranking `abc`, Halstead, `maintainability_proxy`, or `long-function`    /tests dominate raw rankings
- unflagged leads: sample lowest production `maintainability_proxy`, highest `abc`, and diverging correlated scores; check whether already flagged elsewhere or just declaration boilerplate
- columns: `abc` = Assignments (transforms), Calls (orchestrators), Conditions (decisions); `fan_in` and `impact_score` reflect reuse and verification risk, not a reason to split
"""
import ast, math
from pathlib import Path
from fastcore.project import find_pkg_path, project_root
from . import core, methods, calls, classes, clones, dependencies

_defs = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)

def _is_test_path(path):
    "True for paths under a test directory or named as test/pytest files."
    p = Path(path)
    if any(part.lower() in ('tests', 'test', '__tests__') for part in p.parent.parts): return True
    stem = p.stem.lower()
    if stem=='conftest' or stem.startswith('test_'): return True
    return stem.endswith('_test') and not (p.suffix=='.ipynb' and stem.removesuffix('_test').rstrip('abcdefghijklmnopqrstuvwxyz').isdigit())

def _ship_dir(p, root, data, project):
    "Return fastship content directory when `p` belongs to a fastship project, else None."
    st = core.find_file_parents('ship.toml', p)
    if st and (not project or st.is_relative_to(root)):
        cfg = (st/'ship.toml').read_toml()
        return (st / (cfg.get('ship-path') or cfg.get('ship_path') or 'ship')).resolve()
    if project and isinstance(fs := (data.get('tool') or {}).get('fastship'), dict):
        return (root / (fs.get('ship-path') or fs.get('ship_path') or 'ship')).resolve()

def _module_name(path):
    p = Path(path)
    parts = [p.stem]
    for d in p.resolve().parents:
        if not (d/'__init__.py').is_file(): break
        parts.insert(0, d.name)
    return '.'.join(parts)

def _scores(r):
    "Example rankings for review, not fitted defect probabilities."
    if r['kind']=='function':
        c = r['complexity']
        r['impact_score'] = c * (1+r['callers'])
        sizes = (c/25, r['nesting']/4, r['parameters']/5, r['statements']/50, r['abc']/30)
        r['review_score'] = round(100 * sum(min(1, x) for x in sizes)/len(sizes), 2)
        penalty = 5.2*math.log(max(1, r['volume'])) + .23*c + 16.2*math.log(r['lines'])
        r['maintainability_proxy'] = round(max(0, 100*(171-penalty)/171), 2)

class Review:
    "Analyze each module as a unit. Locations stay relative to their original file or notebook cell."
    def __init__(self):
        self.issues, self.rows, self.modules, self.origins = [], {}, {}, {}

    def emit(self, rule, msg, node, *evidence, points=None, lines=()):
        ctx = self.origins[node]
        lineno = getattr(node, 'lineno', 1)
        if lineno in ctx.suppressed: return
        local, refs, ids = list(lines), {}, {}
        for other in evidence:
            src = self.origins[other]
            n = getattr(other, 'lineno', 1)
            if n in src.suppressed: continue
            if src is ctx: local.append(n)
            elif src.path==ctx.path: ids.setdefault(src.cell_id, n)
            else: refs.setdefault(src.path, n)
        if refs or ids:
            msg += ' See ' + ', '.join(f'{k}:{n}' for k,n in (*refs.items(), *ids.items()))
        points = points or {}
        nums = sorted({lineno, *local, *points} - ctx.suppressed)
        scores = {n: "".join(f"+{cost}" for cost in points.get(n, ())) for n in nums}
        self.issues.append(core.Issue(rule, ctx.path, lineno, msg, [ctx.lines[n-1] for n in nums],
            cell_id=ctx.cell_id, context_ids=tuple(ids), _nb=ctx.nb, _source=ctx.src.text, _evidence=scores))

    def add(self, contexts, name, *, example=False, register=True, examples=()):
        if not contexts: return
        tree = ast.Module([s for ctx in contexts for s in ctx.tree.body], type_ignores=[])
        if name and register and not example: self.modules[name] = tree
        if not name: name = Path(contexts[0].path).stem
        rows = {}
        emit = (lambda *a, **kw: None) if example else self.emit
        def register_row(node, ctx, kind, qualname):
            rows[node] = dict(path=ctx.path, cell_id=ctx.cell_id, lineno=getattr(node, 'lineno', 1), kind=kind,
                name=qualname, module=name, example=int(example), test=int(_is_test_path(ctx.path)), longest_loop=0, accumulators=0)

        def visit(node, ctx, owner, prefix):
            self.origins[node] = ctx
            if isinstance(node, _defs):
                owner = node
                register_row(node, ctx, 'class' if isinstance(node, ast.ClassDef) else 'function', prefix + node.name)
                prefix += node.name + '.'
            for child in ast.iter_child_nodes(node): visit(child, ctx, owner, prefix)
            core._base_metrics(ctx, node, rows[owner], emit)

        self.origins[tree] = contexts[0]
        register_row(tree, contexts[0], 'module', name)
        for ctx in contexts: visit(ctx.tree, ctx, tree, '')
        bodies, params = methods.analyze(tree, rows, emit)
        calls.analyze(tree, rows, emit, bodies, params, examples=examples)
        classes.analyze(tree, rows, emit)
        clones.analyze(tree, rows, emit)
        if example: del rows[tree]
        self.rows.update(rows)

    def notebook(self, nb, path):
        if (core.nb_lang(nb) or 'python').lower()!='python': return
        cells,_,name,_ = core._notebook_cells(nb, path)
        p = Path(path).resolve()
        root,data,project = project_root(p)
        ship_dir = _ship_dir(p, root, data, project)
        in_ship = ship_dir is not None and p.is_relative_to(ship_dir)
        if name and project:
            try: pkg = find_pkg_path(root, data)
            except FileNotFoundError: pass
            else: name = f'{pkg.name}.{name}'
        module, examples = [], []
        for cell in cells:
            ctx = cell['ctx']
            if cell['skip'] or ctx is None: continue
            ctx.cell_id, ctx.nb = cell['id'], nb
            ctx.suppressed.update(i for i,(a,b) in enumerate(zip(cell['orig_lines'], ctx.lines), 1) if a!=b)
            if name is not None and not cell['export']:
                self.add([ctx], name, example=True)
                examples.append(ctx.tree)
            else: module.append(ctx)
        self.add(module, name, example=name is None and in_ship, register=ship_dir is None or in_ship, examples=examples)

    def file(self, path):
        if path.endswith('.ipynb'): return self.notebook(core.read_nb(path), path)
        ctx,_ = core._parse_source(core._read_source(path), path)
        if ctx is not None: self.add([ctx], _module_name(path))

    def finish(self, workspace=None, *, smells=True):
        self.packages = dependencies.analyze(self.modules, self.rows, self.emit)
        if workspace is not None:
            try: from nlines import CodeIndex
            except ImportError as e: raise ImportError("Workspace review requires nlines. Install it with pip install nlines.") from e
            idx = CodeIndex(workspace)
            calls.workspace(idx, self.rows, self.emit if smells else None)
            if smells: clones.workspace(self.rows, self.emit, idx.roots())
        return self

    def records(self):
        for node,r in self.rows.items():
            if not isinstance(node, ast.Module) and node.lineno in self.origins[node].suppressed: continue
            _scores(r)
            yield r
            if node in self.packages:
                yield dict(path=r['path'], cell_id=r['cell_id'], lineno=1, kind='package',
                    name=r['name'].removesuffix('.__init__'), test=r['test'], **self.packages[node])
