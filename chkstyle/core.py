r"""Style checker and safe auto-fixer for fast.ai Python and fastship notebook conventions.

Run `chkstyle` from the command line or call `check_source`, `fix_source`, `check_path`, and `fix_path` from Python. Configure rules under `[tool.chkstyle]` in `pyproject.toml` (merged onto `$XDG_CONFIG_HOME/chkstyle/config.toml`), or suppress inline with `# chkstyle: ignore`, `# chkstyle: ignore-node`, `# chkstyle: off`/`on`, and `# chkstyle: skip`.

```{python}
assert check_source("x = 1; y = 2\n", "demo.py")[0].rule == "semicolon"
fixed, n = fix_source("x = 1; y = 2\n", "demo.py", {"semicolon"})
assert fixed == "x = 1\ny = 2\n" and n == 1
```
"""
# - title: Style checker and fixer

import ast, fnmatch, inspect, io, keyword, math, os, re, sys, tokenize, warnings
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from cognitive_complexity.utils.ast import has_recursive_calls, is_decorator, process_node_itself
from fastcore.basics import PrettyString, str2bool
from fastcore.foundation import L
from fastcore.meta import delegates
from fastcore.nbio import CellRow, FoundCells, Notebook, cell_frontmatter, dir_tag, is_export_call, md_frontmatter, mk_cell, nb_lang, prev_line, read_nb, write_nb
from fastcore.pyparse import PySource
from fastcore.tools import replace_spans, view_lines
from pyflakes.checker import Checker, ClassScope, ExportBinding, Importation, ModuleScope, StarImportation
from fastcore.xdg import xdg_config_home
from fastcore.xtras import find_file_parents, md_blocks, trunc_ctr
from rgapi import fd

__all__ = [
    "Issue", "Issues", "user_config", "load_config", "iter_py_files",
    "source_issues", "source_metrics", "metrics", "fix_source", "check_source", "check_file", "fix_file",
    "check_nb", "check_notebook", "fix_nb", "fix_notebook", "check_path", "fix_path",
    "main", "cli", "METRIC_GROUPS", "SUPPORTED_FIX_RULES", "SAFE_FIX_RULES", "RISKY_FIX_RULES",
]

SKIP_DIRS = {".git", ".hg", ".svn", "__pycache__", ".mypy_cache", ".pytest_cache", ".venv", "venv", "dist", "build"}
WRAP_WIDTH = 120
MAX_LINE_LEN = 160
COMBINE_WIDTH = 140  # max length for lines created by joining/condensing
BUILDER_WIDTH = 100
UNUSED_IMPORT_HINT = "remove unused imports; re-exports belong in `__all__` or package `__init__.py`"
NB_EXPORT_KEYS = {"export", "exports", "exporti"}
NB_MIX_EXEMPT_KEYS = {"export", "exports", "exporti", "exec_doc"}
ALL_RULES = "all"
_FSTART, _FEND, _TSTART, _TEND = (getattr(tokenize, n, None) for n in ("FSTRING_START", "FSTRING_END", "TSTRING_START", "TSTRING_END"))
_FSTARTS, _FENDS = {t for t in (_FSTART, _TSTART) if t}, {t for t in (_FEND, _TEND) if t}
STRING_PART_TYPES = {getattr(tokenize, n) for n in ("FSTRING_MIDDLE", "FSTRING_END", "TSTRING_MIDDLE", "TSTRING_END") if hasattr(tokenize, n)}
_LEN_EXEMPT_TOKS = {tokenize.STRING, tokenize.COMMENT} | _FSTARTS | STRING_PART_TYPES
NB_NARRATIVE_RULES = set("too-many-defs long-exported-cell long-example-cell long-implementation-run comment-in-example example-run".split())
MAX_CELL_DEFS, MAX_EXPORT_CELL_LINES, MAX_EXAMPLE_CELL_LINES = 3, 50, 10
MAX_IMPLEMENTATION_SCORE, MAX_EXAMPLE_RUN, MAX_LOOP_LINES = 24, 3, 20
MAX_COGNITIVE_COMPLEXITY = 25
SUPPORTED_FIX_RULES = set("consecutive-short-imports continuation-indent closing-bracket dict-literal hard-wrapped-docstring inefficient-multiline-expression lhs-assignment-annotation multi-line-from-import nested-builder-call nested-generics semicolon single-line-docstring single-statement-body unused-import".split())
RISKY_FIX_RULES = {"unused-import"}
SAFE_FIX_RULES = SUPPORTED_FIX_RULES - RISKY_FIX_RULES
COMPOUND_NODES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try, ast.FunctionDef,
    ast.AsyncFunctionDef, ast.ClassDef)

_CATS = ("safe-fix", "risky-fix", "manual", "narrative")

METRIC_GROUPS = dict(
    design=r'''split_score tcc lcom4 method_groups methods instance_methods fields accessors abstract own_attrs foreign_attrs max_foreign_attrs
atfd cbo abstractness distance cycle_size munging accumulators constant_options unused_defaults unused_parameters data_clumps
max_argument_helpers repeated_discovery repeated_dispatch duplicate_fragments'''.split(),
    maintainability=r'''review_score maintainability_proxy complexity wmc behavioral_wmc nesting longest_loop lines statements returns parameters
positional required abc assignments calls conditions distinct_operators distinct_operands operators operands vocabulary
length volume difficulty effort estimated_bugs'''.split(),
    risk="impact_score callers callees call_sites workspace_callers external_callers caller_repos fan_in fan_out instability".split())

_SMELL_GROUP = {
    **dict.fromkeys(r'''data-munging accumulator-loop constant-option unused-default unused-parameter data-clump repeated-discovery
repeated-dispatch duplicate-fragment feature-envy disconnected-methods god-class data-class import-cycle package-cycle
single-caller external-only workspace-unused-default workspace-constant-option uniform-input workspace-duplicate'''.split(), 'design'),
    **dict.fromkeys("cognitive-complexity long-loop deep-nesting long-function long-parameter-list".split(), 'maintainability')}

def _cat_str(counts): return ", ".join(f"{c}: {counts[c]}" for c in (*_CATS, *METRIC_GROUPS) if counts.get(c))

def _view_group(grp, context, *, before: int = 0, after: int = 0, summary: bool = False,
    lnhashs: bool = False, nums: bool = True, maxlen: int = 180) -> str:
    if context: before = after = context
    first = grp[0]
    if first.cell_id is None:
        if summary: return first.preview(maxlen)
        src = first._source if first._source is not None else _read_source(first.path)
        span = first._evidence or (first.lineno, first.lineno + max(0, len(first.lines)-1))
        lo,hi = max(1, min(span)-before), max(span)+after
        return f"{first._head()}\n{view_lines(_split_source(src)[1], lo, hi, nums=nums, lnhashs=lnhashs)}"
    grp = sorted(grp, key=lambda i: i.lineno)
    heads = [i._head() for i in grp]
    ctx_ids = list(dict.fromkeys(cid for i in grp for cid in i.context_ids if cid != first.cell_id))
    fc = Notebook(first._nb or read_nb(first.path)).find_cells(
        ids=[*ctx_ids, first.cell_id], before=before, after=after, context=0, maxlen=maxlen)
    if summary: return "\n".join([*heads, str(FoundCells(fc, matched={first.cell_id}, maxlen=maxlen))])
    body = [f"{c.id}:{c.cell_type[0]}{dir_tag(c.get('metadata') or {})}:\n{view_lines(c.source, nums=nums, lnhashs=lnhashs)}"
        if c.id == first.cell_id else repr(CellRow(c, maxlen, kind="context")) for c in fc]
    return "\n".join([*heads, *body])

@dataclass
class Issue:
    "A single style violation with an optional safe source edit."
    rule: str                                 # Rule identifier (e.g. `"semicolon"`, `"hard-wrapped-docstring"`)
    path: str                                 # File path label (without `:cell[id]`)
    lineno: int                               # 1-based line number of the violation
    msg: str                                  # Human-readable message with optional hint
    lines: list[str]                          # Offending source lines shown in diagnostics
    edit: tuple[tuple[int,int], str] | None = None  # Optional `((start, end), replacement)` safe fix
    cell_id: str | None = None                # Notebook cell identifier (`None` for Python files)
    context_ids: tuple[str, ...] = ()         # Related/preceding cell identifiers for cross-cell rules
    _nb: object = field(default=None, repr=False, compare=False)
    _source: str | None = field(default=None, repr=False, compare=False)
    _evidence: dict[int, str] | None = field(default=None, repr=False, compare=False)

    @property
    def category(self) -> str:
        if self.rule in NB_NARRATIVE_RULES: return "narrative"
        if self.edit is None: return "manual"
        return "safe-fix" if self.rule in SAFE_FIX_RULES else "risky-fix" if self.rule in RISKY_FIX_RULES else "manual"

    @property
    def group(self):
        "Review group of a smell, or None for an ordinary style issue."
        return _SMELL_GROUP.get(self.rule)

    @property
    def loc(self) -> str: return f"{self.path}:cell[{self.cell_id}]" if self.cell_id else self.path

    def preview(self, maxlen: int = 180) -> str:
        "Compact one-line summary preview of this issue."
        pre = f"{self.path}:{self.cell_id}:{self.lineno}" if self.cell_id else f"{self.path}:{self.lineno}"
        return prev_line("\n".join(self.lines), maxlen, f"{pre} [{self.rule}]", " ")

    def _head(self, show_rule=True) -> str:
        rule = f"[{self.rule}] " if show_rule else ""
        if self.group: rule = f"[{self.group}] {rule}"
        return f"# {self.loc}:{self.lineno}: {rule}{self.msg}"

    def __repr__(self) -> str: return "\n".join([self._head(), *self.lines])

    def compact(self, show_rule=True) -> PrettyString:
        "Show the CLI snippet, numbering contributing lines for design smells and abbreviating long excerpts."
        lines = self.lines
        if self._evidence:
            width = max(map(len, self._evidence.values()))
            lines = [f"{n:4d} {score:{width}} {line}" for (n,score),line in zip(self._evidence.items(), lines)]
        lines = trunc_ctr(lines, 11, marker=lambda n: [f"... ({n} lines omitted)"])
        return PrettyString("\n".join([self._head(show_rule), *lines]))

    @delegates(_view_group)
    def view(self, context: int = 0, **kwargs) -> PrettyString:
        "Show this issue with full cell or file lines and optional surrounding context."
        return PrettyString(_view_group([self], context, **kwargs))

class Issues(L):
    "Collection of `Issue` objects with compact preview display, `.summary()`, and `.view()`."
    def __init__(self, items=(), *, file_roots: dict[str, str] | None = None, multi_root: bool = False, maxlen: int = 180):
        super().__init__(list(items or ()), use_list=True)
        self.file_roots, self.multi_root, self.maxlen = file_roots, multi_root, maxlen

    def _new(self, items, *args, **kwargs): return type(self)(items, file_roots=self.file_roots, multi_root=self.multi_root, maxlen=self.maxlen)

    def show(self, maxlen: int | None = None, rows: int | None = None) -> PrettyString:
        "Compact preview rows plus category totals."
        out = [i.preview(self.maxlen if maxlen is None else maxlen) for i in (self if rows is None else self[:rows])]
        if rows is not None and len(self) > rows: out.append(f"…({len(self) - rows} more)")
        out.append(f"{len(self)} issue(s) ({_cat_str(Counter(i.group or i.category for i in self))})" if self else "0 issues")
        return PrettyString("\n".join(out))

    def __repr__(self) -> str: return str(self.show(rows=25))

    def summary(self, noun="violation") -> PrettyString:
        "Violation totals by category, rule, and file or root path."
        roots = self.file_roots if self.file_roots is not None else {i.path: i.path for i in self}
        n_files = len(roots)
        if not self: return PrettyString(f"0 {noun}s in {n_files} file(s)")
        by_cat, by_rule, by_group = Counter(), defaultdict(Counter), defaultdict(Counter)
        for i in self:
            cat = i.group or i.category
            by_cat[cat] += 1
            by_rule[i.rule][cat] += 1
            grp = roots.get(i.path, i.path) if self.multi_root else (os.path.relpath(i.path, r) if (r := roots.get(i.path)) and os.path.isdir(r) else i.path)
            by_group[grp][cat] += 1
        out = [f"{len(self)} {noun}(s) in {len({i.path for i in self})}/{n_files} file(s) ({_cat_str(by_cat)})", "", "By rule:"]
        rw = max(len(r) for r in by_rule)
        out += [f"  {sum(rc.values()):4d}  {r:<{rw}}  [{next(iter(rc)) if len(rc) == 1 else _cat_str(rc)}]"
            for r, rc in sorted(by_rule.items(), key=lambda kv: (_SMELL_GROUP.get(kv[0], ''), -sum(kv[1].values()), kv[0]))]
        if self.multi_root or n_files > 1:
            out += ["", "By path:" if self.multi_root else "By file:"]
            gw = max(len(g) for g in by_group)
            out += [f"  {sum(gc.values()):4d}  {g:<{gw}}  ({_cat_str(gc)})" for g, gc in sorted(by_group.items(), key=lambda kv: (-sum(kv[1].values()), kv[0]))]
        return PrettyString("\n".join(out))

    @delegates(_view_group)
    def view(self, context: int = 0, **kwargs) -> PrettyString:
        "Show every issue with full source and optional surrounding context, printing each notebook cell once."
        groups = defaultdict(list)
        for idx,i in enumerate(self): groups[(i.path, i.cell_id) if i.cell_id is not None else idx].append(i)
        return PrettyString("\n\n".join(_view_group(g, context, **kwargs) for g in groups.values()))

@dataclass
class _SourceCtx:
    "Parsed source plus derived checker/fixer state."
    src: PySource; path: str; lines: list[str]; tree: ast.Module; newline: str
    tokens: list; comments: dict[int, str]; suppressed: set[int]; line_infos: dict; class_fields: set; tuple_closers: set
    cell_id: str | None = None
    nb: object = None

    def issue(self, rule: str, lineno: int, msg: str, lines=None, edit=None) -> Issue | None:
        if lineno in self.suppressed: return None
        if lines is None: lines = [self.lines[lineno-1]]
        return Issue(rule, self.path, lineno, msg, lines, edit, _source=self.src.text)

_LIST_KEYS = ("skip_paths", "ignore", "fix", "nb_narrative_skip")

def _norm_keys(cfg: dict) -> dict:
    "Fold hyphenated list keys into underscore spellings."
    cfg = dict(cfg)
    for src, dst in (("skip-paths", "skip_paths"), ("nb-narrative-skip", "nb_narrative_skip")):
        if src in cfg: cfg[dst] = _as_list(cfg.pop(src)) + _as_list(cfg.get(dst))
    return cfg

def _path_matches(path: str, patterns: list[str], root: str) -> bool:
    if not patterns: return False
    rel = _norm_skip(os.path.relpath(os.path.abspath(path), os.path.abspath(root)))
    parts = rel.split("/")
    for pat in patterns:
        if not (p := _norm_skip(pat)): continue
        if fnmatch.fnmatch(rel, p) or rel.startswith(p + "/") or ("/" not in p and any(fnmatch.fnmatch(part, p) for part in parts)): return True
    return False

"""## Configuration and discovery"""


def user_config() -> dict:
    "Load global settings from `$XDG_CONFIG_HOME/chkstyle/config.toml` (`~/.config` by default)."
    p = xdg_config_home() / "chkstyle" / "config.toml"
    return _norm_keys(p.read_toml() if p.is_file() else {})

def load_config(
    root: str = ".", # Project directory containing `pyproject.toml`
) -> dict:           # Merged user and `[tool.chkstyle]` configuration dict
    "Load `[tool.chkstyle]` from `root/pyproject.toml` merged onto `user_config()` (lists concatenate, skip regexes join, scalars override)."
    return _project_config(root)[0]

def _project_config(root):
    p = Path(root) / "pyproject.toml"
    data = p.read_toml() if p.is_file() else {}
    user, proj = user_config(), _norm_keys(data.get("tool", {}).get("chkstyle", {}))
    cfg = {**user, **proj}
    for k in _LIST_KEYS:
        if k in user and k in proj: cfg[k] = _as_list(user[k]) + _as_list(proj[k])
    if user.get("skip-path-re") and proj.get("skip-path-re"): cfg["skip-path-re"] = f"(?:{user['skip-path-re']})|(?:{proj['skip-path-re']})"
    return cfg, data

def _norm_skip(item) -> str:
    norm = os.path.normpath(str(item).strip()).replace(os.sep, "/")
    return "" if norm == "." else norm.removeprefix("./").strip("/")

def iter_py_files(
    root: str,         # Root directory to scan
    skip_path_re=None, # Optional regex matched against normalized relative paths to skip
    skip_paths=None,   # Optional list of path prefixes to skip
):
    "Yield `.py` and `.ipynb` file paths under `root`, respecting `.gitignore` and configured skips."
    if not os.path.isdir(root): return
    skips = [p for item in _as_list(skip_paths) if (p := _norm_skip(item))]
    pat = skip_path_re.pattern if hasattr(skip_path_re, "pattern") else skip_path_re
    root_abs = os.path.abspath(root)
    for path in sorted(fd(root=root, ext=["py", "ipynb"], skip_dir=sorted(SKIP_DIRS | set(skips)), exclude=skips or None, skip_path_re=pat)):
        if path.is_symlink(): continue
        yield os.path.join(root, os.path.relpath(path, root_abs))

def _kw_key(k):
    return isinstance(k, ast.Constant) and isinstance(k.value, str) and k.value.isidentifier() and not keyword.iskeyword(k.value)

def _dict_keyword_keys(node) -> list[str] | None:
    "Dict keys that can be represented as kwargs."
    if not all(map(_kw_key, node.keys)): return
    keys = [k.value for k in node.keys]
    if len(keys) == len(set(keys)): return keys

def _is_docstring_stmt(stmt) -> bool: return isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)

def _span_text(ctx, node):
    start,end = ctx.src.span(node)
    return start,end,ctx.src.text[start:end]

def _get_source_segment(ctx, node) -> str: return _span_text(ctx, node)[2]

def _snippet(seg): return [line.rstrip() for line in io.StringIO(seg, newline="")]

def _segment_lines(ctx, node): return _snippet(_get_source_segment(ctx, node))

def _first_line_indent(lines: list[str], lineno: int | None) -> int:
    if not lineno or not 1 <= lineno <= len(lines): return 0
    return _line_indent(lines[lineno - 1])

def _combined_len(seg_lines: list[str], indent: int) -> int: return sum(len(line.strip()) for line in seg_lines) + indent

def _line_indent(line: str) -> int: return len(line) - len(line.lstrip())

def _is_inefficient_multiline(seg_lines: list[str], indent: int, has_comment: bool) -> bool:
    if has_comment or len(seg_lines) <= 1: return False
    total = _combined_len(seg_lines, indent)
    needed = math.ceil(total / WRAP_WIDTH)
    return needed < len(seg_lines)

def _suite_len(lines: list[str], header_lineno: int | None, stmt_lineno: int | None) -> int | None:
    if not header_lineno or not stmt_lineno: return None
    if header_lineno < 1 or stmt_lineno < 1: return None
    if header_lineno > len(lines) or stmt_lineno > len(lines): return None
    first = lines[header_lineno - 1]
    second = lines[stmt_lineno - 1]
    return len(first.strip()) + 1 + len(second.strip()) + _line_indent(first)

def _find_suite_header(lines: list[str], start: int, stop: int, keyword: str) -> int:
    if start < 1 or stop < 1 or start > len(lines): return stop
    stop = max(1, min(stop, len(lines)))
    for idx in range(start - 1, stop - 2, -1):
        if lines[idx].lstrip().startswith(f"{keyword}:"): return idx + 1
    return stop

def _with_hint(msg: str, hint: str) -> str: return f"{msg} (hint: {hint})"

def _filter_violations(issues: list[Issue], ignored: set[str]) -> list[Issue]:
    "Remove ignored issues."
    if not ignored: return issues
    if ALL_RULES in ignored: return []
    return [i for i in issues if i.rule not in ignored]

def _contains_multiline_str(node) -> bool:
    "Check if node or any descendant is a multiline string."
    for n in ast.walk(node):
        if isinstance(n, ast.Constant) and ((isinstance(n.value, str) and "\n" in n.value) or (isinstance(n.value, bytes) and b"\n" in n.value)): return True
        if isinstance(n, ast.JoinedStr) and any(isinstance(v, ast.Constant) and "\n" in str(v.value) for v in n.values): return True
    return False

def _max_subscript_depth(node, depth: int = 0) -> int:
    if node is None: return depth
    if isinstance(node, ast.Subscript):
        depth += 1
        return max(depth, _max_subscript_depth(node.value, depth), _max_subscript_depth(node.slice, depth))
    depths = [_max_subscript_depth(child, depth) for child in ast.iter_child_nodes(node)]
    return max(depths) if depths else depth

def _class_annassigns(tree) -> set:
    "Annotated assignments in class bodies. These declare fields, so the lhs annotation rule leaves them alone."
    return {stmt for node in ast.walk(tree) if isinstance(node, ast.ClassDef) for stmt in node.body if isinstance(stmt, ast.AnnAssign)}

def _tokenize(source: str, *, partial=False) -> list:
    tokens = []
    try: tokens.extend(tokenize.generate_tokens(io.StringIO(source, newline="").readline))
    except (tokenize.TokenError, IndentationError):
        if not partial: return []
    return tokens

def _line_comments(tokens: list) -> dict[int, str]: return {t.start[0]: t.string for t in tokens if t.type == tokenize.COMMENT}

def _code_widths(lines, tokens):
    widths = list(map(len, lines))
    for tok in tokens:
        if tok.type not in _LEN_EXEMPT_TOKS: continue
        first, start = tok.start
        last, end = tok.end
        if last > len(lines): continue
        for row in range(first, last+1):
            a = start if row==first else 0
            b = end if row==last else len(lines[row-1])
            widths[row-1] -= b - a
    return widths

def _token_line_infos(tokens: list) -> dict:
    "Return line start bracket stack and code tokens."
    infos, stack, fdepth = {}, [], 0
    skip = {tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, tokenize.COMMENT, tokenize.ENDMARKER}
    for tok in tokens:
        row = tok.start[0]
        info = infos.setdefault(row, dict(stack=tuple(stack), tokens=[], newline=False, in_str=fdepth > 0))
        if tok.type == tokenize.NEWLINE: info["newline"] = True
        if tok.type in _FSTARTS: fdepth += 1
        elif tok.type in _FENDS: fdepth = max(0, fdepth - 1)
        if tok.type in skip: continue
        info["tokens"].append(tok)
        if tok.type == tokenize.OP and tok.string in "([{": stack.append(row)
        elif tok.type == tokenize.OP and tok.string in ")]}" and stack: stack.pop()
    return infos

def _import_name(alias, from_import: bool) -> str:
    "Bound name for an import alias."
    if alias.asname: return alias.asname
    return alias.name if from_import else alias.name.split(".", 1)[0]

def _all_args(args) -> list:
    "All arg nodes of a function, including vararg/kwarg."
    return args.posonlyargs + args.args + args.kwonlyargs + [arg for arg in (args.vararg, args.kwarg) if arg]

def _is_all_assign(node, name: str) -> bool:
    return (isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets)
        or isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name) and node.target.id == name)

def _all_exports(tree) -> set[str]:
    "String names exported via top-level `_all_` assignments (fastship notebook convention)."
    return {e.value for node in tree.body if _is_all_assign(node, "_all_") and isinstance(node.value, (ast.List, ast.Tuple))
        for e in node.value.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)}

def _is_main_guard(node) -> bool:
    if not (isinstance(node, ast.If) and isinstance(node.test, ast.Compare)): return False
    if len(node.test.ops) != 1 or not isinstance(node.test.ops[0], ast.Eq): return False
    a, b = node.test.left, node.test.comparators[0]
    return any(isinstance(x, ast.Name) and x.id == "__name__" and isinstance(y, ast.Constant) and y.value == "__main__" for x, y in ((a, b), (b, a)))

def _unused_import_items(tree, path: str, extra_exports: set[str] | None = None) -> list[tuple]:
    "Return unused import `(node, names)` tuples, excluding package `__init__.py` and import-only barrel modules."
    if os.path.basename(path) == "__init__.py": return []
    barrel = lambda n: isinstance(n, (ast.Import, ast.ImportFrom)) or _is_docstring_stmt(n) or _is_all_assign(n, "__all__") or _is_main_guard(n)
    if not path.endswith(".ipynb") and ":cell[" not in path and tree.body and all(barrel(n) for n in tree.body): return []
    by_node = {}
    for scope in Checker(tree, filename=path).deadScopes:
        if isinstance(scope, ClassScope): continue
        ab = scope.get("__all__")
        keep = set(ab.names) if isinstance(ab, ExportBinding) else set()
        if extra_exports and isinstance(scope, ModuleScope): keep.update(extra_exports)
        for v in scope.values():
            if isinstance(v, Importation) and not isinstance(v, StarImportation) and not v.used and v.name not in keep:
                by_node.setdefault(v.source, []).append(v.name)
    return sorted(by_node.items(), key=lambda x: x[0].lineno)

def _standalone_import(ctx, node, seg):
    "A whole-line fix must not overwrite an inline suite, comment or second statement."
    return seg == ctx.lines[node.lineno-1].strip()

def _is_short_single_import(ctx, node):
    return len(node.names)==1 and len(ctx.lines[node.lineno-1])<50 and _standalone_import(ctx, node, _get_source_segment(ctx, node))

def _import_src(aliases): return "import " + ", ".join(map(_alias_src, aliases))

def _should_skip_file(lines: list[str]) -> bool:
    head = "\n".join(lines[:5])
    if "chkstyle: skip" not in head: return False
    tokens = tokenize.generate_tokens(io.StringIO(head).readline)
    try: return any(t.type == tokenize.COMMENT and "chkstyle: skip" in t.string for t in tokens)
    except (tokenize.TokenError, IndentationError): return False

def _skip_cell(cell): return cell.directive("chkstyle") == "skip" or is_export_call(cell.source)

def _suppressed_lines(lines, comments):
    suppressed, off, ignore_next = set(), False, False
    for lineno, line in enumerate(lines, start=1):
        comment = comments.get(lineno, "")
        if "chkstyle: on" in comment:
            off = ignore_next = False
            continue
        if "chkstyle: off" in comment: off = True
        if off: suppressed.add(lineno)
        if "chkstyle: ignore" in comment:
            if line.lstrip().startswith("#"): ignore_next = True
            else: suppressed.add(lineno)
        elif ignore_next and line.strip() and not line.lstrip().startswith("#"):
            suppressed.add(lineno)
            ignore_next = False
    return suppressed

def _node_suppressed_lines(lines, tree, comments):
    "Lines covered by nodes starting on a `chkstyle: ignore-node` line (a comment-only pragma marks the next line)."
    marked = {i + lines[i-1].lstrip().startswith("#") for i,comment in comments.items() if "chkstyle: ignore-node" in comment}
    if not marked: return set()
    spans = [(n.lineno, n.end_lineno) for n in ast.walk(tree) if getattr(n, "lineno", None) in marked and getattr(n, "end_lineno", None)]
    return {i for s, e in spans for i in range(s, e + 1)}

def _line_span(ctx: _SourceCtx, start: int, end: int | None = None) -> tuple[int, int]:
    "Absolute source span for inclusive 1-based line range."
    return ctx.src.offsets[start-1], ctx.src.offsets[end or start]

def _line_body(line): return line.rstrip("\r\n")
def _line_ending(line): return line[len(_line_body(line)):]

def _span_has_comment(ctx: _SourceCtx, start: int, end: int | None = None) -> bool:
    return any(i in ctx.comments for i in range(start, (start if end is None else end) + 1))

def _node_has_comment(ctx: _SourceCtx, node) -> bool: return _span_has_comment(ctx, node.lineno, getattr(node, "end_lineno", node.lineno))

def _disjoint_edits(edits):
    "Defer conflicting fixes to a later pass."
    stop = math.inf
    for span,repl in sorted(edits, key=lambda e:e[0], reverse=True):
        if span[1] > stop: continue
        yield span,repl
        stop = span[0]

def _rule_enabled(rule: str, selected: set[str]) -> bool:
    "Check whether a rule is selected."
    return ALL_RULES in selected or rule in selected

def _all_assign_lines(tree):
    "Line ranges of __all__ assignments (auto-generated by fastship)."
    lines = set()
    for node in ast.iter_child_nodes(tree):
        if _is_all_assign(node, "__all__"): lines.update(range(node.lineno, node.end_lineno + 1))
    return lines

def _read_source(path):
    with Path(path).open(encoding="utf-8", newline="") as f: return f.read()

def _split_source(source):
    src = PySource(source)
    return src, [_line_body(s) for s in src.lines]

def _source_ctx(path: str, src: PySource, lines) -> tuple[_SourceCtx | None, list]:
    "Build source context or syntax issue."
    source = src.text
    try: tree = ast.parse(source, filename=path)
    except SyntaxError as e: return None, [Issue("syntax-error", path, e.lineno or 1, f"syntax error: {e.msg}", [], _source=source)]
    tokens = _tokenize(source)
    comments = _line_comments(tokens)
    suppressed = _suppressed_lines(lines, comments) | _all_assign_lines(tree) | _node_suppressed_lines(lines, tree, comments)
    newline = _line_ending(src.lines[0]) if src.lines else ""
    ctx = _SourceCtx(src, path, lines, tree, newline or "\n", tokens, comments, suppressed,
        _token_line_infos(tokens), _class_annassigns(tree), _tuple_closers(src, tree))
    return ctx, []

def _append_issue(issues: list[Issue], issue: Issue | None):
    if issue is not None: issues.append(issue)

def _alias_src(alias) -> str: return alias.name if alias.asname is None else f"{alias.name} as {alias.asname}"

def _from_import_src(node, names: list | None = None) -> str:
    "Single-line from import source."
    mod = "." * node.level + (node.module or "")
    return f"from {mod} import {', '.join(_alias_src(alias) for alias in (names or node.names))}"

def _comma_pieces(repl: str) -> list[str] | None:
    "Split a single-line expression after commas at the shallowest bracket depth."
    if "\n" in repl: return None
    depth, cols = 0, {}
    for tok,nxt in pairwise(_tokenize(repl)):
        if tok.type != tokenize.OP: continue
        if tok.string in "([{": depth += 1
        elif tok.string in ")]}": depth -= 1
        elif tok.string == "," and depth > 0 and nxt.string not in ")]}": cols.setdefault(depth, []).append(tok.end[1])
    if not cols: return None
    splits = cols[min(cols)]
    return [repl[start:end].strip() for start,end in zip([0] + splits, splits + [len(repl)])]

def _code_len(line: str) -> int:
    return _code_widths([line], _tokenize(line, partial=True))[0]

def _fits_single(line: str, budget: int) -> bool:
    return len(line) <= budget or (_code_len(line) <= budget and (len(line) <= MAX_LINE_LEN or not _comma_pieces(line.rstrip(","))))

def _break_piece(piece, col, indent):
    "Split an oversized piece at its inner commas, retaining its own trailing comma."
    sub = _comma_pieces(piece.removesuffix(","))
    if not sub: return None
    lines = _pack_pieces(sub, col, indent)
    if lines and piece.endswith(","): lines[-1] += ","
    return lines

def _pack_pieces(pieces: list[str], col: int, indent: int) -> list[str] | None:
    pad, lines, cur, budget = " " * (indent + 4), [], "", COMBINE_WIDTH - col
    for i, piece in enumerate(pieces):
        if cur and len(cur) + 1 + len(piece) <= budget:
            cur += " " + piece
            continue
        if cur: lines.append(cur)
        budget = COMBINE_WIDTH - col if i == 0 else COMBINE_WIDTH
        cand = piece if i == 0 else pad + piece
        if _fits_single(cand, budget):
            cur = cand
            continue
        packed = _break_piece(piece, indent + 4, indent + 4) if i else _break_piece(piece, col, indent)
        if not packed: return None
        if i: packed[0] = pad + packed[0]
        lines.extend(packed)
        cur = ""
    if cur: lines.append(cur)
    return lines

def _resplit(repl: str, col: int, indent: int, newline: str) -> str | None:
    "Re-split a too-long one-line expression after shallowest-depth commas, packing lines to `COMBINE_WIDTH`."
    pieces = _comma_pieces(repl)
    if not pieces: return repl if _code_len(repl) <= COMBINE_WIDTH - col else None
    lines = _pack_pieces(pieces, col, indent)
    if not lines: return None
    res = newline.join(lines)
    try: ast.parse(res, mode="eval")
    except SyntaxError: return None
    return res


def _dict_fix_src(ctx, node, keys) -> str | None:
    "Replacement source for an eligible dict literal."
    indent = _first_line_indent(ctx.lines, node.lineno)
    parts = [f"{key}={_get_source_segment(ctx, value).strip()}" for key,value in zip(keys, node.values)]
    res = f"dict({', '.join(parts)})"
    if indent + len(res) <= COMBINE_WIDTH: return res
    return _resplit(res, ctx.src.char_col(node.lineno, node.col_offset), indent, ctx.newline)

_UNBARE_TYPING = {"Annotated", "ClassVar", "Concatenate", "Final", "Literal", "NotRequired",
    "Optional", "ReadOnly", "Required", "TypeGuard", "TypeIs", "Union", "Unpack"}

def _simplify_annotation(node, depth: int = 0):
    "Remove nested generic levels beyond depth 1, returning `None` if stripping would produce an invalid bare typing form."
    if isinstance(node, ast.Subscript):
        if depth >= 1:
            if (getattr(node.value, "id", None) or getattr(node.value, "attr", None)) in _UNBARE_TYPING: return None
            return _simplify_annotation(node.value, depth)
        val, slc = _simplify_annotation(node.value, depth), _simplify_annotation(node.slice, depth + 1)
        if val is None or slc is None: return None
        return ast.copy_location(ast.Subscript(value=val, slice=slc, ctx=ast.Load()), node)
    if isinstance(node, ast.Tuple):
        elts = [_simplify_annotation(elt, depth) for elt in node.elts]
        if any(e is None for e in elts): return None
        return ast.copy_location(ast.Tuple(elts=elts, ctx=ast.Load()), node)
    if isinstance(node, ast.BinOp):
        left, right = _simplify_annotation(node.left, depth), _simplify_annotation(node.right, depth)
        if left is None or right is None: return None
        return ast.copy_location(ast.BinOp(left=left, op=node.op, right=right), node)
    return node

def _unwrap_docstring_src(seg, doc, clean, joins):
    "Apply the same Markdown line joins to the original literal and its decoded text."
    def first(s): return next(i for i,line in enumerate(s.splitlines()) if line.strip())
    def join(s, offset=0):
        lines = s.splitlines(True)
        for n in joins:
            i = n + offset
            if i >= len(lines): return None
            lines[i-1] = lines[i-1].rstrip() + " "
            lines[i] = lines[i].lstrip()
        return "".join(lines)

    # cleandoc drops leading blank lines. Escaped newlines needn't correspond to source lines.
    if "\\\n" in seg or doc.count("\n") != seg.count("\n"): return None
    cand = join(seg, first(doc) - first(clean))
    if cand is None: return None
    try: val = ast.literal_eval(cand)
    except (SyntaxError, ValueError): return None
    return cand if inspect.cleandoc(val) == join(clean) else None

def _docstring_issue(ctx, stmt):
    "Single-line quoting or hard-wrapped prose, depending on the decoded docstring."
    doc = stmt.value.value
    start,end,seg = _span_text(ctx, stmt)
    if "\n" in doc:
        clean = inspect.cleandoc(doc)
        joins = [b.start+i for b in md_blocks(clean) if b.kind=="para" for i in range(1, len(b.lines))]
        if not joins: return None
        rule = "hard-wrapped-docstring"
        msg = _with_hint("hard-wrapped prose in docstring", "keep each prose paragraph on one line; use blank lines between paragraphs")
        repl = _unwrap_docstring_src(seg, doc, clean, joins)
    else:
        if not re.match(r'^[ \t]*[rRuUbBfF]*"""', seg): return None
        rule = "single-line-docstring"
        msg = _with_hint("single-line docstring uses triple quotes", "use single quotes or double quotes for one-line docstrings")
        repl = repr(doc)
    edit = None if repl is None or _node_has_comment(ctx, stmt) else ((start,end), repl)
    return ctx.issue(rule, stmt.lineno, msg, _snippet(seg), edit)

def _dict_issue(ctx: _SourceCtx, node) -> Issue | None:
    "Issue for dict literal that can be written as dict kwargs."
    if len(node.keys) < 3 or not (keys := _dict_keyword_keys(node)) or _is_aligned_table(ctx, node): return None
    edit = None
    if not _node_has_comment(ctx, node):
        repl = _dict_fix_src(ctx, node, keys)
        if repl: edit = (ctx.src.span(node), repl)
    msg = _with_hint("dict literal with 3+ identifier keys", "prefer dict(a=a, b=b, c=c) when keys are identifiers")
    return ctx.issue("dict-literal", node.lineno, msg, _segment_lines(ctx, node), edit)

def _lhs_issue(ctx: _SourceCtx, node) -> Issue | None:
    "Issue for lhs assignment annotation."
    if node in ctx.class_fields: return None
    edit = None
    if node.value is not None and not _node_has_comment(ctx, node):
        target, value = _get_source_segment(ctx, node.target), _get_source_segment(ctx, node.value)
        if target and value: edit = (ctx.src.span(node), f"{target.strip()} = {value.strip()}")
    msg = _with_hint("lhs assignment annotation", "move the type hint to function signatures; keep plain assignments in normal code")
    return ctx.issue("lhs-assignment-annotation", node.lineno, msg, _segment_lines(ctx, node), edit)

def _from_import_issue(ctx: _SourceCtx, node) -> Issue | None:
    "Issue for multi-line from import."
    if node.lineno == node.end_lineno: return None
    import_lines = _segment_lines(ctx, node)
    total_len = sum(len(line.strip()) for line in import_lines)
    edit = None
    if total_len <= COMBINE_WIDTH:
        repl = _from_import_src(node)
        if not _node_has_comment(ctx, node) and _first_line_indent(ctx.lines, node.lineno) + len(repl) <= COMBINE_WIDTH: edit = (ctx.src.span(node), repl)
        msg = _with_hint("multi-line from-import", "use a single-line import when it fits")
        return ctx.issue("multi-line-from-import", node.lineno, msg, import_lines, edit)
    if not _is_inefficient_multiline(import_lines, _first_line_indent(ctx.lines, node.lineno), _node_has_comment(ctx, node)): return None
    msg = _with_hint("inefficient multi-line from-import", "condense to fewer lines")
    return ctx.issue("inefficient-multiline-from-import", node.lineno, msg, import_lines)

def _multiline_sig_issue(ctx: _SourceCtx, node) -> Issue | None:
    "Issue for inefficient multiline signature/header."
    if not node.body: return None
    start, body_start = node.lineno, node.body[0].lineno
    if not start or not body_start or body_start <= start: return None
    end = next((i for i in range(start, body_start) if ctx.line_infos.get(i, {}).get("newline")), body_start - 1)
    if end <= start: return None
    seg_lines = [ctx.lines[i - 1].rstrip("\n") for i in range(start, end + 1)]
    if any(line.lstrip().startswith("@") for line in seg_lines[1:]): return None
    if not _is_inefficient_multiline(seg_lines, _first_line_indent(ctx.lines, start), _span_has_comment(ctx, start, end)): return None
    msg = _with_hint("inefficient multiline signature/header", "condense to fewer lines; avoid leaving `(`, `dict(`, or `{` on their own line")
    return ctx.issue("inefficient-multiline-signature", start, msg, seg_lines)

def _same_expr(cand: str, orig_dump: str) -> bool:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        try: return ast.dump(ast.parse(cand, mode="eval").body) == orig_dump
        except SyntaxError:
            try:
                stmts = ast.parse(f"def _(): return {cand}").body[0].body
                return len(stmts) == 1 and isinstance(stmts[0], ast.Return) and ast.dump(stmts[0].value) == orig_dump
            except SyntaxError: return False

def _is_aligned_table(ctx: _SourceCtx, node) -> bool:
    if isinstance(node, ast.Dict): cells = [v for k, v in zip(node.keys, node.values) if k and v and k.lineno == v.lineno]
    elif isinstance(node, (ast.List, ast.Tuple)):
        cells = [e.elts[1] for e in node.elts if isinstance(e, (ast.List, ast.Tuple)) and len(e.elts) >= 2 and e.elts[0].lineno == e.elts[1].lineno]
    else: return False
    cols = [ctx.src.char_col(c.lineno, c.col_offset) for c in cells]
    if len({c.lineno for c in cells}) < 3 or len(set(cols)) != 1: return False
    return sum(col >= 2 and ctx.lines[c.lineno - 1][col - 2:col] == "  " for c, col in zip(cells, cols)) >= 2

def _join_expr_lines(ctx, node) -> str | None:
    "Change gaps between existing tokens, preserving literal spelling."
    start,end = ctx.src.span(node)
    def pos(loc): return ctx.src.offsets[loc[0]-1] + loc[1] - start
    tokens = (t for i in range(node.lineno, node.end_lineno+1) for t in ctx.line_infos.get(i, {}).get("tokens", ())
        if pos(t.start)>=0 and pos(t.end)<=end-start)

    def gap_edit(left, right):
        a,b = pos(left.end),pos(right.start)
        if b<=a: return
        x,y = left.string,right.string
        if left.end[0] != right.start[0]:
            if x=="," and y in (")", "]", "}") and right.end not in ctx.tuple_closers: a -= 1
            gap = "" if x in ("(", "[", "{", ".") or y in (")", "]", "}", ",", ".") else " "
        elif b-a>1 and x in (",", ":"): gap = " "
        elif b-a>1 and (x in ("(", "[", "{") or y in (")", "]", "}")): gap = ""
        else: return
        return (a,b), gap

    edits = (edit for left,right in pairwise(tokens) if (edit := gap_edit(left, right)))
    joined = replace_spans(ctx.src.text[start:end], edits)
    if _same_expr(joined, ast.dump(node)): return joined

def _multiline_expr_issue(ctx: _SourceCtx, node, split_ranges) -> Issue | None:
    "Issue for inefficient multiline expression."
    if not node or getattr(node, "end_lineno", node.lineno) <= node.lineno: return None
    if _contains_multiline_str(node) or _has_multiline_builder(ctx, node) or any(_is_aligned_table(ctx, n) for n in ast.walk(node)): return None
    if any(node.lineno <= e and s <= node.end_lineno for s, e in split_ranges): return None
    seg_lines = _segment_lines(ctx, node)
    indent = _first_line_indent(ctx.lines, node.lineno)
    if not _is_inefficient_multiline(seg_lines, indent, _node_has_comment(ctx, node)): return None
    col = ctx.src.char_col(node.lineno, node.col_offset)
    repl = _join_expr_lines(ctx, node)
    if repl is None and not re.search(r'(?:^|[^\w])[bBuUfF]*[rR][bBuUfF]*["\']', "\n".join(seg_lines)): repl = ast.unparse(node)
    if repl and col + len(repl) > COMBINE_WIDTH:
        packed = _resplit(repl, col, indent, ctx.newline)
        if packed is not None and packed.count("\n") + 1 >= len(seg_lines): return None
        repl = packed
    edit = (ctx.src.span(node), repl) if repl else None
    msg = _with_hint("inefficient multiline expression", "condense to fewer lines; avoid leaving `(`, `dict(`, or `{` on their own line")
    return ctx.issue("inefficient-multiline-expression", node.lineno, msg, seg_lines, edit)

def _is_pascal_call(node) -> bool:
    if not isinstance(node, ast.Call): return False
    fn = node.func
    while isinstance(fn, ast.Call): fn = fn.func
    nm = fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else ""
    return bool(nm) and nm[0].isupper() and "_" not in nm

def _is_builder_call(node) -> bool: return _is_pascal_call(node) and any(_is_pascal_call(a) for a in node.args)

def _is_str_arg(node) -> bool: return isinstance(node, ast.JoinedStr) or (isinstance(node, ast.Constant) and isinstance(node.value, str))

def _is_nested_builder(node) -> bool:
    if not _is_pascal_call(node): return False
    pargs = [a for a in node.args if _is_pascal_call(a)]
    if any(_is_pascal_call(child) for a in pargs for child in a.args): return True
    return len(pargs) >= 2 and not any(_is_str_arg(a) for a in node.args[1:])

def _is_builder_seq(node) -> bool:
    if not isinstance(node, (ast.List, ast.Tuple)) or len(node.elts) < 2: return False
    if len({e.lineno for e in node.elts}) != len(node.elts): return False
    n = sum(_is_pascal_call(e) for e in node.elts)
    return n >= 2 and n * 2 >= len(node.elts)

def _trailing_closers(line: str, col: int) -> int:
    n = 0
    while col + n < len(line) and line[col + n] in ")]},": n += 1
    return n

def _with_trail(items, trail):
    "Reserve one column for a comma or the final closer, plus any outer closers on the last item."
    for i,item in enumerate(items): yield item, trail + 1 if i == len(items)-1 else 1

def _pack_kw_lines(kws: list[str], indent: int, trail: int) -> list[str]:
    lines, cur = [], ""
    for kw,extra in _with_trail(kws, trail):
        cand = f"{cur}, {kw}" if cur else kw
        if cur and indent + len(cand) + extra > BUILDER_WIDTH:
            lines.append(cur)
            cur = kw
        else: cur = cand
    if cur: lines.append(cur)
    return lines

def _format_builder_call(ctx, node, seg, line_indent, col, trail):
    "Format a matched builder, keeping children that fit or aren't nested builders as written."
    if "\n" not in seg and col + len(seg) + trail <= BUILDER_WIDTH: return seg
    if node.keywords and max((a.lineno, a.col_offset) for a in node.args) > min((k.lineno, k.col_offset) for k in node.keywords):
        return None
    child_indent = line_indent + 4
    def child(arg, extra):
        text = _get_source_segment(ctx, arg)
        if not _is_nested_builder(arg): return text
        return _format_builder_call(ctx, arg, text, child_indent, child_indent, extra)

    pos = [child(arg, extra) for arg,extra in _with_trail(node.args, 0 if node.keywords else trail)]
    if len(pos) == 1 and not node.keywords and "\n" not in (pos[0] or ""): return seg
    if None in pos: return None
    func_src = _get_source_segment(ctx, node.func)
    kws = [_get_source_segment(ctx, kw) for kw in node.keywords]
    items = pos + _pack_kw_lines(kws, child_indent, trail)
    opener = f"{func_src}("
    if isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, (str, int, float)):
        if "\n" not in pos[0] and col + len(opener) + len(pos[0]) + 1 <= BUILDER_WIDTH: opener += items.pop(0) + ","
    sep = ctx.newline + " " * child_indent
    return opener + sep + ("," + sep).join(items) + ")"

def _is_needed_multiline_builder(ctx: _SourceCtx, node) -> bool:
    if not (_is_builder_call(node) or _is_builder_seq(node)) or getattr(node, "end_lineno", node.lineno) <= node.lineno: return False
    if _contains_multiline_str(node): return True
    if isinstance(node, ast.Call) and len(node.args) == 1 and not node.keywords: return _is_needed_multiline_builder(ctx, node.args[0])
    seg_lines = _segment_lines(ctx, node)
    if len(seg_lines) <= 1: return False
    joined = _join_expr_lines(ctx, node)
    col = ctx.src.char_col(node.lineno, node.col_offset)
    end_line = ctx.lines[node.end_lineno - 1]
    trail = _trailing_closers(end_line, ctx.src.char_col(node.end_lineno, node.end_col_offset))
    single_len = len(joined) if joined is not None else _combined_len(seg_lines, 0)
    return col + single_len + trail > BUILDER_WIDTH

def _has_multiline_builder(ctx: _SourceCtx, node) -> bool: return any(_is_needed_multiline_builder(ctx, n) for n in ast.walk(node))

def _match_builder(ctx, node, parent, bad_indent_lines):
    "Return (line, optional safe edit) when changing this call's layout is useful."
    if not _is_nested_builder(node): return None
    lineno = node.func.end_lineno
    if lineno != node.end_lineno or lineno in bad_indent_lines: return None
    line = ctx.lines[lineno - 1]
    start,end,seg = _span_text(ctx, node)
    line_start = ctx.src.offsets[lineno - 1]
    end_col = end - line_start
    trail = _trailing_closers(line, end_col)
    if end_col + trail <= BUILDER_WIDTH: return None
    indent = _line_indent(line)
    col = start - line_start if node.lineno == lineno else indent
    prefix = line[indent:col]
    if indent + len(seg) + trail <= BUILDER_WIDTH and ("," in prefix or ":" in prefix): return None
    move = isinstance(parent, ast.Call) and node.lineno == parent.func.end_lineno < parent.end_lineno and node in parent.args
    if move: indent = col = indent + 4
    text = _format_builder_call(ctx, node, seg, indent, col, trail)
    if not text or (not move and text == seg): return None
    if _node_has_comment(ctx, node) or not _same_expr(text, ast.dump(node)): return lineno, None
    if move:
        while start > line_start and ctx.src.text[start - 1] == " ": start -= 1
        text = f"{ctx.newline}{' ' * indent}{text}"
    return lineno, ((start,end), text)

def _builder_call_issues(ctx: _SourceCtx, bad_indent_lines) -> list[Issue]:
    "Issues (with safe edits) for long single-line nested PascalCase builder calls."
    issues = []
    msg = _with_hint(f"nested builder call >{BUILDER_WIDTH} chars on one line",
        "break nested PascalCase builders across lines with one positional child per line and combined closing `)`")
    def walk(node, parent=None):
        match = _match_builder(ctx, node, parent, bad_indent_lines)
        if match is not None:
            lineno, edit = match
            _append_issue(issues, ctx.issue("nested-builder-call", lineno, msg, edit=edit))
            return
        for child in ast.iter_child_nodes(node): walk(child, node)
    walk(ctx.tree)
    return issues

def _annotation_type(node):
    match node:
        case ast.Subscript(value=ast.Name(id="Annotated") | ast.Attribute(attr="Annotated"), slice=ast.Tuple(elts=[typ, _, *_])):
            return _annotation_type(typ)
    return node

def _annotation_issues(ctx: _SourceCtx, node, check_nested: bool=False) -> list[Issue]:
    "Issues for an annotation node."
    issues = []
    if node is None: return issues
    if getattr(node, "end_lineno", node.lineno) > node.lineno:
        seg_lines = _segment_lines(ctx, node)
        if _is_inefficient_multiline(seg_lines, _first_line_indent(ctx.lines, node.lineno), _node_has_comment(ctx, node)):
            msg = _with_hint("inefficient multiline annotation", "condense to fewer lines or extract part of the type into a named alias")
            _append_issue(issues, ctx.issue("inefficient-multiline-annotation", node.lineno, msg, seg_lines))
    if not check_nested: return issues
    node = _annotation_type(node)
    depth = _max_subscript_depth(node)
    if depth >= 2:
        msg = _with_hint(f"nested generics depth {depth}", "simplify or alias nested parts; less precise is fine if still correct")
        simp = _simplify_annotation(node)
        edit = None if simp is None or _max_subscript_depth(simp) >= 2 else (ctx.src.span(node), ast.unparse(simp))
        _append_issue(issues, ctx.issue("nested-generics", getattr(node, "lineno", 1), msg, _segment_lines(ctx, node), edit))
    return issues

def _unused_import_issues(ctx: _SourceCtx) -> list[Issue]:
    "Issues for unused imports."
    issues = []
    for node,unused in _unused_import_items(ctx.tree, ctx.path):
        start,end,seg = _span_text(ctx, node)
        edit = None
        if _standalone_import(ctx, node, seg):
            aliases = [alias for alias in node.names if _import_name(alias, isinstance(node, ast.ImportFrom)) not in unused]
            if aliases:
                repl = _import_src(aliases) if isinstance(node, ast.Import) else _from_import_src(node, aliases)
                edit = (start,end), repl
            else: edit = _line_span(ctx, node.lineno), ""
        msg = _with_hint(f"unused import: {', '.join(unused)}", UNUSED_IMPORT_HINT)
        _append_issue(issues, ctx.issue("unused-import", node.lineno, msg, _snippet(seg), edit))
    return issues

def _short_import_issues(ctx: _SourceCtx) -> list[Issue]:
    "Issues for consecutive short imports."
    issues, run = [], []
    def combined(nodes): return _import_src(n.names[0] for n in nodes)
    def flush():
        if len(run)<2: return
        first,last = run[0],run[-1]
        span = ctx.src.span(first)[0],ctx.src.span(last)[1]
        msg = _with_hint("consecutive short imports", "combine consecutive short imports onto one line: `import a, b`")
        lines = ctx.lines[first.lineno-1:last.lineno]
        _append_issue(issues, ctx.issue("consecutive-short-imports", first.lineno, msg, lines, (span, combined(run))))

    imports = (n for n in ast.walk(ctx.tree) if isinstance(n, ast.Import) and n.lineno not in ctx.suppressed and _is_short_single_import(ctx, n))
    for node in sorted(imports, key=lambda n: n.lineno):
        if run and (node.lineno!=run[-1].lineno+1 or node.col_offset!=run[-1].col_offset
            or node.col_offset+len(combined([*run,node]))>COMBINE_WIDTH):
            flush()
            run = []
        run.append(node)
    flush()
    return issues

def _tuple_closers(src, tree):
    "Closing tokens whose preceding comma creates a tuple: (key,) and d[key,]."
    def singleton(node): return isinstance(node, ast.Tuple) and len(node.elts)==1
    return {(n.end_lineno, src.char_col(n.end_lineno, n.end_col_offset)) for n in ast.walk(tree)
        if singleton(n.slice if isinstance(n, ast.Subscript) else n)}

def _group_str_items(tokens: list):
    "Collapse f/t-string spans into `('str', start_tok, end_tok)` items."
    tokens = iter(tokens)
    for tok in tokens:
        if tok.type not in _FSTARTS:
            yield ("str" if tok.type == tokenize.STRING else tok.type), tok, tok
            continue
        end_t = _FEND if tok.type == _FSTART else _TEND
        depth, end = 1, tok
        for end in tokens:
            if end.type == tok.type: depth += 1
            elif end.type == end_t: depth -= 1
            if not depth: break
        yield "str", tok, end

def _split_string_runs(tokens):
    "Yield multiline literal runs with their preceding pragma line and any internal or trailing comment."
    first = last = prev_ln = None
    commented = False
    for kind, start, end in _group_str_items(tokens):
        if kind == tokenize.NL: continue
        if kind == "str":
            if first is None: first = start.start[0]
            else: last = end.end[0]
            continue
        if kind == tokenize.COMMENT and first is not None:
            commented = True
            continue
        if last is not None and first < last: yield first, last, prev_ln, commented
        first = last = None
        commented = False
        prev_ln = start.start[0] if kind == tokenize.COMMENT or (kind == tokenize.OP and start.string == "(") else None

def _split_string_issues(ctx: _SourceCtx) -> tuple[list, list]:
    "Issues for multiline implicitly concatenated string literals (check-only), plus string line ranges."
    issues, ranges = [], []
    for lineno, end_line, prev_ln, commented in _split_string_runs(ctx.tokens):
        ranges.append((lineno, end_line))
        if commented or prev_ln in ctx.suppressed: continue
        msg = _with_hint("split string literal", "join into one string literal, or use a triple-quoted string if multiline")
        _append_issue(issues, ctx.issue("split-string-literal", lineno, msg, ctx.lines[lineno - 1:end_line]))
    return issues, ranges

def _fstr_seg_reason(seg: str, fqs: list[str]) -> str | None:
    if not fqs: return None
    if any(q in seg for q in fqs): return "quote reuse in f-string expression"
    if "\\" in seg: return "backslash in f-string expression"
    if "\n" in seg and any(len(q) == 1 for q in fqs): return "newline in single-quoted f-string expression"
    return None

@dataclass
class _ReplacementField:
    lineno: int
    start: int             # Source offset immediately after the opening brace
    depth: int | None = 1  # Includes the opening brace; None in the format specifier

@dataclass
class _FString:
    quote: str         # Empty for a t-string, which doesn't restrict quotes
    fields: list[_ReplacementField] = field(default_factory=list)

    @property
    def expression(self):
        if self.fields and self.fields[-1].depth is not None: return self.fields[-1]

    def consume_op(self, tok, offsets):
        "Update the current field and return it if this operator ends its expression."
        op = tok.string
        if expr := self.expression:
            if op in "{([": expr.depth += 1
            elif op in ")]}":
                expr.depth -= 1
                if expr.depth == 0: return self.fields.pop()
            elif op == ":" and expr.depth == 1:
                expr.depth = None
                return expr
        elif op == "{": self.fields.append(_ReplacementField(tok.start[0], offsets[tok.end[0] - 1] + tok.end[1]))
        elif op == "}" and self.fields: self.fields.pop()

def _py312_string_issues(ctx: _SourceCtx) -> list[Issue]:
    "Flag Python 3.12+ (PEP 701) f-string expressions and Python 3.14+ t-strings."
    if not _FSTART: return []
    issues, strings, seen = [], [], set()
    def add(lineno, reason):
        if lineno in seen: return
        seen.add(lineno)
        msg = _with_hint(f"Python 3.12+ string syntax ({reason})", "use distinct quotes or bind the expression before the string for Python <3.12 compatibility")
        _append_issue(issues, ctx.issue("py312-string", lineno, msg))
    for tok in ctx.tokens:
        tt, ts, srow = tok.type, tok.string, tok.start[0]
        if tt in _FSTARTS:
            if tt == _TSTART: add(srow, "t-string requires Python 3.14+")
            strings.append(_FString("" if tt == _TSTART else ts.lstrip("rRuUbBfF")))
        elif tt in _FENDS: strings.pop()
        elif not strings: continue
        elif tt == tokenize.COMMENT and strings[-1].expression and any(s.quote for s in strings): add(srow, "comment in f-string expression")
        elif tt == tokenize.OP and (expr := strings[-1].consume_op(tok, ctx.src.offsets)):
            seg = ctx.src.text[expr.start:ctx.src.offsets[srow - 1] + tok.start[1]]
            if reason := _fstr_seg_reason(seg, [s.quote for s in strings if s.quote]): add(expr.lineno, reason)
    return issues

def _is_standalone_closer(ctx: _SourceCtx, lineno: int, info: dict) -> bool:
    toks = info["tokens"]
    if not toks or not info["stack"] or _span_has_comment(ctx, lineno): return False
    if not (toks[0].type == tokenize.OP and toks[0].string in ")]}"): return False
    return all(t.type == tokenize.OP and t.string in ")]}," for t in toks) and ctx.lines[lineno - 1].strip() == "".join(t.string for t in toks)

def _standalone_closer_issues(ctx: _SourceCtx) -> list[Issue]:
    "Issues for closing brackets on their own line."
    issues = []
    for lineno, info in sorted(ctx.line_infos.items()):
        if not _is_standalone_closer(ctx, lineno, info): continue
        closers = "".join(t.string for t in info["tokens"])
        span = _line_span(ctx, lineno - 1, lineno)
        prev = ctx.lines[lineno - 2].rstrip()
        if prev.endswith(",") and info["tokens"][0].end not in ctx.tuple_closers: prev = prev[:-1]
        joined = f"{prev}{closers}{_line_ending(ctx.src.lines[lineno - 1])}"
        edit = None if _span_has_comment(ctx, lineno - 1) or prev.endswith("\\") else (span, joined)
        msg = _with_hint("closing bracket on its own line", "move `)`, `]`, or `}` to the end of the previous content line")
        _append_issue(issues, ctx.issue("closing-bracket", lineno, msg, edit=edit))
    return issues

def _leading_comment_start(ctx: _SourceCtx, lineno: int, opener_ln: int, cur: int) -> int:
    first_ln = lineno
    while first_ln > opener_ln + 1 and (first_ln - 1) not in ctx.suppressed:
        prev = ctx.lines[first_ln - 2]
        if not prev.lstrip().startswith("#") or _line_indent(prev) != cur: break
        first_ln -= 1
    return first_ln

def _continuation_indent_issue(ctx: _SourceCtx, lineno: int, info: dict, align_closers: bool) -> Issue | None:
    if not info["stack"] or not info["tokens"] or (not align_closers and _is_standalone_closer(ctx, lineno, info)): return None
    toks = info["tokens"]
    first = toks[0]
    if info["in_str"] or first.type in STRING_PART_TYPES or first.start[1] != _line_indent(ctx.lines[lineno - 1]): return None
    is_closer = first.type == tokenize.OP and first.string in ")]}"
    if is_closer:
        stop = next((i for i, t in enumerate(toks) if not (t.type == tokenize.OP and t.string in ")]},")), len(toks))
        opener_ln = info["stack"][max(0, len(info["stack"]) - sum(1 for t in toks[:stop] if t.string in ")]}"))]
        expected, hint = _first_line_indent(ctx.lines, opener_ln), "align closing bracket line with the line that opened the block"
    else:
        opener_ln = info["stack"][-1]
        expected, hint = _first_line_indent(ctx.lines, opener_ln) + 4, "indent continuation lines exactly 4 spaces beyond the line that opened the block"
    cur = _line_indent(ctx.lines[lineno - 1])
    if cur == expected: return None
    first_ln = lineno if is_closer else _leading_comment_start(ctx, lineno, opener_ln, cur)
    span = _line_span(ctx, first_ln, lineno)
    repl = "".join(" " * expected + ctx.lines[r - 1].lstrip() + _line_ending(ctx.src.lines[r - 1]) for r in range(first_ln, lineno + 1))
    return ctx.issue("continuation-indent", lineno, _with_hint("continuation line indent", hint), edit=(span, repl))

def _continuation_indent_issues(ctx: _SourceCtx, align_closers: bool) -> list[Issue]:
    "Issues for continuation indentation."
    issues = []
    for lineno, info in sorted(ctx.line_infos.items()):
        _append_issue(issues, _continuation_indent_issue(ctx, lineno, info, align_closers))
    return issues

def _line_length_issues(ctx: _SourceCtx) -> list[Issue]:
    issues = []
    hint = "wrap at a natural boundary (args/operators); if reformatted literals got taller, avoid lonely `dict(`/`{` lines"
    for lineno, width in enumerate(_code_widths(ctx.lines, ctx.tokens), 1):
        if width <= MAX_LINE_LEN: continue
        _append_issue(issues, ctx.issue("line-too-long", lineno, _with_hint(f"line >{MAX_LINE_LEN} chars", hint)))
    return issues

def _statement_pairs(node):
    for _,body in ast.iter_fields(node):
        if isinstance(body, list) and body and isinstance(body[0], ast.stmt): yield from pairwise(body)

def _nb_display_semicolon_line(stmts):
    return len(stmts)==2 and isinstance(stmts[1], ast.Expr) and not any(isinstance(n, ast.Call) for n in ast.walk(stmts[1].value))

def _semicolon_edit(ctx, lineno, stmts):
    first,line = stmts[0],ctx.src.lines[lineno-1]
    # Splitting "if x: a(); b()" at the line's indentation would make b() unconditional.
    if first.lineno!=lineno or first.col_offset!=_line_indent(line) or lineno in ctx.comments: return
    sep = (_line_ending(line) or ctx.newline) + line[:first.col_offset]
    start,end = _line_span(ctx, lineno)
    gaps = (((a-start,b-start), sep) for (_,a),(b,_) in pairwise(map(ctx.src.span, stmts)))
    return (start,end), replace_spans(line, gaps)

def _semicolon_issues(ctx: _SourceCtx, notebook: bool) -> list[Issue]:
    "Sibling statements meeting on one line have a semicolon between them."
    lines = {}
    for owner in ast.walk(ctx.tree):
        for left,right in _statement_pairs(owner):
            if left.end_lineno == right.lineno: lines.setdefault((right.lineno,owner), [left]).append(right)
    issues = []
    msg = _with_hint("semicolon statement separator", "split into separate statements on separate lines")
    for (lineno,owner),stmts in sorted(lines.items()):
        if notebook and owner is ctx.tree and _nb_display_semicolon_line(stmts): continue
        if isinstance(owner, ast.ClassDef) and (owner.lineno==lineno or all(s in ctx.class_fields for s in stmts)): continue
        edit = _semicolon_edit(ctx, lineno, stmts)
        _append_issue(issues, ctx.issue("semicolon", lineno, msg, edit=edit))
    return issues

def _suite_issue(ctx: _SourceCtx, parent_kind: str, node, suite, skip_lines) -> Issue | None:
    "Issue (with edit when safe) for a single-statement suite."
    if not suite or len(suite) != 1: return None
    stmt = suite[0]
    if _is_docstring_stmt(stmt) or isinstance(stmt, COMPOUND_NODES): return None
    if parent_kind == "else" and isinstance(node, ast.If) and isinstance(stmt, ast.If): return None
    if getattr(stmt, "end_lineno", stmt.lineno) > stmt.lineno or stmt.lineno in skip_lines: return None
    header_lineno = getattr(node, "lineno", stmt.lineno)
    if parent_kind in ("else", "finally"): header_lineno = _find_suite_header(ctx.lines, stmt.lineno, header_lineno, parent_kind)
    if stmt.lineno <= header_lineno: return None
    if _span_has_comment(ctx, header_lineno, stmt.lineno): return None
    info = ctx.line_infos.get(header_lineno)
    if not info or not info["newline"] or not info["tokens"] or info["tokens"][-1].string != ":": return None
    total_len = _suite_len(ctx.lines, header_lineno, stmt.lineno)
    if total_len is None or total_len > COMBINE_WIDTH: return None
    header_line, body_line = ctx.lines[header_lineno - 1], ctx.lines[stmt.lineno - 1]
    edit = None
    if stmt.lineno == header_lineno + 1:
        span = _line_span(ctx, header_lineno, stmt.lineno)
        edit = span, f"{header_line.rstrip()} {body_line.strip()}{_line_ending(ctx.src.lines[stmt.lineno - 1])}"
    msg = _with_hint(f"{parent_kind} single-statement body not one-liner", "put the simple body statement on the header line if it still reads clearly")
    return ctx.issue("single-statement-body", header_lineno, msg, [header_line, body_line], edit)

def _suite_items(node) -> list:
    "Suite owners for single-statement checks."
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)): return [("def", node, node.body)]
    if isinstance(node, ast.If): return [("if", node, node.body), ("else", node, node.orelse)]
    if isinstance(node, (ast.For, ast.AsyncFor)): return [("for", node, node.body), ("else", node, node.orelse)]
    if isinstance(node, ast.While): return [("while", node, node.body), ("else", node, node.orelse)]
    if isinstance(node, (ast.With, ast.AsyncWith)): return [("with", node, node.body)]
    if isinstance(node, ast.Try):
        return [("try", node, node.body), ("else", node, node.orelse), ("finally", node, node.finalbody)] + [
            ("except", handler, handler.body) for handler in node.handlers]
    return []

def _local_nodes(nodes):
    "Walk a statement list without descending into nested scopes."
    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)): continue
        yield node
        yield from _local_nodes(ast.iter_child_nodes(node))

def _munges(node):
    match node:
        case ast.Subscript(slice=ast.Slice(lower=lo, upper=hi), ctx=ast.Load()): return lo is not None or hi is not None
        case ast.Call(func=ast.Attribute(value=obj, attr=name)):
            if name in {"split", "rsplit", "splitlines", "partition", "rpartition", "replace"}: return True
            return isinstance(obj, ast.Name) and obj.id=="re" and name in {"match", "fullmatch", "search", "findall", "finditer", "sub", "subn"}
    return False

def _empty_list_name(stmt):
    match stmt:
        case ast.Assign(targets=[ast.Name(id=name)]) | ast.AnnAssign(target=ast.Name(id=name)):
            match stmt.value:
                case ast.List(elts=[]) | ast.Call(func=ast.Name(id="list"), args=[], keywords=[]): return name

def _appends(node, name):
    match node:
        case ast.Call(func=ast.Attribute(value=ast.Name(id=target), attr="append")): return target == name
    return False

_LIST_MUTATIONS = {"append", "extend", "insert", "pop", "remove", "clear", "sort", "reverse"}

def _has_loop_exit(nodes, in_loop=False):
    for n in nodes:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)): continue
        if isinstance(n, (ast.Return, ast.Raise)) or (isinstance(n, ast.Break) and not in_loop): return True
        if _has_loop_exit(ast.iter_child_nodes(n), in_loop or isinstance(n, (ast.For, ast.AsyncFor, ast.While))): return True
    return False

def _root_name(node):
    while isinstance(node, (ast.Attribute, ast.Subscript)): node = node.value
    return node.id if isinstance(node, ast.Name) else None

def _mutates_state(nodes, name):
    assigned = set()
    for n in nodes:
        targets = (n.targets if isinstance(n, ast.Assign)
            else (n.target,) if isinstance(n, (ast.AnnAssign, ast.NamedExpr, ast.For, ast.AsyncFor))
            else (n.optional_vars,) if isinstance(n, ast.withitem) and n.optional_vars else ())
        for target in targets: assigned.update(x.id for x in ast.walk(target) if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store))
    assigned.discard(name)
    for n in nodes:
        if isinstance(n, ast.Attribute) and isinstance(n.ctx, (ast.Store, ast.Del)): return True
        if isinstance(n, ast.Subscript) and isinstance(n.ctx, (ast.Store, ast.Del)) and _root_name(n.value) not in assigned: return True
        if isinstance(n, ast.AugAssign) and isinstance(n.target, ast.Name) and n.target.id not in assigned: return True
    return False

def _mutates_list(stmts, name):
    for n in _local_nodes(stmts):
        match n:
            case ast.AugAssign(target=ast.Name(id=t)) if t == name: return True
            case ast.Subscript(value=ast.Name(id=t), ctx=ast.Store() | ast.Del()) if t == name: return True
            case ast.Call(func=ast.Attribute(value=ast.Name(id=t), attr=a)) if t == name and a in _LIST_MUTATIONS: return True
    return False

def _accumulator_calls(ctx, stmt, loop, rest):
    if not isinstance(loop, (ast.For, ast.AsyncFor)) or loop.lineno in ctx.suppressed or not (name := _empty_list_name(stmt)): return None, []
    nodes = list(_local_nodes(loop.body))
    calls = [n for n in nodes if _appends(n, name) and n.lineno not in ctx.suppressed]
    if not calls or _has_loop_exit(loop.body): return None, []
    app_names = {n.func.value for n in nodes if _appends(n, name)}
    if any(isinstance(n, ast.Name) and n.id == name and n not in app_names for n in nodes): return None, []
    if _mutates_state(nodes, name) or _mutates_list(rest, name): return None, []
    return name, calls

def _complexity_points(fn):
    points = defaultdict(list)
    def visit(node, depth):
        depth, cost, descend = process_node_itself(node, depth)
        if cost: points[node.lineno].append(cost)
        if descend:
            for child in ast.iter_child_nodes(node): visit(child, depth)

    scored = fn
    while is_decorator(scored): scored = scored.body[0]
    for stmt in scored.body: visit(stmt, 0)
    if has_recursive_calls(scored): points[scored.lineno].append(1)
    return points

def _base_metrics(ctx, node, row, emit):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        exprs = [n for n in _local_nodes(node.body) if _munges(n) and n.lineno not in ctx.suppressed]
        row["munging"] = len(exprs)
        if len(exprs)>=2:
            msg = f"{node.name} has {len(exprs)} data-munging expressions. Could the producer supply structured data, or is there an existing parser?"
            emit("data-munging", msg, node, *exprs)
        points = _complexity_points(node)
        score = row["complexity"] = sum(map(sum, points.values()))
        if score > MAX_COGNITIVE_COMPLEXITY:
            emit("cognitive-complexity", f"{node.name} has cognitive complexity {score} (limit {MAX_COGNITIVE_COMPLEXITY})", node, points=points)

    if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
        start, end = node.body[0].lineno, node.body[-1].end_lineno
        body = [i for i in range(start, end+1) if (line := ctx.lines[i-1].strip()) and not line.startswith("#")]
        row["longest_loop"] = max(row["longest_loop"], len(body))
        if len(body)>MAX_LOOP_LINES:
            kind = "while" if isinstance(node, ast.While) else "for"
            msg = _with_hint(f"{kind} loop body has {len(body)} lines (limit {MAX_LOOP_LINES})", "factor per-item logic into a helper function")
            emit("long-loop", msg, node, lines=body)
    for _,body in ast.iter_fields(node):
        if not (isinstance(body, list) and len(body)>=2 and isinstance(body[0], ast.stmt)): continue
        for i,(stmt,loop) in enumerate(pairwise(body)):
            name, calls = _accumulator_calls(ctx, stmt, loop, body[i+2:])
            if not calls: continue
            row["accumulators"] += 1
            emit("accumulator-loop", f"Could a list comprehension build {name}, with a named helper for the per-item work?", stmt, loop, *calls)

"""## Checking and fixing

Check or auto-fix Python source strings, `.py` files, and Jupyter notebooks.
"""


def source_issues(
    source: str,                # Python source string
    path: str,                  # Filename label used in diagnostics
    check_unused: bool = True,  # Check for unused imports via pyflakes?
    skip_generated: bool = True,# Return `[]` for `# AUTOGENERATED!` fastship modules?
    notebook: bool = False,     # Apply notebook-cell exemptions (e.g. 2-statement display semicolons)?
    align_closers: bool = False,# Check indentation on standalone closing-bracket lines?
    smells: bool = False,       # Report only design smells?
) -> list[Issue]:               # `Issue` objects carrying optional safe edits
    "Collect style `Issue` objects (with optional safe edits) from Python `source`."
    ctx, issues = _parse_source(source, path, skip_generated)
    if smells: return _review_source(ctx).issues
    return issues if ctx is None else _ctx_issues(ctx, check_unused, notebook, align_closers)

def _parse_source(source, path, skip_generated=True):
    src, lines = _split_source(source)
    if (skip_generated and _is_generated(lines)) or _should_skip_file(lines): return None, []
    return _source_ctx(str(path), src, lines)

def _review_source(ctx):
    from .review import Review
    result = Review()
    if ctx is not None: result.add([ctx], Path(ctx.path).stem)
    return result.finish()

def _metric_columns(group=None):
    if group is not None and group not in METRIC_GROUPS: raise ValueError(f"Unknown metric group: {group}")
    cols = METRIC_GROUPS[group] if group else [k for fields in METRIC_GROUPS.values() for k in fields]
    return ['path','cell_id','lineno','kind','name','module','example','test',*cols]

def _metric_rows(rows, group):
    columns = _metric_columns(group)
    return [{k:r[k] for k in columns if k in r} for r in rows]

def source_metrics(source, path="source.py", *, group=None):
    "Return feature rows for a Python source string. Select columns by group, retaining definitions below diagnostic thresholds."
    ctx,_ = _parse_source(source, path)
    return _metric_rows(_review_source(ctx).records(), group)

def _ctx_issues(ctx, check_unused, notebook, align_closers):
    issues, split_ranges = _split_string_issues(ctx)
    issues += _py312_string_issues(ctx)
    if check_unused: issues += _unused_import_issues(ctx)
    issues += _short_import_issues(ctx)
    issues += _standalone_closer_issues(ctx)
    cont_issues = _continuation_indent_issues(ctx, align_closers)
    issues += cont_issues
    issues += _line_length_issues(ctx)
    issues += _semicolon_issues(ctx, notebook)
    builder_issues = _builder_call_issues(ctx, {i.lineno for i in cont_issues})
    issues += builder_issues
    builder_lines = {i.lineno for i in builder_issues}
    for node in ast.walk(ctx.tree): _check_node(issues, ctx, node, split_ranges, builder_lines)
    return issues

def _check_node(issues, ctx, node, split_ranges, builder_lines):
    if isinstance(node, ast.Dict): _append_issue(issues, _dict_issue(ctx, node))
    if isinstance(node, ast.AnnAssign):
        _append_issue(issues, _lhs_issue(ctx, node))
        _append_issue(issues, _multiline_expr_issue(ctx, node.value, split_ranges))
        issues += _annotation_issues(ctx, node.annotation)
    if isinstance(node, ast.ImportFrom): _append_issue(issues, _from_import_issue(ctx, node))
    if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body and _is_docstring_stmt(node.body[0]):
        _append_issue(issues, _docstring_issue(ctx, node.body[0]))
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        _append_issue(issues, _multiline_sig_issue(ctx, node))
        if node.returns: issues += _annotation_issues(ctx, node.returns, check_nested=True)
        for arg in _all_args(node.args):
            if arg.annotation: issues += _annotation_issues(ctx, arg.annotation, check_nested=True)
    if isinstance(node, ast.ClassDef): _append_issue(issues, _multiline_sig_issue(ctx, node))
    if isinstance(node, (ast.Assign, ast.AugAssign, ast.Return)) or (isinstance(node, ast.Expr) and not _is_docstring_stmt(node)):
        _append_issue(issues, _multiline_expr_issue(ctx, node.value, split_ranges))
    for kind,owner,suite in _suite_items(node): _append_issue(issues, _suite_issue(ctx, kind, owner, suite, builder_lines))

def fix_source(
    source: str,         # Python source string
    path: str,           # Filename label used in diagnostics
    selected: set[str],  # Rule IDs to fix (or `{"all"}`)
    notebook: bool = False, # Mask IPython cell magics before parsing?
) -> tuple[str, int]:    # `(fixed_source, pass_count)`
    "Iteratively apply safe fixes for `selected` rules up to 8 passes, returning the updated source and pass count."
    check_unused, align_closers = _rule_enabled("unused-import", selected), not _rule_enabled("closing-bracket", selected)
    changes = 0
    for _i in range(8):
        if notebook: issues = _cell_issues(_prepare_cell(source, path), align_closers, check_unused=check_unused)
        else: issues = source_issues(source, path, check_unused, align_closers=align_closers)
        edits = [issue.edit for issue in issues if issue.edit and _rule_enabled(issue.rule, selected)]
        fixed = replace_spans(source, _disjoint_edits(edits))
        if fixed == source: break
        source, changes = fixed, changes + 1
    return source, changes

def check_source(
    source: str,              # Python source string
    path: str,                # Filename label used in diagnostics
    check_unused: bool = True,# Check for unused imports via pyflakes?
) -> Issues:                  # `Issues` collection of `Issue` objects
    "Check Python `source` and return `Issues`."
    return Issues(source_issues(source, path, check_unused=check_unused))

def _is_generated(lines: list[str]) -> bool:
    "fastship writes this header into every exported module, after the module docstring when there is one. The notebook is the source to check."
    return any(line.startswith("# AUTOGENERATED! DO NOT EDIT!") for line in lines)

def check_file(
    path: str | Path, # Path to a `.py` file
) -> Issues:          # `Issues` collection of `Issue` objects
    "Check a Python file for style violations, skipping `# AUTOGENERATED!` fastship modules."
    return check_source(_read_source(path), str(path))

def fix_file(
    path: str | Path,   # Path to a `.py` file
    selected: set[str], # Rule IDs to fix (or `{"all"}`)
) -> bool:              # `True` when the file was modified on disk
    "Fix a Python file in place, skipping `# AUTOGENERATED!` fastship modules."
    p = Path(path)
    fixed, changes = fix_source(_read_source(p), str(path), selected)
    if not changes: return False
    p.write_bytes(fixed.encode("utf-8"))
    return True


def _prepare_cell(source, path):
    "Parse the masked Python once, retaining the original text and line endings for edits."
    from ipycore.transform import mask_lines
    src, orig = _split_source(source)
    masked = mask_lines(orig)
    magic = masked is None
    lines = orig if magic else masked
    if lines != orig: src = PySource("".join(line + _line_ending(s) for line,s in zip(lines, src.lines)))
    ctx, errors = (None, []) if magic else _source_ctx(path, src, lines)
    tokens = ctx.tokens if ctx else [] if magic else _tokenize(src.text)
    return dict(source=source, path=path, orig_lines=orig, lines=lines, magic=magic, ctx=ctx, errors=errors,
        tree=ctx.tree if ctx else None, tokens=tokens, suppressed=ctx.suppressed if ctx else _suppressed_lines(orig, _line_comments(tokens)))

def _cell_issues(cell, align_closers, check_unused=False):
    "Check Python around magics; never propose an edit spanning a command."
    if cell["magic"]: return []
    source, ctx = cell["source"], cell["ctx"]
    issues = _ctx_issues(ctx, check_unused, True, align_closers) if ctx else cell["errors"]
    protected = {i for i,(a,b) in enumerate(zip(cell["orig_lines"], cell["lines"])) if a != b}
    def touches_command(issue):
        for i in protected:
            if issue.lineno - 1 <= i < issue.lineno - 1 + max(1, len(issue.lines)): return True
            if issue.edit and issue.edit[0][0] < ctx.src.offsets[i+1] and issue.edit[0][1] > ctx.src.offsets[i]: return True
        return False
    res = [issue for issue in issues if not touches_command(issue)]
    for issue in res: issue.cell_id, issue._source = cell.get("id"), source
    return res

def _code_cell(cell, path):
    entry = _prepare_cell(cell.source, path)
    orig, d = entry["orig_lines"], cell.directives
    n_raw = sum(1 for l in orig if l.strip() and not l.lstrip().startswith("#|"))
    eval_false = d.get("eval", "").lower() == "false"
    entry.update(id=cell.get("id", "unknown"),
        n=sum(t.type == tokenize.NEWLINE for t in entry["tokens"]) if entry["tree"] else n_raw,
        export=bool(NB_EXPORT_KEYS & d.keys()), exportd="exportd" in d, hide="hide" in d,
        skip=_skip_cell(cell), eval_false=eval_false, mix_exempt=bool(NB_MIX_EXEMPT_KEYS & d.keys()) or eval_false)
    return entry, n_raw

def _prose(cell):
    "Fastship omits directives and headings ending in a dash."
    if cell.directive("chkstyle") == "skip": return False
    copy = mk_cell(cell.source)
    copy.remove_directives()
    s = copy.source.strip()
    return bool(s) and not (s.startswith("#") and s.endswith(" -"))

def _notebook_cells(nb, path: str):
    "Collect code for import and style checks, and mark published prose with None between narrative cells."
    code_cells, narr_cells, module, fm = [], [], None, {}
    for i, cell in enumerate(nb.cells):
        source, typ = cell.source, cell.cell_type
        if typ != "code":
            if typ == "raw" or (typ == "markdown" and i == 0 and source.lstrip().startswith("---")): d = cell_frontmatter(source)
            elif typ == "markdown" and "title" not in fm: d = md_frontmatter(source)
            else: d = {}
            if d: fm.update(d)
            elif typ == "markdown" and _prose(cell): narr_cells.append(None)
            continue
        if module is None: module = cell.directive("default_exp")
        if not source.strip(): continue
        entry, n_raw = _code_cell(cell, path)
        if not entry["magic"]: code_cells.append(entry)
        if n_raw and not entry["skip"] and not entry["hide"]: narr_cells.append(entry)
    return code_cells, narr_cells, module, str2bool(fm.get("skip_showdoc", False))

def _cell_module(cells):
    return ast.Module(body=[stmt for c in cells for stmt in c["tree"].body], type_ignores=[])

def _first_non_export_import_cell_id(cells: list[dict]) -> str | None:
    "First non-exported cell with top-level import/from statements."
    for cell in cells:
        if cell["skip"] or cell["eval_false"]: continue
        if any(isinstance(node, (ast.Import, ast.ImportFrom)) for node in cell["tree"].body): return cell["id"]
    return None

def _check_notebook_unused_imports(cells: list[dict], path: str, issues: list[Issue]):
    "Check unused imports across exported notebook cells; a skipped cell still counts as a user of imports but gets no issues of its own."
    export_cells = [c for c in cells if c["export"] and c["tree"]]
    if not export_cells: return
    export_tree = _cell_module(export_cells)
    imports = _unused_import_items(export_tree, path, _all_exports(export_tree))
    if not imports: return
    # Cell-local line numbers can coincide. Both modules contain the same import nodes.
    origins = {n:c for c in export_cells for n in ast.walk(c["tree"]) if isinstance(n, (ast.Import, ast.ImportFrom))}
    examples = [c for c in cells if not c["export"] and c["tree"]]
    used = set()
    if examples:
        scopes = Checker(_cell_module(export_cells + examples), filename=path).deadScopes
        used = {(v.source, v.name) for s in scopes if isinstance(s, ModuleScope) for v in s.values() if isinstance(v, Importation) and v.used}
    target = _first_non_export_import_cell_id(examples)
    move_hint = "move imports used only in non-exported cells into a non-exported imports cell"
    if target: move_hint = f"move imports used only in non-exported cells to cell {target}"
    for node,unused in imports:
        cell,lineno = origins[node],node.lineno
        if cell["skip"] or lineno in cell["suppressed"]: continue
        node_src = cell["lines"][lineno-1:node.end_lineno]
        moved = [name for name in unused if (node, name) in used]
        dead = [name for name in unused if name not in moved]
        if moved:
            msg = _with_hint(f"exported-cell import only used in non-exported cells: {', '.join(moved)}", move_hint)
            issues.append(Issue("exported-import-nonexport", cell["path"], lineno, msg, node_src, cell_id=cell["id"]))
        if dead:
            msg = _with_hint(f"unused import: {', '.join(dead)}", UNUSED_IMPORT_HINT)
            issues.append(Issue("unused-import", cell["path"], lineno, msg, node_src, cell_id=cell["id"]))

def _has_show_doc(tree) -> bool:
    return any(isinstance(n, ast.Call) and (getattr(n.func, "id", None) == "show_doc" or getattr(n.func, "attr", None) == "show_doc") for n in ast.walk(tree))

def _check_notebook_mixed_imports(cells: list[dict], has_exp: bool, issues: list[Issue]):
    "Flag non-exported cells mixing top-level imports with other code when fastship executes docs cells."
    if not (has_exp or any(c["export"] or (c["tree"] and _has_show_doc(c["tree"])) for c in cells)): return
    for cell in cells:
        if cell["skip"] or cell["mix_exempt"] or not cell["tree"]: continue
        body = cell["tree"].body
        imports = [node for node in body if isinstance(node, (ast.Import, ast.ImportFrom))]
        if not imports or len(imports) == len(body): continue
        lineno = imports[0].lineno
        if lineno in cell["suppressed"]: continue
        msg = _with_hint("cell mixes imports and other code", "put imports in their own cell")
        issues.append(Issue("mixed-imports", cell["path"], lineno, msg, [cell["lines"][lineno - 1]], cell_id=cell["id"]))

def _docment_lines(tree) -> set[int]:
    "Lines whose trailing comments are docments: def headers and annotated assignments."
    lines = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)): lines.update(range(node.lineno, node.body[0].lineno))
        elif isinstance(node, ast.AnnAssign): lines.update(range(node.lineno, node.end_lineno + 1))
    return lines

def _cell_comment_lineno(tokens: list, tree) -> int | None:
    "First line with a comment that is not a directive, pragma, or docment."
    docments = _docment_lines(tree) if tree else set()
    for tok in tokens:
        if tok.type != tokenize.COMMENT or tok.string.startswith("#|") or "chkstyle:" in tok.string: continue
        if tok.start[0] not in docments: return tok.start[0]
    return None

def _narr_issue(cell, issues, rule, msg, hint, *, lineno=None, context_ids=()):
    if lineno is None: lineno = next((i for i,l in enumerate(cell["orig_lines"], 1) if l.strip() and not l.lstrip().startswith("#")), 1)
    if lineno in cell["suppressed"]: return
    issues.append(Issue(rule, cell["path"], lineno, _with_hint(msg, hint), [cell["orig_lines"][lineno - 1]],
        cell_id=cell["id"], context_ids=context_ids))

def _statement_score(tree) -> int:
    "Score tiny functions as 1 total; otherwise definitions cost 3 and other statements 1."
    scopes = (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    docs = {n.body[0] for n in ast.walk(tree) if isinstance(n, scopes) and ast.get_docstring(n) is not None}
    stmts = {n for n in ast.walk(tree)
        if isinstance(n, ast.stmt) and not isinstance(n, (ast.Import, ast.ImportFrom)) and n not in docs}
    score = sum(3 if isinstance(n, scopes[1:]) else 1 for n in stmts)
    for n in stmts:
        if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)): continue
        body = [o for o in n.body if o in stmts]
        if len(body) == 1 and sum(isinstance(o, ast.stmt) for o in ast.walk(body[0])) == 1: score -= 3
    return score

def _is_show_doc_cell(body: list) -> bool:
    "True when every top-level statement in a cell is a `show_doc(...)` call."
    return bool(body) and all(isinstance(s, ast.Expr) and isinstance(s.value, ast.Call) and (
        getattr(s.value.func, "id", None) == "show_doc" or getattr(s.value.func, "attr", None) == "show_doc") for s in body)

def _def_weight(node) -> float:
    "Private single-line defs count as 0.5 toward `too-many-defs`; other top-level defs/classes count as 1."
    priv = node.name.startswith("_") and not node.name.endswith("_")
    return 0.5 if priv and getattr(node, "end_lineno", node.lineno) == node.lineno and len(node.body) == 1 else 1

def _check_cell_defs(c, body, issues):
    defs = [d for d in body if isinstance(d, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    score, over = 0, None
    for d in defs:
        score += _def_weight(d)
        if over is None and score > MAX_CELL_DEFS: over = d
    if over is not None:
        weight = f" (weighted {score:g})" if score != len(defs) else ""
        _narr_issue(c, issues, "too-many-defs", f"cell has {len(defs)} top-level definitions{weight}", "give each idea its own cell", lineno=over.lineno)
    return len(defs)

def _check_cell_content(c, issues):
    if c["export"]: kind, limit, hint = "exported", MAX_EXPORT_CELL_LINES, "split it, e.g. adding methods with @patch"
    else: kind, limit, hint = "example", MAX_EXAMPLE_CELL_LINES, "split it and show the intermediate results"
    if c["n"] > limit: _narr_issue(c, issues, f"long-{kind}-cell", f"{kind} cell has {c['n']} code lines", hint)
    if not c["export"] and (lineno := _cell_comment_lineno(c["tokens"], c["tree"])):
        _narr_issue(c, issues, "comment-in-example", "comment in example cell", "grow it into a markdown cell, splitting the cell if needed", lineno=lineno)

def _check_example_run(c, body, ids, issues):
    if c["export"] or _is_show_doc_cell(body):
        ids.clear()
        return
    if c["exportd"] or any(isinstance(node, (ast.Import, ast.ImportFrom)) for node in body): return
    ids.append(c["id"])
    if len(ids) == MAX_EXAMPLE_RUN + 1:
        _narr_issue(c, issues, "example-run", f"more than {MAX_EXAMPLE_RUN} example cells in a row",
            "introduce what the examples show in markdown", context_ids=tuple(ids[:-1]))

def _check_implementation_run(run, issues):
    if not run: return
    cells, scores, counts = zip(*run)
    score, ndefs = sum(scores), sum(counts)
    if score <= MAX_IMPLEMENTATION_SCORE: return
    first, last = cells[0], cells[-1]
    span = f" across {len(cells)} exported cells" if len(cells) > 1 else ""
    defs = f", {ndefs} def{'s' if ndefs != 1 else ''}" if ndefs else ""
    ids = f"{first['id']}..{last['id']}, " if len(cells) > 1 else ""
    _narr_issue(first, issues, "long-implementation-run",
        f"exported statement score {score}{span}{defs} ({ids}limit {MAX_IMPLEMENTATION_SCORE})",
        "review the amount of implementation between lessons, not individual cell boundaries", context_ids=tuple(c["id"] for c in cells[1:]))

def _check_notebook_narrative(cells: list, has_exp: bool, path: str, issues: list[Issue]):
    "Narrative rules for fastship docs notebooks: keep cells small and interleave markdown prose with the code."
    if not (os.path.basename(path) == "index.ipynb" or has_exp): return
    run, examples, after_prose = [], [], False
    for c in cells:
        if c is None:
            examples.clear()
            after_prose = True
            continue
        body = c["tree"].body if c["tree"] else []
        ndefs = _check_cell_defs(c, body, issues)
        score = _statement_score(c["tree"]) if c["tree"] else c["n"]
        if score:
            if c["export"]: run.append((c, score, ndefs))
            elif after_prose:
                _check_implementation_run(run, issues)
                run.clear()
            after_prose = False
        _check_cell_content(c, issues)
        _check_example_run(c, body, examples, issues)
    _check_implementation_run(run, issues)

def _check_nb(nb, path: str, align_closers: bool = False) -> Issues:
    if (nb_lang(nb) or "python").lower() != "python": return Issues()
    cells, narr_cells, module, skip_showdoc = _notebook_cells(nb, path)
    issues = [issue for cell in cells if not cell["skip"] for issue in _cell_issues(cell, align_closers)]
    _check_notebook_unused_imports(cells, path, issues)
    if not skip_showdoc: _check_notebook_mixed_imports(cells, module is not None, issues)
    _check_notebook_narrative(narr_cells, module is not None, path, issues)
    for issue in issues: issue._nb = nb
    return Issues(issues)

def check_nb(
    nb,                           # In-memory `fastcore.nbio.Notebook` object
    path: str = "notebook.ipynb", # Label used in diagnostics
) -> Issues:                      # `Issues` collection of `Issue` objects
    "Check an in-memory Jupyter notebook for code style, import, and fastship narrative violations."
    return _check_nb(nb, str(path))

def check_notebook(
    path: str | Path, # Path to a `.ipynb` notebook
) -> Issues:          # `Issues` collection of `Issue` objects
    "Check a Jupyter notebook file for code style, import, and fastship narrative violations."
    return _check_nb(read_nb(path), str(path))

def fix_nb(
    nb,                            # In-memory `fastcore.nbio.Notebook` object
    selected: set[str],            # Rule IDs to fix (or `{"all"}`)
    path: str = "notebook.ipynb",  # Label used in diagnostics
) -> bool:                         # `True` when any cell changed
    "Fix an in-memory Jupyter notebook's code cells in place."
    if (nb_lang(nb) or "python").lower() != "python": return False
    changed = False
    for cell in nb.cells:
        if cell.cell_type != "code" or _skip_cell(cell): continue
        fixed, changes = fix_source(cell.source, f"{path}:cell[{cell.get('id', 'unknown')}]", selected - {"unused-import"}, notebook=True)
        if not changes: continue
        cell.source, changed = fixed, True
    return changed

def fix_notebook(
    path: str | Path,   # Path to a `.ipynb` notebook
    selected: set[str], # Rule IDs to fix (or `{"all"}`)
) -> bool:              # `True` when any cell changed and the notebook was written
    "Fix Jupyter notebook code cells in place on disk."
    p = str(path)
    nb = read_nb(p)
    if not fix_nb(nb, selected, p): return False
    write_nb(nb, p)
    return True

def _check_path(path: str | Path, align_closers: bool = False) -> Issues:
    p = str(path)
    if p.endswith(".ipynb"): return _check_nb(read_nb(p), p, align_closers)
    return Issues(source_issues(_read_source(p), p, align_closers=align_closers))

def check_path(
    path: str | Path, # Path to a `.py` or `.ipynb` file
) -> Issues:          # `Issues` collection of `Issue` objects
    "Check a single `.py` or `.ipynb` file for style violations."
    return _check_path(path)

def fix_path(
    path: str | Path,   # Path to a `.py` or `.ipynb` file
    selected: set[str], # Rule IDs to fix (or `{"all"}`)
) -> bool:              # `True` when the file was modified on disk
    "Fix a single `.py` or `.ipynb` file in place."
    p = str(path)
    return fix_notebook(p, selected) if p.endswith(".ipynb") else fix_file(p, selected)

_PY_FLOOR_RE = re.compile(r"^\s*(?:>=|==|~=|>)[\s]*(\d+)(?:\.(\d+))?")

def _project_min_py(data: dict) -> tuple[int, int] | None:
    "Minimum Python `(major, minor)` from `pyproject.toml`, ignoring uv workspace roots."
    spec = None if data.get("tool", {}).get("uv", {}).get("workspace") else data.get("project", {}).get("requires-python")
    floors = [(int(m[1]), int(m[2] or 0)) for part in (spec.split(",") if isinstance(spec, str) else ()) if (m := _PY_FLOOR_RE.match(part))]
    return max(floors) if floors else None

def _cfg_root(root: str) -> str:
    p, git = find_file_parents("pyproject.toml", root), find_file_parents(".git", root)
    if p and git and not p.is_relative_to(git): p = None
    return str(p) if p else (root if os.path.isdir(root) else os.path.dirname(os.path.abspath(root)))

def _as_list(value) -> list[str]:
    "Normalize config/CLI list values."
    if value is None or value is False: return []
    if value is True: return [ALL_RULES]
    if isinstance(value, str): return [part.strip() for part in value.split(",") if part.strip()]
    res = []
    for item in value:
        if item is None: continue
        res += _as_list(item)
    return res

def _rule_set(*values) -> set[str]:
    "Normalize rule list values."
    return {item for value in values for item in _as_list(value)}

def _fix_rule_set(enabled: bool, cli_rules, cfg: dict, ignored: set[str], cli_ignored: set[str]) -> set[str]:
    "Rules selected for fixing."
    if not enabled or ALL_RULES in ignored: return set()
    cli = _rule_set(cli_rules)
    if cli and ALL_RULES not in cli: return (cli & SUPPORTED_FIX_RULES) - cli_ignored
    rules = cli or _rule_set(cfg.get("fix"))
    base = (SUPPORTED_FIX_RULES if ALL_RULES in rules else rules & SUPPORTED_FIX_RULES) if rules else SAFE_FIX_RULES
    return base - ignored

_HELP_EPILOG = r'''config (pyproject.toml):
  [tool.chkstyle] accepts skip_paths, skip-path-re, ignore, fix, nb-narrative, and nb-narrative-skip,
  meanings as the flags above. $XDG_CONFIG_HOME/chkstyle/config.toml (~/.config by default) holds
  the same keys at top level for every project; a project's lists add to it, and its other keys win.
  CLI skip flags override config; --ignore adds to it.
  Use --show-rule to see each violation's rule id (what ignore, fix, and --fix-rule take).
  Bare --fix runs safe fixers only; pass --fix-rule (or --fix-rule all) for risky fixers (unused-import).
  Use --summary for compact counts by category, rule, and file or root path.

skip pragmas (comments in the code being checked):
  x = 1  # chkstyle: ignore           ignore this line (or put the pragma alone on the line above)
  x = f(a,  # chkstyle: ignore-node   ignore the whole statement starting on this line
  # chkstyle: off                     ignore until "# chkstyle: on"
  # chkstyle: skip                    skip a .py file (must be in its first 5 lines)

notebooks:
  .ipynb files are checked automatically; violations show cell id and in-cell line
  number. Use #| chkstyle: skip in the leading directives or set metadata.nbdev.chkstyle
  to "skip", even if the cell cannot parse. Cells calling ship_export() or nbdev_export() are skipped.
  Narrative rules (fastship notebooks with a `default_exp` cell, and index.ipynb) check
  that markdown prose accompanies the code; nb-narrative = false in config disables them all.

Exit status is 1 for style violations. Design smells are advisory. Full rule list with examples: README.md.
'''


"""## CLI"""

def main(
    argv: list[str], # Argument vector including program name (e.g. `sys.argv`)
) -> int:            # `0` when clean, disabled or reporting smells, `1` when violations remain
    "Parse CLI arguments, apply `--fix` if requested, print violations, and return exit status."
    import argparse
    parser = argparse.ArgumentParser(description="Check Python files and Jupyter notebooks for style violations",
        epilog=_HELP_EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="*", default=["."], help="Files and/or directories to check")
    parser.add_argument("--skip-path", action="append", default=None, help="Path to skip (repeatable)")
    parser.add_argument("--skip-path-re", help="Regex to skip normalized paths (uses Python re.match)")
    parser.add_argument("--ignore", action="append", default=None, help="Rule id to ignore (repeatable or comma-separated)")
    parser.add_argument("--smells", action="store_true", help="Only report smells (advisory, never applies fixes)")
    parser.add_argument("--metrics", action="store_true", help="Write package, module, class and function metrics as CSV instead of checking or fixing")
    parser.add_argument("--group", choices=METRIC_GROUPS, help="Select a group of metric columns or smell findings")
    parser.add_argument("--workspace", metavar="DIR", help="Use the cached nlines index for workspace callers and cross-repo smells")
    parser.add_argument("--fix", action="store_true", help="Fix safe mechanical violations in place before checking (use --fix-rule for risky fixers)")
    parser.add_argument("--fix-rule", action="append", default=None, help="Rule id to fix (repeatable or comma-separated)")
    parser.add_argument("--show-rule", action="store_true", help="Show rule ids in violation output")
    parser.add_argument("--summary", action="store_true", help="Print counts by category or group, rule, and file/path")
    parser.add_argument("--context", type=int, default=None, help="Show full offending cells/lines with N surrounding cells/lines")
    args = parser.parse_args(argv[1:])
    if args.group and not (args.metrics or args.smells): parser.error("--group requires --metrics or --smells")
    if args.workspace and not (args.metrics or args.smells): parser.error("--workspace requires --metrics or --smells")
    try: return _run(args)
    except (ImportError, FileNotFoundError) as e:
        if not args.workspace: raise
        parser.error(str(e))

def _run(args):
    if args.metrics:
        import csv
        rows = metrics(args.paths, group=args.group, workspace=args.workspace, skip_paths=args.skip_path, skip_path_re=args.skip_path_re)
        if rows:
            present = {k for row in rows for k in row}
            fields = [k for k in _metric_columns() if k in present]
            writer = csv.DictWriter(sys.stdout, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
        return 0
    issues = _check_paths(args)
    if issues is None: return 0
    _print_issues(issues, args)
    return 0 if args.smells else int(bool(issues))

def _ignored_rules(cfg, data, cli_ignored):
    ignored = _rule_set(cfg.get("ignore")) | cli_ignored
    if not cfg.get("nb-narrative", cfg.get("nb_narrative", True)): ignored |= NB_NARRATIVE_RULES
    if (min_py := _project_min_py(data)) and min_py >= (3, 12): ignored.add("py312-string")
    return ignored

def _groups(roots, skip_paths, skip_path_re):
    seen = set()
    for root in roots:
        cfg_root = _cfg_root(root)
        cfg, data = _project_config(cfg_root)
        if cfg.get("disabled"): continue
        skips = skip_paths if skip_paths is not None else cfg.get("skip_paths", [])
        files = [root] if os.path.isfile(root) else iter_py_files(root, skip_path_re or cfg.get("skip-path-re"), skips)
        paths = [p for p in files if p not in seen]
        seen.update(paths)
        yield root, cfg_root, cfg, data, paths

def _review(paths, workspace=None, *, smells=True):
    from .review import Review
    result = Review()
    for path in paths: result.file(path)
    return result.finish(workspace=workspace, smells=smells)

def metrics(paths=".", *, group=None, workspace=None, skip_paths=None, skip_path_re=None):
    "Feature rows for functions, classes, modules and packages. Select columns by group: design, maintainability or risk. The import graph spans all paths. Pass workspace to include production caller estimates from its nlines index."
    roots = [str(p) for p in L(paths)]
    files = (p for *_,paths in _groups(roots, skip_paths, skip_path_re) for p in paths)
    rows = list(_review(files, workspace, smells=False).records())
    return _metric_rows(rows, group)

def _check_paths(args):
    "Check each path with its root's configuration. Return None when all roots are disabled."
    all_issues, file_roots, ignores, enabled = [], {}, {}, False
    cli_ignored = _rule_set(args.ignore)
    for root,cfg_root,cfg,data,paths in _groups(args.paths, args.skip_path, args.skip_path_re):
        enabled = True
        ignored = _ignored_rules(cfg, data, cli_ignored)
        file_roots.update(dict.fromkeys(paths, root.rstrip("/") or root))
        if args.smells:
            ignores.update(dict.fromkeys(paths, ignored))
            continue
        narr_skips = _as_list(cfg.get("nb_narrative_skip"))
        fix_rules = _fix_rule_set(args.fix, args.fix_rule, cfg, ignored, cli_ignored)
        for path in paths:
            if fix_rules: fix_path(path, fix_rules)
            f_ign = ignored | NB_NARRATIVE_RULES if _path_matches(path, narr_skips, cfg_root) else ignored
            all_issues += _filter_violations(_check_path(path, "closing-bracket" in f_ign), f_ign)
    if not enabled: return None
    if args.smells:
        all_issues = [i for i in _review(file_roots, args.workspace).issues
            if i.rule not in ignores[i.path] and (not args.group or i.group==args.group)]
    return Issues(sorted(all_issues, key=lambda i: (i.group, i.loc, i.lineno, i.rule, i.msg)),
        file_roots=file_roots, multi_root=len(args.paths) > 1 and any(os.path.isdir(p) for p in args.paths))

def _print_issues(issues, args):
    if args.summary:
        print(issues.summary("smell" if args.smells else "violation"))
        return
    if args.context is not None:
        if issues: print(issues.view(args.context))
    else:
        for issue in issues: print(issue.compact(args.show_rule))
    if args.smells:
        print(f"found {len(issues)} potential smell(s)")
        return
    print(f"found {len(issues)} potential violation(s)")
    if issues:
        print("Style guidance: fix violations in the spirit of the fast.ai style guide.")
        print("Aim for code that is elegant, readable, and concise, not merely checker-compliant.")
        print("Never apply a change that satisfies chkstyle but makes the code less clear.")

def cli() -> None:
    "Console entrypoint (`chkstyle`) running `main(sys.argv)` and exiting with its status code."
    raise SystemExit(main(sys.argv))

if __name__ == "__main__": cli()
