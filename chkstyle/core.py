r"""Style checker and safe auto-fixer for fast.ai Python and fastship notebook conventions.

Run `chkstyle` from the command line or call `check_source`, `fix_source`, `check_path`, and `fix_path` from Python. Configure rules under `[tool.chkstyle]` in `pyproject.toml` (merged onto `$XDG_CONFIG_HOME/chkstyle/config.toml`), or suppress inline with `# chkstyle: ignore`, `# chkstyle: ignore-node`, `# chkstyle: off`/`on`, and `# chkstyle: skip`.

```{python}
assert check_source("x = 1; y = 2\n", "demo.py")[0].rule == "semicolon"
fixed, n = fix_source("x = 1; y = 2\n", "demo.py", {"semicolon"})
assert fixed == "x = 1\ny = 2\n" and n == 1
```
"""
# - title: Style checker and fixer

import ast, functools, inspect, io, keyword, math, os, re, sys, tokenize, warnings
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from fastcore.basics import PrettyString, merge_ranges
from fastcore.foundation import L
from fastcore.meta import delegates
from fastcore.nbio import CellRow, FoundCells, Notebook, dir_tag, is_export_call, nb_lang, prev_line, read_nb, write_nb
from fastcore.tools import view_lines
from pyflakes.checker import Checker, ClassScope, ExportBinding, Importation, ModuleScope, StarImportation
from fastcore.xdg import xdg_config_home
from fastcore.xtras import find_file_parents, md_blocks, md_unwrap
from rgapi import fd

__all__ = [
    "Issue", "Issues", "user_config", "load_config", "iter_py_files",
    "source_issues", "fix_source", "check_source", "check_file", "fix_file",
    "check_nb", "check_notebook", "fix_nb", "fix_notebook", "check_path", "fix_path",
    "main", "cli", "SUPPORTED_FIX_RULES", "SAFE_FIX_RULES", "RISKY_FIX_RULES",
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
STRING_PART_TYPES = {getattr(tokenize, n) for n in ("FSTRING_MIDDLE", "FSTRING_END", "TSTRING_MIDDLE", "TSTRING_END") if hasattr(tokenize, n)}
_LEN_EXEMPT_TOKS = {tokenize.STRING, tokenize.COMMENT} | {t for t in (_FSTART, _TSTART) if t} | STRING_PART_TYPES
NB_NARRATIVE_RULES = set("too-many-defs long-exported-cell long-example-cell long-implementation-run comment-in-example example-run dangling-colon".split())
MAX_CELL_DEFS, MAX_EXPORT_CELL_LINES, MAX_EXAMPLE_CELL_LINES = 3, 50, 10
MAX_IMPLEMENTATION_SCORE, MAX_EXAMPLE_RUN, MAX_LOOP_LINES = 24, 3, 20
SUPPORTED_FIX_RULES = set("consecutive-short-imports continuation-indent closing-bracket dict-literal hard-wrapped-docstring inefficient-multiline-expression lhs-assignment-annotation multi-line-from-import nested-builder-call nested-generics semicolon single-line-docstring single-statement-body unused-import".split())
RISKY_FIX_RULES = {"continuation-indent", "inefficient-multiline-expression", "unused-import"}
SAFE_FIX_RULES = SUPPORTED_FIX_RULES - RISKY_FIX_RULES
COMPOUND_NODES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try, ast.FunctionDef,
    ast.AsyncFunctionDef, ast.ClassDef)

_CATS = ("safe-fix", "risky-fix", "manual", "narrative")

def _cat_str(counts: dict[str, int]) -> str: return ", ".join(f"{c}: {counts[c]}" for c in _CATS if counts.get(c))

def _view_cell_group(grp: list, nb=None, context: int = 0, *, before: int = 0, after: int = 0,
    summary: bool = False, lnhashs: bool = False, nums: bool = True, maxlen: int = 180) -> str:
    if context: before = after = context
    grp = sorted(grp, key=lambda i: i.lineno)
    first = grp[0]
    heads = [i._head() for i in grp]
    ctx_ids = list(dict.fromkeys(cid for i in grp for cid in i.context_ids if cid != first.cell_id))
    fc = Notebook(nb or first._nb or read_nb(first.path)).find_cells(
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
    edit: tuple[int, int, str] | None = None  # Optional `(start_offset, end_offset, replacement)` safe fix
    cell_id: str | None = None                # Notebook cell identifier (`None` for Python files)
    context_ids: tuple[str, ...] = ()         # Related/preceding cell identifiers for cross-cell rules
    _nb: object = field(default=None, repr=False, compare=False)
    _source: str | None = field(default=None, repr=False, compare=False)

    @property
    def category(self) -> str:
        if self.rule in NB_NARRATIVE_RULES: return "narrative"
        if self.edit is None: return "manual"
        return "safe-fix" if self.rule in SAFE_FIX_RULES else "risky-fix" if self.rule in RISKY_FIX_RULES else "manual"

    @property
    def loc(self) -> str: return f"{self.path}:cell[{self.cell_id}]" if self.cell_id else self.path

    def preview(self, maxlen: int = 180) -> str:
        "Compact one-line summary preview of this issue."
        pre = f"{self.path}:{self.cell_id}:{self.lineno}" if self.cell_id else f"{self.path}:{self.lineno}"
        return prev_line("\n".join(self.lines), maxlen, f"{pre} [{self.rule}]", " ")

    def _head(self) -> str: return f"# {self.loc}:{self.lineno}: [{self.rule}] {self.msg}"

    def __repr__(self) -> str:
        head = self._head()
        return "\n".join([head, *self.lines]) if self.lines else head

    def view(self, context: int = 0, *, before: int = 0, after: int = 0, summary: bool = False,
        lnhashs: bool = False, nums: bool = True, maxlen: int = 180) -> PrettyString:
        "Show this issue with full cell or file lines and optional surrounding context."
        if self.cell_id is not None:
            return PrettyString(_view_cell_group([self], context=context, before=before, after=after,
                summary=summary, lnhashs=lnhashs, nums=nums, maxlen=maxlen))
        if context: before = after = context
        if summary: return PrettyString(self.preview(maxlen))
        src = self._source if self._source is not None else Path(self.path).read_text(encoding="utf-8")
        return PrettyString(f"{self._head()}\n{view_lines(src, max(1, self.lineno - before), self.lineno + max(1, len(self.lines)) - 1 + after, nums=nums, lnhashs=lnhashs)}")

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
        out.append(f"{len(self)} issue(s) ({_cat_str(Counter(i.category for i in self))})" if self else "0 issues")
        return PrettyString("\n".join(out))

    def __repr__(self) -> str: return str(self.show(rows=25))

    def summary(self) -> PrettyString:
        "Violation totals by category, rule, and file or root path."
        roots = self.file_roots if self.file_roots is not None else {i.path: i.path for i in self}
        n_files = len(roots)
        if not self: return PrettyString(f"0 violations in {n_files} file(s)")
        by_cat, by_rule, by_group = Counter(i.category for i in self), {}, {}
        for i in self:
            rc = by_rule.setdefault(i.rule, {})
            rc[i.category] = rc.get(i.category, 0) + 1
            grp = roots.get(i.path, i.path) if self.multi_root else (os.path.relpath(i.path, r) if (r := roots.get(i.path)) and os.path.isdir(r) else i.path)
            gc = by_group.setdefault(grp, {})
            gc[i.category] = gc.get(i.category, 0) + 1
        out = [f"{len(self)} violation(s) in {len({i.path for i in self})}/{n_files} file(s) ({_cat_str(by_cat)})", "", "By rule:"]
        rw = max(len(r) for r in by_rule)
        out += [f"  {sum(rc.values()):4d}  {r:<{rw}}  [{next(iter(rc)) if len(rc) == 1 else _cat_str(rc)}]"
            for r, rc in sorted(by_rule.items(), key=lambda kv: (-sum(kv[1].values()), kv[0]))]
        if self.multi_root or n_files > 1:
            out += ["", "By path:" if self.multi_root else "By file:"]
            gw = max(len(g) for g in by_group)
            out += [f"  {sum(gc.values()):4d}  {g:<{gw}}  ({_cat_str(gc)})" for g, gc in sorted(by_group.items(), key=lambda kv: (-sum(kv[1].values()), kv[0]))]
        return PrettyString("\n".join(out))

    @delegates(Issue.view)
    def view(self, context: int = 0, **kwargs) -> PrettyString:
        "Show every issue with full source and optional surrounding context, printing each notebook cell once."
        groups, nbs = {}, {}
        for idx, i in enumerate(self): groups.setdefault((i.path, i.cell_id) if i.cell_id is not None else (None, idx), []).append(i)
        blocks = [_view_cell_group(g, next((i._nb for i in g if i._nb is not None), None) or nbs.setdefault(g[0].path, read_nb(g[0].path)),
            context=context, **kwargs) if g[0].cell_id is not None else str(g[0].view(context=context, **kwargs)) for g in groups.values()]
        return PrettyString("\n\n".join(blocks))

@dataclass
class _SourceCtx:
    "Parsed source plus derived checker/fixer state."
    source: str; path: str; lines: list[str]; source_lines: list[str]; tree: object; offsets: list[int]
    tokens: list; comments: dict[int, str]; suppressed: set[int]; str_spans: dict; line_infos: dict; class_fields: set

_LIST_KEYS = ("skip_paths", "ignore", "fix")

def _norm_keys(cfg: dict) -> dict:
    "Fold the `skip-paths` spelling into `skip_paths`."
    cfg = dict(cfg)
    if "skip-paths" in cfg: cfg["skip_paths"] = _as_list(cfg.pop("skip-paths")) + _as_list(cfg.get("skip_paths"))
    return cfg

"""## Configuration and discovery"""


def user_config() -> dict:
    "Load global settings from `$XDG_CONFIG_HOME/chkstyle/config.toml` (`~/.config` by default)."
    p = xdg_config_home() / "chkstyle" / "config.toml"
    return _norm_keys(p.read_toml() if p.is_file() else {})

def load_config(
    root: str = ".", # Project directory containing `pyproject.toml`
) -> dict:           # Merged user and `[tool.chkstyle]` configuration dict
    "Load `[tool.chkstyle]` from `root/pyproject.toml` merged onto `user_config()` (lists concatenate, skip regexes join, scalars override)."
    p = Path(root) / "pyproject.toml"
    user, proj = user_config(), _norm_keys((p.read_toml() if p.is_file() else {}).get("tool", {}).get("chkstyle", {}))
    cfg = {**user, **proj}
    for k in _LIST_KEYS:
        if k in user and k in proj: cfg[k] = _as_list(user[k]) + _as_list(proj[k])
    if user.get("skip-path-re") and proj.get("skip-path-re"): cfg["skip-path-re"] = f"(?:{user['skip-path-re']})|(?:{proj['skip-path-re']})"
    return cfg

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

def _dict_keyword_keys(node) -> list[str] | None:
    "Dict keys that can be represented as kwargs."
    keys = []
    for key in node.keys:
        if not isinstance(key, ast.Constant) or not isinstance(key.value, str): return None
        if not key.value.isidentifier() or keyword.iskeyword(key.value): return None
        keys.append(key.value)
    return keys if len(keys) == len(set(keys)) else None

def _is_docstring_stmt(stmt) -> bool: return isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)

@functools.lru_cache(maxsize=8)
def _source_lines(source: str) -> list[str]: return source.splitlines(True)

def _get_source_segment(source: str, node) -> str | None:
    "`ast.get_source_segment`, with the line split cached per source so a file stays linear however many nodes are asked about"
    if getattr(node, "end_lineno", None) is None or getattr(node, "lineno", None) is None: return None
    lines = _source_lines(source)[node.lineno-1:node.end_lineno]
    if not lines: return None
    lines[-1] = lines[-1].encode("utf-8")[:node.end_col_offset].decode("utf-8")
    lines[0] = lines[0].encode("utf-8")[node.col_offset:].decode("utf-8")
    return "".join(lines)

def _segment_lines(source: str, node) -> list[str]:
    seg = _get_source_segment(source, node)
    if not seg: return []
    return [line.rstrip() for line in seg.splitlines()]

def _node_lines(source: str, lines: list[str], node) -> list[str]:
    seg = _segment_lines(source, node)
    if seg: return seg
    lineno = getattr(node, "lineno", None)
    if lineno and 1 <= lineno <= len(lines): return [lines[lineno - 1].rstrip("\n")]
    return []

def _first_line_indent(lines: list[str], lineno: int | None) -> int:
    if not lineno or not 1 <= lineno <= len(lines): return 0
    return _line_indent(lines[lineno - 1])

def _combined_len(seg_lines: list[str], indent: int) -> int: return sum(len(line.strip()) for line in seg_lines) + indent

def _line_indent(line: str) -> int: return len(line) - len(line.lstrip())

def _is_inefficient_multiline(seg_lines: list[str], indent: int, has_comment: bool | None = None) -> bool:
    if len(seg_lines) <= 1: return False
    if has_comment if has_comment is not None else any("#" in line for line in seg_lines): return False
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

def _with_hint(msg: str, hint: str | None = None) -> str:
    "Attach optional fix hint to violation message."
    return f"{msg} (hint: {hint})" if hint else msg

def _filter_violations(issues: list[Issue], ignored: set[str] | None = None) -> list[Issue]:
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

def _has_pragma(line, pragma):
    "Check if line has pragma in a comment (after #)."
    idx = line.find(pragma)
    if idx == -1: return False
    comment_idx = line.find('#')
    return comment_idx != -1 and comment_idx < idx

def _tokenize(source: str) -> list:
    try: return list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (tokenize.TokenError, IndentationError): return []

def _line_comments(tokens: list) -> dict[int, str]: return {t.start[0]: t.string for t in tokens if t.type == tokenize.COMMENT}

def _ignored_line_len_token_spans(source: str, lines: list[str], tokens: list | None = None) -> dict:
    "Return line->column spans ignored for line length."
    spans = {}
    for tok in (_tokenize(source) if tokens is None else tokens):
        if tok.type not in _LEN_EXEMPT_TOKS: continue
        srow, scol = tok.start
        erow, ecol = tok.end
        if not (1 <= srow <= len(lines) and 1 <= erow <= len(lines)): continue
        if srow == erow:
            spans.setdefault(srow, []).append((scol, ecol))
            continue
        spans.setdefault(srow, []).append((scol, len(lines[srow - 1])))
        for row in range(srow + 1, erow): spans.setdefault(row, []).append((0, len(lines[row - 1])))
        spans.setdefault(erow, []).append((0, ecol))
    return spans

def _token_line_infos(source: str, tokens: list | None = None) -> dict:
    "Return line start bracket stack and code tokens."
    infos, stack = {}, []
    skip = {tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, tokenize.COMMENT, tokenize.ENDMARKER}
    for tok in (_tokenize(source) if tokens is None else tokens):
        row = tok.start[0]
        info = infos.setdefault(row, {"stack": tuple(stack), "tokens": [], "newline": False})
        if tok.type == tokenize.NEWLINE: info["newline"] = True
        if tok.type in skip: continue
        info["tokens"].append(tok)
        if tok.type == tokenize.OP and tok.string in "([{": stack.append(row)
        elif tok.type == tokenize.OP and tok.string in ")]}" and stack: stack.pop()
    return infos

def _import_name(alias, from_import: bool=False) -> str:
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

def _unused_import_items(tree, path: str, extra_exports: set[str] | None = None) -> list[tuple]:
    "Return unused import `(node, names, kind)` tuples, excluding package `__init__.py`."
    if os.path.basename(path) == "__init__.py": return []
    by_node = {}
    for scope in Checker(tree, filename=path).deadScopes:
        if isinstance(scope, ClassScope): continue
        kind = "module" if isinstance(scope, ModuleScope) else "function"
        ab = scope.get("__all__")
        keep = (set(ab.names) if isinstance(ab, ExportBinding) else set()) | (extra_exports if extra_exports and kind == "module" else set())
        for v in scope.values():
            if isinstance(v, Importation) and not isinstance(v, StarImportation) and not v.used and v.name not in keep:
                by_node.setdefault(v.source, [v.source, [], kind])[1].append(v.name)
    return sorted((tuple(x) for x in by_node.values()), key=lambda x: x[0].lineno)

def _is_short_single_import(node, lines: list[str], comments: dict[int, str] | None = None) -> bool:
    "Check if node is a short single-module import."
    if not isinstance(node, ast.Import): return False
    if getattr(node, "end_lineno", node.lineno) != node.lineno or len(node.names) != 1: return False
    line = lines[node.lineno - 1].rstrip("\n")
    if not line.strip().startswith("import "): return False
    has_c = (node.lineno in comments) if comments is not None else ("#" in line)
    return len(line) < 50 and not has_c

def _import_names_src(nodes: list, lines: list[str]) -> str:
    "Joined module names for a run of import statements."
    return ", ".join(lines[node.lineno - 1].strip().removeprefix("import ").strip() for node in nodes)

def _combined_import_len(nodes: list, lines: list[str]) -> int:
    "Combined length for a run of import statements."
    return _first_line_indent(lines, nodes[0].lineno) + len("import ") + len(_import_names_src(nodes, lines))

def _line_len_without_spans(line: str, spans: list[tuple]) -> int:
    "Length after removing span ranges from a line."
    return len(line) - sum(b - a for a, b in merge_ranges(spans, 0, len(line)))

def _should_skip_file(lines: list[str]) -> bool: return any(_has_pragma(line, "chkstyle: skip") for line in lines[:5])
def _skip_cell(source: str, lines: list[str]) -> bool: return _should_skip_file(lines) or is_export_call(source)

def _line_has_pragma(line: str, lineno: int, pragma: str, comments: dict[int, str] | None) -> bool:
    return (pragma in comments.get(lineno, "")) if comments is not None else _has_pragma(line, pragma)

def _suppressed_lines(lines: list[str], comments: dict[int, str] | None = None) -> set[int]:
    suppressed, off, ignore_next = set(), False, False
    for lineno, line in enumerate(lines, start=1):
        stripped = line.strip()
        if _line_has_pragma(line, lineno, "chkstyle: on", comments):
            off = ignore_next = False
            continue
        if _line_has_pragma(line, lineno, "chkstyle: off", comments):
            off, ignore_next = True, False
            suppressed.add(lineno)
            continue
        if off: suppressed.add(lineno)
        if _line_has_pragma(line, lineno, "chkstyle: ignore", comments):
            if stripped.startswith("#"): ignore_next = True
            else: suppressed.add(lineno)
        elif ignore_next and stripped and not stripped.startswith("#"):
            suppressed.add(lineno)
            ignore_next = False
    return suppressed

def _node_suppressed_lines(lines: list[str], tree, comments: dict[int, str] | None = None) -> set[int]:
    "Lines covered by nodes starting on a `chkstyle: ignore-node` line (a comment-only pragma marks the next line)."
    marked = {i + line.strip().startswith("#") for i, line in enumerate(lines, start=1)
        if _line_has_pragma(line, i, "chkstyle: ignore-node", comments)}
    if not marked: return set()
    spans = [(n.lineno, n.end_lineno) for n in ast.walk(tree) if getattr(n, "lineno", None) in marked and getattr(n, "end_lineno", None)]
    return {i for s, e in spans for i in range(s, e + 1)}

def _line_offsets(source: str) -> list[int]:
    "Starting offset for each 1-based source line."
    offsets, pos = [], 0
    for line in source.splitlines(True):
        offsets.append(pos)
        pos += len(line)
    if not offsets: offsets.append(0)
    return offsets

def _col_chars(line: str, col: int) -> int:
    "Character offset for UTF-8 byte column `col` of `line`."
    return len(line.encode("utf-8")[:col].decode("utf-8", "ignore"))

def _node_span(node, ctx: _SourceCtx) -> tuple[int, int]:
    "Absolute source span for an AST node, converting its UTF-8 byte columns to character offsets."
    start = ctx.offsets[node.lineno - 1] + _col_chars(ctx.source_lines[node.lineno - 1], node.col_offset)
    end = ctx.offsets[node.end_lineno - 1] + _col_chars(ctx.source_lines[node.end_lineno - 1], node.end_col_offset)
    return start, end

def _line_span(source_lines: list[str], offsets: list[int], start: int, end: int | None = None) -> tuple[int, int]:
    "Absolute source span for inclusive 1-based line range."
    end = start if end is None else end
    return offsets[start - 1], offsets[end - 1] + len(source_lines[end - 1])

def _line_ending(line: str) -> str:
    if line.endswith("\r\n"): return "\r\n"
    if line.endswith("\n"): return "\n"
    return ""

def _line_body(line: str) -> str:
    "Line without ending."
    return line.removesuffix("\n").removesuffix("\r")

def _span_has_comment(ctx: _SourceCtx, start: int, end: int | None = None) -> bool:
    return any(i in ctx.comments for i in range(start, (start if end is None else end) + 1))

def _node_has_comment(ctx: _SourceCtx, node) -> bool: return _span_has_comment(ctx, node.lineno, getattr(node, "end_lineno", node.lineno))

def _apply_edits(source: str, edits: list) -> str:
    "Apply non-overlapping source edits from bottom to top."
    last_start = len(source) + 1
    for start,end,repl in sorted(edits, key=lambda edit: (edit[0], edit[1]), reverse=True):
        if end > last_start: continue
        source = source[:start] + repl + source[end:]
        last_start = start
    return source

def _rule_enabled(rule: str, selected: set[str]) -> bool:
    "Check whether a rule is selected."
    return ALL_RULES in selected or rule in selected

def _all_assign_lines(tree):
    "Line ranges of __all__ assignments (auto-generated by fastship)."
    lines = set()
    for node in ast.iter_child_nodes(tree):
        if _is_all_assign(node, "__all__"): lines.update(range(node.lineno, node.end_lineno + 1))
    return lines

def _source_ctx(source: str, path: str) -> tuple[_SourceCtx | None, list[Issue]]:
    "Build source context or syntax issue."
    lines = source.splitlines()
    if _should_skip_file(lines): return None, []
    try: tree = ast.parse(source, filename=path)
    except SyntaxError as e: return None, [Issue("syntax-error", path, e.lineno or 1, f"syntax error: {e.msg}", [], _source=source)]
    source_lines = source.splitlines(True)
    tokens = _tokenize(source)
    comments = _line_comments(tokens)
    suppressed = _suppressed_lines(lines, comments) | _all_assign_lines(tree) | _node_suppressed_lines(lines, tree, comments)
    offsets = _line_offsets(source)
    ctx = _SourceCtx(source, path, lines, source_lines, tree, offsets, tokens, comments, suppressed,
        _ignored_line_len_token_spans(source, lines, tokens), _token_line_infos(source, tokens), _class_annassigns(tree))
    return ctx, []

def _new_issue(ctx: _SourceCtx, rule: str, lineno: int, msg: str, lines: list[str], edit=None) -> Issue | None:
    "Create issue unless the line is suppressed."
    if lineno in ctx.suppressed: return None
    return Issue(rule, ctx.path, lineno, msg, lines, edit, _source=ctx.source)

def _append_issue(issues: list[Issue], issue: Issue | None):
    if issue is not None: issues.append(issue)

def _node_edit(ctx: _SourceCtx, node, repl: str) -> tuple[int, int, str]:
    "Edit replacing an AST node."
    return *_node_span(node, ctx), repl

def _alias_src(alias) -> str: return alias.name if alias.asname is None else f"{alias.name} as {alias.asname}"

def _from_import_src(node, names: list | None = None) -> str:
    "Single-line from import source."
    mod = "." * node.level + (node.module or "")
    return f"from {mod} import {', '.join(_alias_src(alias) for alias in (names or node.names))}"

def _comma_pieces(repl: str) -> list[str] | None:
    "Split a single-line expression after commas at the shallowest bracket depth."
    if "\n" in repl: return None
    try: tokens = list(tokenize.generate_tokens(io.StringIO(repl).readline))
    except tokenize.TokenError: return None
    depth, cols = 0, {}
    for tok in tokens:
        if tok.type != tokenize.OP: continue
        if tok.string in "([{": depth += 1
        elif tok.string in ")]}": depth -= 1
        elif tok.string == "," and depth > 0: cols.setdefault(depth, []).append(tok.end[1])
    if not cols: return None
    splits = cols[min(cols)]
    return [repl[start:end].strip() for start,end in zip([0] + splits, splits + [len(repl)])]

def _resplit(repl: str, col: int, indent: int) -> str | None:
    "Re-split a too-long one-line expression after shallowest-depth commas, packing lines to `COMBINE_WIDTH`."
    pieces = _comma_pieces(repl)
    if not pieces: return None
    pad = " " * (indent + 4)
    lines, cur, budget = [], pieces[0], COMBINE_WIDTH - col
    if len(cur) > budget: return None
    for piece in pieces[1:]:
        if len(cur) + 1 + len(piece) <= budget: cur += " " + piece
        else:
            lines.append(cur)
            cur, budget = pad + piece, COMBINE_WIDTH
            if len(cur) > budget: return None
    lines.append(cur)
    if _is_inefficient_multiline(lines, indent): return None
    res = "\n".join(lines)
    try: ast.parse(res, mode="eval")
    except SyntaxError: return None
    return res


def _dict_fix_src(node, source: str, indent: int) -> str | None:
    "Replacement source for an eligible dict literal."
    keys = _dict_keyword_keys(node)
    if not keys or any(value is None for value in node.values): return None
    parts = []
    for key,value in zip(keys, node.values):
        val_src = _get_source_segment(source, value)
        if val_src is None: return None
        parts.append(f"{key}={val_src.strip()}")
    res = f"dict({', '.join(parts)})"
    if indent + len(res) <= COMBINE_WIDTH: return res
    return _resplit(res, node.col_offset, indent)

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

def _single_docstring_issue(ctx: _SourceCtx, stmt) -> Issue | None:
    "Issue for a one-line docstring using triple quotes."
    doc = stmt.value.value
    if "\n" in doc: return None
    seg = _get_source_segment(ctx.source, stmt) or ""
    if not re.match(r'^[ \t]*[rRuUbBfF]*\"\"\"', seg): return None
    edit = None if _node_has_comment(ctx, stmt) else _node_edit(ctx, stmt, repr(doc))
    msg = _with_hint("single-line docstring uses triple quotes", "use single quotes or double quotes for one-line docstrings")
    return _new_issue(ctx, "single-line-docstring", stmt.lineno, msg, _node_lines(ctx.source, ctx.lines, stmt), edit)

_TRIPLE_STR_RE = re.compile(r'^([rRuUbB]*)("""|\'\'\')([\s\S]*)\2$')

def _unwrap_docstring_src(seg: str, unwrapped: str) -> str | None:
    "Safely unwrap prose lines inside a triple-quoted docstring literal, returning replacement source or `None`."
    m = _TRIPLE_STR_RE.match(seg)
    if not m or "\\\n" in seg: return None
    pre, quote, body = m.groups()
    raw = body.split("\n")
    has_close_line = len(raw) > 1 and not raw[-1].strip()
    close_indent = raw[-1] if has_close_line else ""
    inner = raw[:-1] if has_close_line else raw
    indents = [l[:len(l) - len(l.lstrip(" \t"))] for l in inner[1:] if l.strip()]
    indent = min(indents, key=len) if indents else ""
    dedented = [inner[0]] + [l[len(indent):] if l.startswith(indent) else l for l in inner[1:]]
    new_lines = md_unwrap("\n".join(dedented)).split("\n")
    reindented = [new_lines[0]] + [f"{indent}{l}" if l else "" for l in new_lines[1:]]
    if has_close_line: reindented.append(close_indent)
    cand = pre + quote + "\n".join(reindented) + quote
    try: val = ast.literal_eval(cand)
    except Exception: return None
    return cand if isinstance(val, str) and inspect.cleandoc(val) == unwrapped else None

def _wrapped_docstring_issue(ctx: _SourceCtx, stmt) -> Issue | None:
    "Issue (with safe edit) for hard-wrapped prose paragraphs in a docstring."
    doc = stmt.value.value
    if "\n" not in doc: return None
    clean = inspect.cleandoc(doc)
    if not any(b.kind == "para" and len(b.lines) > 1 for b in md_blocks(clean)): return None
    seg = _get_source_segment(ctx.source, stmt) or ""
    repl = None if _node_has_comment(ctx, stmt) else _unwrap_docstring_src(seg, md_unwrap(clean))
    edit = None if repl is None else _node_edit(ctx, stmt, repl)
    msg = _with_hint("hard-wrapped prose in docstring", "keep each prose paragraph on one line; use blank lines between paragraphs")
    return _new_issue(ctx, "hard-wrapped-docstring", stmt.lineno, msg, _node_lines(ctx.source, ctx.lines, stmt), edit)

def _docstring_issues(ctx: _SourceCtx, stmt) -> list[Issue]:
    return [i for i in (_single_docstring_issue(ctx, stmt), _wrapped_docstring_issue(ctx, stmt)) if i is not None]

def _long_loop_issue(ctx: _SourceCtx, node) -> Issue | None:
    "Issue for a loop body exceeding `MAX_LOOP_LINES` non-blank, non-comment code lines."
    if not node.body: return None
    start, end = node.body[0].lineno, getattr(node.body[-1], "end_lineno", node.body[-1].lineno)
    n = sum(1 for l in ctx.lines[start - 1:end] if l.strip() and not l.lstrip().startswith("#"))
    if n <= MAX_LOOP_LINES: return None
    kind = "while" if isinstance(node, ast.While) else "for"
    msg = _with_hint(f"{kind} loop body has {n} lines (limit {MAX_LOOP_LINES})", "factor per-item logic into a helper function")
    return _new_issue(ctx, "long-loop", node.lineno, msg, [ctx.lines[node.lineno - 1]])

def _dict_issue(ctx: _SourceCtx, node) -> Issue | None:
    "Issue for dict literal that can be written as dict kwargs."
    if len(node.keys) < 3 or not _dict_keyword_keys(node): return None
    edit = None
    seg_lines = _segment_lines(ctx.source, node)
    if not _node_has_comment(ctx, node):
        repl = _dict_fix_src(node, ctx.source, _first_line_indent(ctx.lines, node.lineno))
        if repl: edit = _node_edit(ctx, node, repl)
    msg = _with_hint("dict literal with 3+ identifier keys", "prefer dict(a=a, b=b, c=c) when keys are identifiers")
    return _new_issue(ctx, "dict-literal", node.lineno, msg, _node_lines(ctx.source, ctx.lines, node), edit)

def _lhs_issue(ctx: _SourceCtx, node) -> Issue | None:
    "Issue for lhs assignment annotation."
    if node in ctx.class_fields: return None
    edit = None
    if node.value is not None and not _node_has_comment(ctx, node):
        target, value = _get_source_segment(ctx.source, node.target), _get_source_segment(ctx.source, node.value)
        if target and value: edit = _node_edit(ctx, node, f"{target.strip()} = {value.strip()}")
    msg = _with_hint("lhs assignment annotation", "move the type hint to function signatures; keep plain assignments in normal code")
    return _new_issue(ctx, "lhs-assignment-annotation", node.lineno, msg, _node_lines(ctx.source, ctx.lines, node), edit)

def _from_import_issue(ctx: _SourceCtx, node) -> Issue | None:
    "Issue for multi-line from import."
    seg = _get_source_segment(ctx.source, node) or ""
    if "\n" not in seg: return None
    import_lines = _node_lines(ctx.source, ctx.lines, node)
    total_len = sum(len(line.strip()) for line in import_lines)
    edit = None
    if total_len <= COMBINE_WIDTH:
        repl = _from_import_src(node)
        if not _node_has_comment(ctx, node) and _first_line_indent(ctx.lines, node.lineno) + len(repl) <= COMBINE_WIDTH: edit = _node_edit(ctx, node, repl)
        msg = _with_hint("multi-line from-import", "use a single-line import when it fits")
        return _new_issue(ctx, "multi-line-from-import", node.lineno, msg, import_lines, edit)
    if not _is_inefficient_multiline(import_lines, _first_line_indent(ctx.lines, node.lineno), _node_has_comment(ctx, node)): return None
    msg = _with_hint("inefficient multi-line from-import", "condense to fewer lines")
    return _new_issue(ctx, "inefficient-multiline-from-import", node.lineno, msg, import_lines)

def _multiline_sig_issue(ctx: _SourceCtx, node) -> Issue | None:
    "Issue for inefficient multiline signature/header."
    if not node.body: return None
    start, body_start = node.lineno, node.body[0].lineno
    if not start or not body_start or body_start <= start: return None
    seg_lines = [ctx.lines[i - 1].rstrip("\n") for i in range(start, body_start)]
    if any(line.lstrip().startswith("@") for line in seg_lines[1:]): return None
    if not _is_inefficient_multiline(seg_lines, _first_line_indent(ctx.lines, start), _span_has_comment(ctx, start, body_start - 1)): return None
    msg = _with_hint("inefficient multiline signature/header", "condense to fewer lines; avoid leaving `(`, `dict(`, or `{` on their own line")
    return _new_issue(ctx, "inefficient-multiline-signature", start, msg, seg_lines)

def _same_expr(cand: str, orig_dump: str) -> bool:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        try: return ast.dump(ast.parse(cand, mode="eval").body) == orig_dump
        except SyntaxError: return False

def _join_expr_lines(seg_lines: list[str], node) -> str | None:
    "Join multiline expression lines at line breaks, preserving raw strings and quotes."
    orig_dump, parts = ast.dump(node), [l.strip() for l in seg_lines]
    for drop_comma in (True, False):
        out = parts[0]
        for p in parts[1:]:
            if out.endswith("\\"): out = out[:-1].rstrip() + " " + p
            elif drop_comma and out.endswith(",") and p.startswith((")", "]", "}")): out = out[:-1] + p
            elif out.endswith(("(", "[", "{", ".")) or p.startswith((")", "]", "}", ",", ".")): out += p
            else: out += " " + p
        if _same_expr(out, orig_dump): return out
    return None

def _multiline_expr_issue(ctx: _SourceCtx, node, split_ranges=()) -> Issue | None:
    "Issue for inefficient multiline expression."
    if not node or getattr(node, "end_lineno", node.lineno) <= node.lineno: return None
    if _contains_multiline_str(node) or _has_multiline_builder(ctx, node): return None
    if any(s <= node.lineno and node.end_lineno <= e for s, e in split_ranges): return None
    seg_lines = _segment_lines(ctx.source, node)
    if not seg_lines or len(seg_lines) <= 1: return None
    has_comment = _node_has_comment(ctx, node)
    if not _is_inefficient_multiline(seg_lines, _first_line_indent(ctx.lines, node.lineno), has_comment): return None
    edit = None
    if not has_comment:
        indent = _first_line_indent(ctx.lines, node.lineno)
        repl = _join_expr_lines(seg_lines, node)
        if repl is None and not re.search(r'(?:^|[^\w])[bBuUfF]*[rR][bBuUfF]*["\']', "\n".join(seg_lines)): repl = ast.unparse(node)
        if repl and indent + len(repl) > COMBINE_WIDTH: repl = _resplit(repl, node.col_offset, indent)
        if repl: edit = _node_edit(ctx, node, repl)
    msg = _with_hint("inefficient multiline expression", "condense to fewer lines; avoid leaving `(`, `dict(`, or `{` on their own line")
    return _new_issue(ctx, "inefficient-multiline-expression", node.lineno, msg, seg_lines, edit)

def _is_pascal_call(node) -> bool:
    if not isinstance(node, ast.Call): return False
    fn = node.func
    while isinstance(fn, ast.Call): fn = fn.func
    nm = fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else ""
    return bool(nm) and nm[0].isupper() and "_" not in nm

def _is_builder_call(node) -> bool:
    return _is_pascal_call(node) and any(_is_pascal_call(a) for a in node.args)

def _trailing_closers(line: str, col: int) -> int:
    n = 0
    while col + n < len(line) and line[col + n] in ")]},": n += 1
    return n

def _pack_kw_lines(kws: list[str], indent: int, trail: int) -> list[str]:
    lines, cur = [], ""
    for i, kw in enumerate(kws):
        extra = trail + 1 if i == len(kws) - 1 else 1
        cand = f"{cur}, {kw}" if cur else kw
        if cur and indent + len(cand) + extra > BUILDER_WIDTH:
            lines.append(cur)
            cur = kw
        else: cur = cand
    if cur: lines.append(cur)
    return lines

def _format_builder_call(ctx: _SourceCtx, node, line_indent: int, col: int, trail: int) -> str | None:
    "Format a nested PascalCase builder call across lines with Lisp-style closing parens."
    seg = _get_source_segment(ctx.source, node)
    if not seg: return None
    if not _is_builder_call(node): return seg
    if "\n" not in seg and col + len(seg) + trail <= BUILDER_WIDTH: return seg
    if node.args and node.keywords and max((a.lineno, a.col_offset) for a in node.args) > min((k.lineno, k.col_offset) for k in node.keywords):
        return None
    func_src = _get_source_segment(ctx.source, node.func)
    if not func_src: return None
    child_indent = line_indent + 4
    pad = " " * child_indent
    if len(node.args) == 1 and not node.keywords:
        inner = _format_builder_call(ctx, node.args[0], child_indent, child_indent, trail + 1)
        if not inner or "\n" not in inner: return seg
        return f"{func_src}(\n{pad}{inner})"
    pos = []
    for i, arg in enumerate(node.args):
        arg_trail = trail + 1 if i == len(node.args) - 1 and not node.keywords else 1
        item = _format_builder_call(ctx, arg, child_indent, child_indent, arg_trail)
        if item is None: return None
        pos.append(item)
    kws = [_get_source_segment(ctx.source, kw) for kw in node.keywords]
    if any(not s for s in kws): return None
    kw_lines = _pack_kw_lines(kws, child_indent, trail) if kws else []
    out = [f"{func_src}("]
    for i, item in enumerate(pos): out.append(f"{pad}{item}{',' if i < len(pos) - 1 or kw_lines else ')'}")
    for i, kl in enumerate(kw_lines): out.append(f"{pad}{kl}{',' if i < len(kw_lines) - 1 else ')'}")
    return "\n".join(out)

def _is_needed_multiline_builder(ctx: _SourceCtx, node) -> bool:
    if not _is_builder_call(node) or getattr(node, "end_lineno", node.lineno) <= node.lineno: return False
    if _contains_multiline_str(node): return True
    if len(node.args) == 1 and not node.keywords: return _is_needed_multiline_builder(ctx, node.args[0])
    seg_lines = _segment_lines(ctx.source, node)
    if len(seg_lines) <= 1: return False
    joined = _join_expr_lines(seg_lines, node)
    col = _col_chars(ctx.lines[node.lineno - 1], node.col_offset)
    end_line = ctx.lines[node.end_lineno - 1]
    trail = _trailing_closers(end_line, _col_chars(end_line, node.end_col_offset))
    single_len = len(joined) if joined is not None else _combined_len(seg_lines, 0)
    return col + single_len + trail > BUILDER_WIDTH

def _has_multiline_builder(ctx: _SourceCtx, node) -> bool:
    return any(_is_needed_multiline_builder(ctx, n) for n in ast.walk(node))

def _builder_call_issues(ctx: _SourceCtx) -> list[Issue]:
    "Issues (with safe edits) for long single-line nested PascalCase builder calls."
    issues = []
    hint = "break nested PascalCase builders across lines with one positional child per line and combined closing `)`"
    def walk(node):
        if isinstance(node, ast.Call) and _is_builder_call(node):
            open_ln, end_ln = getattr(node.func, "end_lineno", node.lineno), getattr(node, "end_lineno", node.lineno)
            if open_ln == end_ln:
                line = ctx.lines[open_ln - 1]
                ind, end_col = _line_indent(line), _col_chars(line, node.end_col_offset)
                trail = _trailing_closers(line, end_col)
                seg = _get_source_segment(ctx.source, node) or ""
                col = _col_chars(line, node.col_offset) if open_ln == node.lineno else ind
                ok_prefix = open_ln > node.lineno or ind + len(seg) + trail > BUILDER_WIDTH or not any(c in line[ind:col] for c in ",:")
                if end_col + trail > BUILDER_WIDTH and ok_prefix:
                    repl = _format_builder_call(ctx, node, ind, col, trail)
                    if repl and repl != seg:
                        edit = None if _node_has_comment(ctx, node) or not _same_expr(repl, ast.dump(node)) else _node_edit(ctx, node, repl)
                        _append_issue(issues, _new_issue(ctx, "nested-builder-call", open_ln,
                            _with_hint(f"nested builder call >{BUILDER_WIDTH} chars on one line", hint), [line], edit))
                        return
        for child in ast.iter_child_nodes(node): walk(child)
    walk(ctx.tree)
    return issues

def _annotation_issues(ctx: _SourceCtx, node, check_nested: bool=False) -> list[Issue]:
    "Issues for an annotation node."
    issues = []
    if node is None: return issues
    if getattr(node, "end_lineno", node.lineno) > node.lineno:
        seg_lines = _segment_lines(ctx.source, node)
        if _is_inefficient_multiline(seg_lines, _first_line_indent(ctx.lines, node.lineno), _node_has_comment(ctx, node)):
            msg = _with_hint("inefficient multiline annotation", "condense to fewer lines or extract part of the type into a named alias")
            _append_issue(issues, _new_issue(ctx, "inefficient-multiline-annotation", node.lineno, msg, seg_lines))
    if not check_nested: return issues
    depth = _max_subscript_depth(node)
    if depth >= 2:
        msg = _with_hint(f"nested generics depth {depth}", "simplify or alias nested parts; less precise is fine if still correct")
        simp = _simplify_annotation(node)
        edit = None if simp is None or _max_subscript_depth(simp) >= 2 else _node_edit(ctx, node, ast.unparse(simp))
        _append_issue(issues, _new_issue(ctx, "nested-generics", getattr(node, "lineno", 1), msg, _node_lines(ctx.source, ctx.lines, node), edit))
    return issues

def _unused_import_issues(ctx: _SourceCtx) -> list[Issue]:
    "Issues for unused imports."
    issues = []
    for node,unused,_kind in _unused_import_items(ctx.tree, ctx.path):
        edit = None
        if getattr(node, "end_lineno", node.lineno) == node.lineno and not _span_has_comment(ctx, node.lineno):
            aliases = [alias for alias in node.names if _import_name(alias, isinstance(node, ast.ImportFrom)) not in unused]
            start,end = _line_span(ctx.source_lines, ctx.offsets, node.lineno)
            if aliases:
                repl = ("import " + ", ".join(_alias_src(alias) for alias in aliases)) if isinstance(node, ast.Import) else _from_import_src(node, aliases)
                repl = " " * _first_line_indent(ctx.lines, node.lineno) + repl + _line_ending(ctx.source_lines[node.lineno - 1])
            else: repl = ""
            edit = start, end, repl
        msg = _with_hint(f"unused import: {', '.join(unused)}", UNUSED_IMPORT_HINT)
        _append_issue(issues, _new_issue(ctx, "unused-import", node.lineno, msg, _node_lines(ctx.source, ctx.lines, node), edit))
    return issues

def _short_import_issues(ctx: _SourceCtx) -> list[Issue]:
    "Issues for consecutive short imports."
    issues = []
    imports = sorted((node for node in ast.walk(ctx.tree) if isinstance(node, ast.Import)),
        key=lambda node: (node.lineno, getattr(node, "end_lineno", node.lineno)))
    run = []
    def flush():
        if len(run) < 2: return
        import_lines = [ctx.lines[node.lineno - 1].rstrip("\n") for node in run]
        start,end = _line_span(ctx.source_lines, ctx.offsets, run[0].lineno, run[-1].lineno)
        indent = " " * _first_line_indent(ctx.lines, run[0].lineno)
        repl = f"{indent}import {_import_names_src(run, ctx.lines)}{_line_ending(ctx.source_lines[run[-1].lineno - 1])}"
        msg = _with_hint("consecutive short imports", "combine consecutive short imports onto one line: `import a, b`")
        _append_issue(issues, _new_issue(ctx, "consecutive-short-imports", run[0].lineno, msg, import_lines, (start, end, repl)))
    for node in imports:
        if not _is_short_single_import(node, ctx.lines, ctx.comments) or node.lineno in ctx.suppressed:
            flush()
            run = []
            continue
        if not run:
            run = [node]
            continue
        prev = run[-1]
        same_indent = _first_line_indent(ctx.lines, node.lineno) == _first_line_indent(ctx.lines, prev.lineno)
        if node.lineno != getattr(prev, "end_lineno", prev.lineno) + 1 or not same_indent:
            flush()
            run = [node]
            continue
        cand = run + [node]
        if _combined_import_len(cand, ctx.lines) > COMBINE_WIDTH:
            flush()
            run = [node]
            continue
        run = cand
    flush()
    return issues

def _closer_drops_comma(ctx: _SourceCtx, opener_row: int, closer: str) -> bool:
    "True when the trailing comma before `closer` is redundant. It always is before `]` or `}`. Before `)` it is only when the opener follows a name or a closing bracket, which excludes `(x,)` tuples."
    if closer != ")": return True
    toks = ctx.line_infos[opener_row]["tokens"]
    idxs = [i for i, t in enumerate(toks) if t.type == tokenize.OP and t.string == "("]
    if not idxs or not idxs[-1]: return False
    prev = toks[idxs[-1] - 1]
    return prev.string in ")]" or (prev.type == tokenize.NAME and not keyword.iskeyword(prev.string))

def _group_str_items(tokens: list) -> list:
    "Collapse f/t-string spans into `('str', start_tok, end_tok)` items."
    items, i, n = [], 0, len(tokens)
    while i < n:
        tok = tokens[i]
        if (_FSTART and tok.type == _FSTART) or (_TSTART and tok.type == _TSTART):
            start_t, end_t = (_FSTART, _FEND) if tok.type == _FSTART else (_TSTART, _TEND)
            end_tok, depth, i = tok, 1, i + 1
            while i < n and depth:
                if tokens[i].type == start_t: depth += 1
                elif tokens[i].type == end_t: depth -= 1
                end_tok, i = tokens[i], i + 1
            items.append(("str", tok, end_tok))
        else:
            items.append(("str" if tok.type == tokenize.STRING else tok.type, tok, tok))
            i += 1
    return items

def _split_string_issues(ctx: _SourceCtx) -> tuple[list[Issue], list[tuple[int, int]]]:
    "Issues for multiline implicitly concatenated string literals (check-only), plus string line ranges."
    issues, ranges = [], []
    if not ctx.tokens: return issues, ranges
    items = _group_str_items(ctx.tokens)
    i, n = 0, len(items)
    while i < n:
        if items[i][0] != "str":
            i += 1
            continue
        run_start, units, has_comment, last_str, j = i, [items[i]], False, i, i + 1
        while j < n:
            kind = items[j][0]
            if kind == "str":
                units.append(items[j])
                last_str = j
            elif kind == tokenize.COMMENT: has_comment = True
            elif kind != tokenize.NL: break
            j += 1
        i = last_str + 1
        if len(units) < 2: continue
        first_tok, last_tok = units[0][1], units[-1][2]
        lineno, end_line = first_tok.start[0], last_tok.end[0]
        if lineno >= end_line: continue
        if last_str + 1 < n and items[last_str + 1][0] == tokenize.COMMENT: has_comment = True
        ranges.append((lineno, end_line))
        if has_comment: continue
        l = run_start - 1
        while l >= 0 and items[l][0] == tokenize.NL: l -= 1
        prev_ln = items[l][1].start[0] if l >= 0 and (items[l][0] == tokenize.COMMENT or (items[l][0] == tokenize.OP and items[l][1].string == "(")) else None
        if lineno in ctx.suppressed or prev_ln in ctx.suppressed: continue
        msg = _with_hint("split string literal", "join into one string literal, or use a triple-quoted string if multiline")
        _append_issue(issues, _new_issue(ctx, "split-string-literal", lineno, msg, ctx.lines[lineno - 1:end_line]))
    return issues, ranges

def _is_standalone_closer(ctx: _SourceCtx, lineno: int, info: dict) -> bool:
    toks = info["tokens"]
    if not toks or not info["stack"] or _span_has_comment(ctx, lineno): return False
    return all(t.type == tokenize.OP and t.string in ")]}" for t in toks) and ctx.lines[lineno - 1].strip() == "".join(t.string for t in toks)

def _standalone_closer_issues(ctx: _SourceCtx) -> list[Issue]:
    "Issues for closing brackets on their own line."
    issues = []
    for lineno, info in sorted(ctx.line_infos.items()):
        if not _is_standalone_closer(ctx, lineno, info): continue
        closers = "".join(t.string for t in info["tokens"])
        start,end = _line_span(ctx.source_lines, ctx.offsets, lineno - 1, lineno)
        prev = _line_body(ctx.source_lines[lineno - 2]).rstrip()
        if prev.endswith(",") and _closer_drops_comma(ctx, info["stack"][-1], closers[0]): prev = prev[:-1]
        joined = f"{prev}{closers}{_line_ending(ctx.source_lines[lineno - 1])}"
        edit = None if _span_has_comment(ctx, lineno - 1) else (start, end, joined)
        msg = _with_hint("closing bracket on its own line", "move `)`, `]`, or `}` to the end of the previous content line")
        _append_issue(issues, _new_issue(ctx, "closing-bracket", lineno, msg, [ctx.lines[lineno - 1]], edit))
    return issues

def _continuation_indent_issues(ctx: _SourceCtx) -> list[Issue]:
    "Issues for continuation indentation."
    issues = []
    for lineno, info in sorted(ctx.line_infos.items()):
        if not info["stack"] or not info["tokens"] or _is_standalone_closer(ctx, lineno, info): continue
        toks = info["tokens"]
        first = toks[0]
        if first.type in STRING_PART_TYPES or first.start[1] != _line_indent(ctx.lines[lineno - 1]): continue
        if first.type == tokenize.OP and first.string in ")]}":
            k = next((i for i, t in enumerate(toks) if not (t.type == tokenize.OP and t.string in ")]}")), len(toks))
            expected = _first_line_indent(ctx.lines, info["stack"][max(0, len(info["stack"]) - k)])
            hint = "align closing bracket line with the line that opened the block"
        else:
            expected = _first_line_indent(ctx.lines, info["stack"][-1]) + 4
            hint = "indent continuation lines exactly 4 spaces beyond the line that opened the block"
        if _line_indent(ctx.lines[lineno - 1]) == expected: continue
        start,end = _line_span(ctx.source_lines, ctx.offsets, lineno)
        edit = start, end, " " * expected + ctx.lines[lineno - 1].lstrip() + _line_ending(ctx.source_lines[lineno - 1])
        _append_issue(issues, _new_issue(ctx, "continuation-indent", lineno, _with_hint("continuation line indent", hint), [ctx.lines[lineno - 1]], edit))
    return issues

def _line_length_issues(ctx: _SourceCtx) -> list[Issue]:
    issues = []
    hint = "wrap at a natural boundary (args/operators); if reformatted literals got taller, avoid lonely `dict(`/`{` lines"
    for lineno, line in enumerate(ctx.lines, start=1):
        if len(line) <= MAX_LINE_LEN: continue
        if _line_len_without_spans(line, ctx.str_spans.get(lineno, [])) <= MAX_LINE_LEN: continue
        _append_issue(issues, _new_issue(ctx, "line-too-long", lineno, _with_hint(f"line >{MAX_LINE_LEN} chars", hint), [line]))
    return issues

def _class_field_semicolon_line(ctx: _SourceCtx, lineno: int) -> bool:
    "Check if a semicolon line only contains class field annotations."
    stmts = [node for node in ast.walk(ctx.tree) if isinstance(node, ast.stmt) and getattr(node, "lineno", None) == lineno]
    stmts = [node for node in stmts if not isinstance(node, ast.ClassDef)]
    return bool(stmts) and all(isinstance(node, ast.AnnAssign) and node in ctx.class_fields for node in stmts)

def _nb_display_semicolon_line(ctx: _SourceCtx, lineno: int) -> bool:
    "Check if a notebook line has 2 top-level statements ending in a non-call expression."
    stmts = [n for n in ctx.tree.body if n.lineno <= lineno <= getattr(n, "end_lineno", n.lineno)]
    return len(stmts) == 2 and isinstance(stmts[1], ast.Expr) and not any(isinstance(n, ast.Call) for n in ast.walk(stmts[1].value))

def _semicolon_issues(ctx: _SourceCtx, notebook: bool = False) -> list[Issue]:
    "Issues for semicolon statement separators."
    issues = []
    tokens = ctx.tokens
    if not tokens: return issues
    semis = {}
    for tok in tokens:
        if tok.type == tokenize.OP and tok.string == ";": semis.setdefault(tok.start[0], []).append(tok.start[1])
    for lineno, cols in semis.items():
        line = ctx.lines[lineno - 1]
        # A trailing `;` separates nothing (in notebook cells it's the output-suppression idiom) - only count separators with a statement after them
        cols = [c for c in cols if line[c + 1:].strip() and not line[c + 1:].lstrip().startswith("#")]
        if not cols: continue
        if _class_field_semicolon_line(ctx, lineno): continue
        if notebook and _nb_display_semicolon_line(ctx, lineno): continue
        if line.lstrip().startswith("class "): continue
        edit = None
        if not _span_has_comment(ctx, lineno) and ":" not in line[:min(cols)]:
            parts = [part.strip() for part in line.split(";")]
            if all(parts):
                start,end = _line_span(ctx.source_lines, ctx.offsets, lineno)
                indent, newline = " " * _first_line_indent(ctx.lines, lineno), _line_ending(ctx.source_lines[lineno - 1])
                # `newline` is empty on a cell's final line - the separator between parts must still be a real newline
                sep = newline or "\n"
                edit = start, end, sep.join(indent + part for part in parts) + newline
        msg = _with_hint("semicolon statement separator", "split into separate statements on separate lines")
        _append_issue(issues, _new_issue(ctx, "semicolon", lineno, msg, [line], edit))
    return issues

def _suite_issue(ctx: _SourceCtx, parent_kind: str, node, suite, skip_lines=()) -> Issue | None:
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
        start,end = _line_span(ctx.source_lines, ctx.offsets, header_lineno, stmt.lineno)
        edit = start, end, f"{header_line.rstrip()} {body_line.strip()}{_line_ending(ctx.source_lines[stmt.lineno - 1])}"
    msg = _with_hint(f"{parent_kind} single-statement body not one-liner", "put the simple body statement on the header line if it still reads clearly")
    return _new_issue(ctx, "single-statement-body", header_lineno, msg, [header_line, body_line], edit)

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

"""## Checking and fixing

Check or auto-fix Python source strings, `.py` files, and Jupyter notebooks.
"""


def source_issues(
    source: str,                # Python source string
    path: str,                  # Filename label used in diagnostics
    check_unused: bool = True,  # Check for unused imports via pyflakes?
    skip_generated: bool = True,# Return `[]` for `# AUTOGENERATED!` fastship modules?
    notebook: bool = False,     # Apply notebook-cell exemptions (e.g. 2-statement display semicolons)?
) -> list[Issue]:               # `Issue` objects carrying optional safe edits
    "Collect style `Issue` objects (with optional safe edits) from Python `source`."
    if skip_generated and _is_generated(source): return []
    ctx, issues = _source_ctx(source, path)
    if ctx is None: return issues
    split_issues, split_ranges = _split_string_issues(ctx)
    issues += split_issues
    if check_unused: issues += _unused_import_issues(ctx)
    issues += _short_import_issues(ctx)
    issues += _standalone_closer_issues(ctx)
    issues += _continuation_indent_issues(ctx)
    issues += _line_length_issues(ctx)
    issues += _semicolon_issues(ctx, notebook)
    builder_issues = _builder_call_issues(ctx)
    issues += builder_issues
    builder_lines = {i.lineno for i in builder_issues}
    if ctx.tree.body and _is_docstring_stmt(ctx.tree.body[0]): issues += _docstring_issues(ctx, ctx.tree.body[0])
    for node in ast.walk(ctx.tree):
        if isinstance(node, ast.Dict): _append_issue(issues, _dict_issue(ctx, node))
        if isinstance(node, ast.AnnAssign):
            _append_issue(issues, _lhs_issue(ctx, node))
            _append_issue(issues, _multiline_expr_issue(ctx, node.value, split_ranges))
            issues += _annotation_issues(ctx, node.annotation)
        if isinstance(node, ast.ImportFrom): _append_issue(issues, _from_import_issue(ctx, node))
        has_doc = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body
        if has_doc and _is_docstring_stmt(node.body[0]): issues += _docstring_issues(ctx, node.body[0])
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _append_issue(issues, _multiline_sig_issue(ctx, node))
            if node.returns: issues += _annotation_issues(ctx, node.returns)
            for arg in _all_args(node.args):
                if arg.annotation: issues += _annotation_issues(ctx, arg.annotation, check_nested=True)
        if isinstance(node, ast.ClassDef): _append_issue(issues, _multiline_sig_issue(ctx, node))
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.Return)): _append_issue(issues, _multiline_expr_issue(ctx, node.value, split_ranges))
        if isinstance(node, ast.Expr) and not _is_docstring_stmt(node): _append_issue(issues, _multiline_expr_issue(ctx, node.value, split_ranges))
        for kind,owner,suite in _suite_items(node): _append_issue(issues, _suite_issue(ctx, kind, owner, suite, builder_lines))
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While)): _append_issue(issues, _long_loop_issue(ctx, node))
    return issues

def _fix_source_once(source: str, path: str, selected: set[str], notebook=False) -> str:
    "Apply one conservative fix pass."
    check_unused = _rule_enabled("unused-import", selected)
    issues = _cell_issues(source, path, check_unused) if notebook else source_issues(source, path, check_unused)
    edits = [issue.edit for issue in issues if issue.edit and _rule_enabled(issue.rule, selected)]
    return _apply_edits(source, edits)

def fix_source(
    source: str,         # Python source string
    path: str,           # Filename label used in diagnostics
    selected: set[str],  # Rule IDs to fix (or `{"all"}`)
    notebook: bool = False, # Mask IPython cell magics before parsing?
) -> tuple[str, int]:    # `(fixed_source, pass_count)`
    "Iteratively apply safe fixes for `selected` rules up to 8 passes, returning the updated source and pass count."
    changes = 0
    for _i in range(8):
        fixed = _fix_source_once(source, path, selected, notebook)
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

def _is_generated(source: str) -> bool:
    "fastship writes this header into every exported module, after the module docstring when there is one. The notebook is the source to check."
    return any(line.startswith("# AUTOGENERATED! DO NOT EDIT!") for line in source.splitlines())

def check_file(
    path: str, # Path to a `.py` file
) -> Issues:   # `Issues` collection of `Issue` objects
    "Check a Python file for style violations, skipping `# AUTOGENERATED!` fastship modules."
    return check_source(Path(path).read_text(encoding="utf-8"), path)

def fix_file(
    path: str,          # Path to a `.py` file
    selected: set[str], # Rule IDs to fix (or `{"all"}`)
) -> bool:              # `True` when the file was modified on disk
    "Fix a Python file in place, skipping `# AUTOGENERATED!` fastship modules."
    p = Path(path)
    fixed, changes = fix_source(p.read_text(encoding="utf-8"), path, selected)
    if not changes: return False
    p.write_text(fixed, encoding="utf-8")
    return True


def _neutralize_ipython(lines: list[str]) -> list[str]:
    "Mask IPython syntax with equal-length Python placeholders, retaining source positions."
    from execnb.minipy.inputtransformer2 import TransformerManager, TokenTransformBase, make_tokens_by_line
    lines = [line + "\n" for line in lines]
    manager = TransformerManager()
    while True:
        tokens = make_tokens_by_line(lines)
        candidates = [t for cls in manager.token_transformers if (t := cls.find(tokens))]
        for t in sorted(candidates, key=TokenTransformBase.sortby):
            try: transformed = t.transform(lines)
            except SyntaxError: continue
            # Token transforms replace a command (including continuations) with one Python line.
            end = t.start_line + len(lines) - len(transformed) + 1
            for i in range(t.start_line, end):
                col = t.start_col if i == t.start_line else 0
                replacement = "0" if i == t.start_line else ""
                lines[i] = lines[i][:col] + replacement.ljust(len(lines[i]) - col - 1) + "\n"
            break
        else: return [line[:-1] for line in lines]

def _cell_issues(source, path, check_unused=False, masked=None, cell_id=None, nb=None):
    "Check Python around magics; never propose an edit spanning a command."
    if source.lstrip().startswith("%%"): return []
    original = source.splitlines(True)
    if masked is None: masked = _neutralize_ipython(source.splitlines())
    offsets = _line_offsets(source)
    protected = {i for i, (a, b) in enumerate(zip(original, masked)) if a.rstrip("\r\n") != b}
    parsed = "".join(b + a[len(a.rstrip("\r\n")):] for a, b in zip(original, masked))
    issues = source_issues(parsed, path, check_unused, skip_generated=False, notebook=True)
    def touches_command(issue):
        for i in protected:
            if issue.lineno - 1 <= i < issue.lineno - 1 + max(1, len(issue.lines)): return True
            if issue.edit and issue.edit[0] < offsets[i] + len(original[i]) and issue.edit[1] > offsets[i]: return True
        return False
    res = [issue for issue in issues if not touches_command(issue)]
    for issue in res: issue.cell_id, issue._nb, issue._source = cell_id, nb, source
    return res

def _notebook_cells(nb, path: str) -> tuple[list[dict], list[dict], bool]:
    "Single-pass notebook cell metadata for style, import, and narrative checks."
    code_cells, narr_cells, has_exp = [], [], False
    for cell in nb.cells:
        source, typ = cell.source, cell.cell_type
        if typ == "markdown":
            if not source.strip(): continue
            d, orig_lines = cell.directives, source.splitlines()
            narr_cells.append(dict(typ="md", id=cell.get("id", "unknown"), path=path, source=source, orig_lines=orig_lines,
                comments={}, export=bool(NB_EXPORT_KEYS & d.keys()), hide="hide" in d, skip=_should_skip_file(orig_lines)))
            continue
        if typ != "code": continue
        d = cell.directives
        has_exp = has_exp or "default_exp" in d
        if not source.strip(): continue
        orig_lines = source.splitlines()
        n_raw = sum(1 for l in orig_lines if l.strip() and not l.lstrip().startswith("#|"))
        cell_id = cell.get("id", "unknown")
        is_magic = source.lstrip().startswith("%%")
        lines = orig_lines if is_magic else _neutralize_ipython(orig_lines)
        neut = "\n".join(lines)
        tree, tokens = None, []
        if not is_magic:
            try: tree = ast.parse(neut, filename=f"{path}:cell[{cell_id}]")
            except SyntaxError: pass
            tokens = _tokenize(neut)
        n = sum(1 for t in tokens if t.type == tokenize.NEWLINE) if tree else n_raw
        entry = dict(typ="code", id=cell_id, path=path, source=neut, lines=lines, original=source, orig_lines=orig_lines,
            tree=tree, tokens=tokens, comments=_line_comments(tokens), n=n, export=bool(NB_EXPORT_KEYS & d.keys()),
            exportd="exportd" in d, exports="exports" in d, hide="hide" in d, skip=_skip_cell(neut, orig_lines),
            mix_exempt=bool(NB_MIX_EXEMPT_KEYS & d.keys()) or d.get("eval", "").lower() == "false")
        if not is_magic: code_cells.append(entry)
        if n_raw: narr_cells.append(entry)
    return code_cells, narr_cells, has_exp

def _combine_notebook_cells(cells: list[dict]) -> tuple[str, dict]:
    "Combine notebook cell sources and map line numbers back to cells."
    combined, line_map = [], {}
    for i, cell in enumerate(cells):
        for lineno, line in enumerate(cell["lines"], start=1):
            line_map[len(combined) + 1] = (cell, lineno)
            combined.append(line)
        if i != len(cells) - 1: combined.append("")
    return "\n".join(combined), line_map

def _notebook_node_location(node, line_map: dict) -> tuple[dict, int, list]:
    "Map a combined-source node back to its notebook cell."
    cell, lineno = line_map[node.lineno]
    end = lineno + getattr(node, "end_lineno", node.lineno) - node.lineno
    return cell, lineno, cell["lines"][lineno - 1:end]

def _first_non_export_import_cell_id(cells: list[dict]) -> str | None:
    "First non-exported cell with top-level import/from statements."
    for cell in cells:
        if cell["tree"] and any(isinstance(node, (ast.Import, ast.ImportFrom)) for node in cell["tree"].body): return cell["id"]
    return None

def _check_notebook_unused_imports(cells: list[dict], path: str, nb, issues: list[Issue]):
    "Check unused imports across exported notebook cells; a skipped cell still counts as a user of imports but gets no issues of its own."
    export_cells = [cell for cell in cells if cell["export"]]
    if not export_cells: return
    export_source, line_map = _combine_notebook_cells(export_cells)
    export_lines = export_source.splitlines()
    try: export_tree = ast.parse(export_source, filename=path)
    except SyntaxError: return
    suppressed = _suppressed_lines(export_lines) | {n for n,(cell,_) in line_map.items() if cell["skip"]}
    non_export_cells = [cell for cell in cells if not cell["export"]]
    used_in_all = set()
    target_cell_id = _first_non_export_import_cell_id(non_export_cells)
    if non_export_cells:
        non_export_source, _ = _combine_notebook_cells(non_export_cells)
        try: all_tree = ast.parse(f"{export_source}\n{non_export_source}", filename=path)
        except SyntaxError: all_tree = None
        if all_tree is not None:
            used_in_all = {(v.source.lineno, v.name) for s in Checker(all_tree, filename=path).deadScopes
                if isinstance(s, ModuleScope) for v in s.values() if isinstance(v, Importation) and v.used}
    move_hint = "move imports used only in non-exported cells into a non-exported imports cell"
    if target_cell_id: move_hint = f"move imports used only in non-exported cells to cell {target_cell_id}"
    for node,unused,kind in _unused_import_items(export_tree, path, _all_exports(export_tree)):
        if node.lineno in suppressed: continue
        cell, lineno, node_src = _notebook_node_location(node, line_map)
        moved = [name for name in unused if kind == "module" and (node.lineno, name) in used_in_all]
        dead = [name for name in unused if name not in moved]
        if moved:
            msg = _with_hint(f"exported-cell import only used in non-exported cells: {', '.join(moved)}", move_hint)
            issues.append(Issue("exported-import-nonexport", cell["path"], lineno, msg, node_src, cell_id=cell["id"], _nb=nb))
        if dead:
            msg = _with_hint(f"unused import: {', '.join(dead)}", UNUSED_IMPORT_HINT)
            issues.append(Issue("unused-import", cell["path"], lineno, msg, node_src, cell_id=cell["id"], _nb=nb))

def _check_notebook_mixed_imports(cells: list[dict], nb, issues: list[Issue]):
    "Flag non-exported cells mixing top-level imports with other code (fastship's mixed imports+computations warning)."
    for cell in cells:
        if cell["skip"] or cell["mix_exempt"] or not cell["tree"]: continue
        body = cell["tree"].body
        imports = [node for node in body if isinstance(node, (ast.Import, ast.ImportFrom))]
        if not imports or len(imports) == len(body): continue
        lineno = imports[0].lineno
        if lineno in _suppressed_lines(cell["lines"], cell["comments"] or None): continue
        msg = _with_hint("cell mixes imports and other code", "put imports in their own cell")
        issues.append(Issue("mixed-imports", cell["path"], lineno, msg, [cell["lines"][lineno - 1]], cell_id=cell["id"], _nb=nb))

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

def _first_code_lineno(cell: dict) -> int:
    "1-based first non-blank, non-comment code line of a cell."
    return next((i for i, l in enumerate(cell["orig_lines"], 1) if l.strip() and not l.lstrip().startswith("#")), 1)

def _narr_issue(cell: dict, lineno: int, rule: str, msg: str, hint: str, issues: list[Issue], nb, context_ids: tuple[str, ...] = ()):
    if lineno in _suppressed_lines(cell["orig_lines"], cell["comments"] or None): return
    issues.append(Issue(rule, cell["path"], lineno, _with_hint(msg, hint), [cell["orig_lines"][lineno - 1]],
        cell_id=cell["id"], context_ids=context_ids, _nb=nb))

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

def _md_blocks_nb(src: str) -> list: return [b for b in md_blocks(src) if b.kind != "blank"]

def _dangling_colon_reason(cells: list[dict], idx: int) -> str | None:
    "Why a trailing-colon markdown cell has no visible example following it, or None if valid."
    c, nxt = cells[idx], cells[idx + 1] if idx + 1 < len(cells) else None
    if c["export"]:
        for n in cells[idx + 1:]:
            if n["typ"] == "md" and n["export"]: break
            if n["typ"] == "code" and n["exportd"]: return None
    if nxt is None: return "end of notebook"
    if nxt["hide"]: return "a hidden cell"
    if nxt["typ"] == "md":
        if nbs := _md_blocks_nb(nxt["source"]):
            b0, f0 = nbs[0], nbs[0].lines[0].lstrip()
            if b0.kind == "fence" or f0.startswith("![") or (b0.kind == "block" and not f0.startswith("#")): return None
        return "a markdown cell"
    if nxt["exportd"] or nxt["exports"] or not nxt["export"]: return None
    prev = cells[idx - 1] if idx > 0 else None
    prev_hd = prev and prev["typ"] == "md" and (pbs := _md_blocks_nb(prev["source"])) and all(l.lstrip().startswith("#") for b in pbs for l in b.lines)
    if c["source"].lstrip().startswith("#") or prev_hd: return None
    return "an exported cell"

def _check_dangling_colons(cells: list[dict], nb, issues: list[Issue]):
    "Flag visible markdown ending in `:` without a following visible example or matching `#| exportd`."
    for idx, c in enumerate(cells):
        if c["typ"] != "md" or c["hide"] or c["skip"] or re.search(r"<!--[^>]*chkstyle:\s*(?:skip|ignore)", c["source"]): continue
        bs = _md_blocks_nb(c["source"])
        if not bs or bs[-1].kind == "fence": continue
        line = bs[-1].lines[-1].rstrip()
        if not line.endswith(":") or line.endswith("::") or line.lstrip().startswith("#"): continue
        if not (reason := _dangling_colon_reason(cells, idx)): continue
        lineno = bs[-1].start + len(bs[-1].lines)
        ctx_ids = (cells[idx + 1]["id"],) if idx + 1 < len(cells) else ()
        msg = _with_hint(f"markdown ending in ':' followed by {reason}", "add a visible example after ':', move function prose after its definition, or end with '.'")
        issues.append(Issue("dangling-colon", c["path"], lineno, msg, [c["orig_lines"][lineno - 1]], cell_id=c["id"], context_ids=ctx_ids, _nb=nb))

def _check_notebook_narrative(cells: list[dict], has_exp: bool, path: str, nb, issues: list[Issue]):
    "Narrative rules for fastship docs notebooks: keep cells small and interleave markdown prose with the code."
    if not (os.path.basename(path) == "index.ipynb" or has_exp): return
    _check_dangling_colons(cells, nb, issues)
    cells = [c for c in cells if not (c["skip"] or c["hide"])]
    score = run_defs = ex_run = 0
    ex_ids, run_cells, markdown = [], [], False
    def flush_run():
        nonlocal score, run_defs, run_cells
        if score > MAX_IMPLEMENTATION_SCORE:
            first, last = run_cells[0], run_cells[-1]
            multi = len(run_cells) > 1
            span = f" across {len(run_cells)} exported cells" if multi else ""
            d_str = f", {run_defs} def{'s' if run_defs != 1 else ''}" if run_defs else ""
            ids = f"{first['id']}..{last['id']}, " if multi else ""
            _narr_issue(first, _first_code_lineno(first), "long-implementation-run",
                f"exported statement score {score}{span}{d_str} ({ids}limit {MAX_IMPLEMENTATION_SCORE})",
                "review the amount of implementation between lessons, not individual cell boundaries",
                issues, nb, tuple(r["id"] for r in run_cells[1:]))
        score, run_defs, run_cells = 0, 0, []
    for c in cells:
        if c["typ"] == "md":
            ex_run, ex_ids, markdown = 0, [], True
            continue
        body = c["tree"].body if c["tree"] else []
        n = _statement_score(c["tree"]) if c["tree"] else c["n"]
        defs = [node for node in body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
        def_score, over = 0, None
        for d in defs:
            def_score += _def_weight(d)
            if over is None and def_score > MAX_CELL_DEFS: over = d
        if over is not None:
            w = f" (weighted {def_score:g})" if def_score != len(defs) else ""
            _narr_issue(c, over.lineno, "too-many-defs",
                f"cell has {len(defs)} top-level definitions{w}", "give each idea its own cell", issues, nb)
        if c["export"]:
            score, ex_run, ex_ids = score + n, 0, []
            if n:
                run_cells.append(c)
                run_defs += len(defs)
                markdown = False
            if c["n"] > MAX_EXPORT_CELL_LINES:
                _narr_issue(c, _first_code_lineno(c), "long-exported-cell", f"exported cell has {c['n']} code lines",
                    "split it, e.g. adding methods with @patch", issues, nb)
        else:
            if n and markdown:
                flush_run()
                markdown = False
            if c["n"] > MAX_EXAMPLE_CELL_LINES:
                _narr_issue(c, _first_code_lineno(c), "long-example-cell", f"example cell has {c['n']} code lines",
                    "split it and show the intermediate results", issues, nb)
            lineno = _cell_comment_lineno(c["tokens"], c["tree"])
            if lineno:
                _narr_issue(c, lineno, "comment-in-example", "comment in example cell",
                    "grow it into a markdown cell, splitting the cell if needed", issues, nb)
            if _is_show_doc_cell(body):
                ex_run, ex_ids = 0, []
                continue
            if c["exportd"] or any(isinstance(node, (ast.Import, ast.ImportFrom)) for node in body): continue
            ex_run += 1
            ex_ids.append(c["id"])
            if ex_run == MAX_EXAMPLE_RUN + 1:
                _narr_issue(c, _first_code_lineno(c), "example-run",
                    f"more than {MAX_EXAMPLE_RUN} example cells in a row", "introduce what the examples show in markdown", issues, nb, tuple(ex_ids[:-1]))
    flush_run()

def check_nb(
    nb,                           # In-memory `fastcore.nbio.Notebook` object
    path: str = "notebook.ipynb", # Label used in diagnostics
) -> Issues:                      # `Issues` collection of `Issue` objects
    "Check an in-memory Jupyter notebook for code style, import, and fastship narrative violations."
    if (nb_lang(nb) or "python").lower() != "python": return Issues()
    cells, narr_cells, has_exp = _notebook_cells(nb, path)
    issues = [issue for cell in cells if not cell["skip"]
        for issue in _cell_issues(cell["original"], path, masked=cell["lines"], cell_id=cell["id"], nb=nb)]
    _check_notebook_unused_imports(cells, path, nb, issues)
    _check_notebook_mixed_imports(cells, nb, issues)
    _check_notebook_narrative(narr_cells, has_exp, path, nb, issues)
    return Issues(issues)

def check_notebook(
    path: str, # Path to a `.ipynb` notebook
) -> Issues:   # `Issues` collection of `Issue` objects
    "Check a Jupyter notebook file for code style, import, and fastship narrative violations."
    return check_nb(read_nb(path), path)

def fix_nb(
    nb,                            # In-memory `fastcore.nbio.Notebook` object
    selected: set[str],            # Rule IDs to fix (or `{"all"}`)
    path: str = "notebook.ipynb",  # Label used in diagnostics
) -> bool:                         # `True` when any cell changed
    "Fix an in-memory Jupyter notebook's code cells in place."
    if (nb_lang(nb) or "python").lower() != "python": return False
    changed = False
    for cell in nb.cells:
        if cell.cell_type != "code" or _skip_cell(cell.source, cell.source.splitlines()): continue
        fixed, changes = fix_source(cell.source, f"{path}:cell[{cell.get('id', 'unknown')}]", selected - {"unused-import"}, notebook=True)
        if not changes: continue
        cell.source, changed = fixed, True
    return changed

def fix_notebook(
    path: str,          # Path to a `.ipynb` notebook
    selected: set[str], # Rule IDs to fix (or `{"all"}`)
) -> bool:              # `True` when any cell changed and the notebook was written
    "Fix Jupyter notebook code cells in place on disk."
    nb = read_nb(path)
    if not fix_nb(nb, selected, path): return False
    write_nb(nb, path)
    return True

def check_path(
    path: str, # Path to a `.py` or `.ipynb` file
) -> Issues:   # `Issues` collection of `Issue` objects
    "Check a single `.py` or `.ipynb` file for style violations."
    return check_notebook(path) if path.endswith(".ipynb") else check_file(path)

def fix_path(
    path: str,          # Path to a `.py` or `.ipynb` file
    selected: set[str], # Rule IDs to fix (or `{"all"}`)
) -> bool:              # `True` when the file was modified on disk
    "Fix a single `.py` or `.ipynb` file in place."
    return fix_notebook(path, selected) if path.endswith(".ipynb") else fix_file(path, selected)

def _cfg_root(root: str) -> str:
    p = find_file_parents("pyproject.toml", root)
    return str(p) if p else (root if os.path.isdir(root) else ".")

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

def _fix_rule_set(enabled: bool, cli_rules, cfg: dict) -> set[str]:
    "Rules selected for fixing."
    if not enabled: return set()
    rules = _rule_set(cli_rules) or _rule_set(cfg.get("fix"))
    if not rules: return SAFE_FIX_RULES
    return SUPPORTED_FIX_RULES if ALL_RULES in rules else rules & SUPPORTED_FIX_RULES

_HELP_EPILOG = r'''config (pyproject.toml):
  [tool.chkstyle] accepts skip_paths, skip-path-re, ignore, fix, and nb-narrative, with the same
  meanings as the flags above. $XDG_CONFIG_HOME/chkstyle/config.toml (~/.config by default) holds
  the same keys at top level for every project; a project's lists add to it, and its other keys win.
  CLI skip flags override config; --ignore adds to it.
  Use --show-rule to see each violation's rule id (what ignore, fix, and --fix-rule take).
  Bare --fix runs safe fixers only; pass --fix-rule (or --fix-rule all) for risky fixers (continuation-indent, inefficient-multiline-expression, unused-import).
  Use --summary for compact counts by category, rule, and file or root path.

skip pragmas (comments in the code being checked):
  x = 1  # chkstyle: ignore           ignore this line (or put the pragma alone on the line above)
  x = f(a,  # chkstyle: ignore-node   ignore the whole statement starting on this line
  # chkstyle: off                     ignore until "# chkstyle: on"
  # chkstyle: skip                    skip the whole file - or notebook cell (must be in its first 5 lines)

notebooks:
  .ipynb files are checked automatically; violations show cell id and in-cell line
  number. Cells calling ship_export() or nbdev_export() are skipped, as are cells with a skip pragma:
  it applies per cell, and works even on a cell that cannot parse, unlike the
  other pragmas, which need parsed source.
  Narrative rules (fastship notebooks with a `default_exp` cell, and index.ipynb) check
  that markdown prose accompanies the code; nb-narrative = false in config disables them all.

Exit status is 1 when violations are found. Full rule list with examples: README.md.
'''


"""## CLI"""

def main(
    argv: list[str], # Argument vector including program name (e.g. `sys.argv`)
) -> int:            # `0` when clean or disabled, `1` when violations remain
    "Parse CLI arguments, apply `--fix` if requested, print violations, and return exit status."
    import argparse
    parser = argparse.ArgumentParser(description="Check Python files and Jupyter notebooks for style violations",
        epilog=_HELP_EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="*", default=["."], help="Files and/or directories to check")
    parser.add_argument("--skip-path", action="append", default=None, help="Path to skip (repeatable)")
    parser.add_argument("--skip-path-re", help="Regex to skip normalized paths (uses Python re.match)")
    parser.add_argument("--ignore", action="append", default=None, help="Rule id to ignore (repeatable or comma-separated)")
    parser.add_argument("--fix", action="store_true", help="Fix safe mechanical violations in place before checking (use --fix-rule for risky fixers)")
    parser.add_argument("--fix-rule", action="append", default=None, help="Rule id to fix (repeatable or comma-separated)")
    parser.add_argument("--show-rule", action="store_true", help="Show rule ids in violation output")
    parser.add_argument("--summary", action="store_true", help="Print violation counts by category, rule, and file/path")
    parser.add_argument("--context", type=int, default=None, help="Show full offending cells/lines with N surrounding cells/lines")
    args = parser.parse_args(argv[1:])
    all_issues, file_roots, enabled = [], {}, False
    for root in args.paths:
        cfg = load_config(_cfg_root(root))
        if cfg.get("disabled"): continue
        enabled = True
        skip_path_re = args.skip_path_re or cfg.get("skip-path-re")
        skip_paths = args.skip_path if args.skip_path is not None else cfg.get("skip_paths", [])
        ignored = _rule_set(cfg.get("ignore"), args.ignore)
        if not cfg.get("nb-narrative", cfg.get("nb_narrative", True)): ignored |= NB_NARRATIVE_RULES
        fix_rules = _fix_rule_set(args.fix, args.fix_rule, cfg)
        label = root.rstrip("/") or root
        for path in ([root] if os.path.isfile(root) else iter_py_files(root, skip_path_re, skip_paths)):
            if path in file_roots: continue
            file_roots[path] = label
            if fix_rules: fix_path(path, fix_rules)
            all_issues += _filter_violations(check_path(path), ignored)
    if not enabled: return 0
    issues = Issues(sorted(all_issues, key=lambda i: (i.loc, i.lineno, i.rule, i.msg)),
        file_roots=file_roots, multi_root=len(args.paths) > 1 and any(os.path.isdir(p) for p in args.paths))
    if args.summary:
        print(issues.summary())
        return 1 if issues else 0
    if args.context is not None:
        if issues: print(issues.view(args.context))
    else:
        for i in issues:
            print(f"# {i.loc}:{i.lineno}: [{i.rule}] {i.msg}" if args.show_rule else f"# {i.loc}:{i.lineno}: {i.msg}")
            for line in i.lines: print(line)
    print(f"found {len(issues)} potential violation(s)")
    if issues:
        print("Style guidance: fix violations in the spirit of the fast.ai style guide.")
        print("Aim for code that is elegant, readable, and concise, not merely checker-compliant.")
        print("Never apply a change that satisfies chkstyle but makes the code less clear.")
    return 1 if issues else 0

def cli() -> None:
    "Console entrypoint (`chkstyle`) running `main(sys.argv)` and exiting with its status code."
    raise SystemExit(main(sys.argv))

if __name__ == "__main__": cli()
