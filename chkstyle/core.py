import ast, functools, io, json, keyword, math, os, re, symtable, sys, tokenize, tomllib, warnings
from dataclasses import dataclass
from fastcore.nbio import mk_cell
from rgapi import fd

SKIP_DIRS = {".git", ".hg", ".svn", "__pycache__", ".mypy_cache", ".pytest_cache", ".venv", "venv", "dist", "build"}
WRAP_WIDTH = 120
MAX_LINE_LEN = 160
COMBINE_WIDTH = 140  # max length for lines created by joining/condensing
UNUSED_IMPORT_HINT = "remove unused imports; re-exports belong in `__all__` or package `__init__.py`"
NB_EXPORT_KEYS = {"export", "exports", "exporti"}
NB_MIX_EXEMPT_KEYS = {"export", "exports", "exporti", "exec_doc"}
ALL_RULES = "all"
_FSTART, _FEND, _TSTART, _TEND = (getattr(tokenize, n, None) for n in ("FSTRING_START", "FSTRING_END", "TSTRING_START", "TSTRING_END"))
STRING_PART_TYPES = {getattr(tokenize, n) for n in ("FSTRING_MIDDLE", "FSTRING_END", "TSTRING_MIDDLE", "TSTRING_END") if hasattr(tokenize, n)}
NB_NARRATIVE_RULES = set("too-many-defs long-exported-cell long-example-cell long-implementation-run comment-in-example example-run".split())
MAX_CELL_DEFS, MAX_EXPORT_CELL_LINES, MAX_EXAMPLE_CELL_LINES = 3, 50, 10
MAX_IMPLEMENTATION_SCORE, MAX_EXAMPLE_RUN = 24, 3
SUPPORTED_FIX_RULES = set("consecutive-short-imports continuation-indent closing-bracket dict-literal inefficient-multiline-expression lhs-assignment-annotation multi-line-from-import nested-generics semicolon single-line-docstring single-statement-body split-string-literal unused-import".split())
COMPOUND_NODES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try, ast.FunctionDef,
    ast.AsyncFunctionDef, ast.ClassDef)

@dataclass
class Issue:
    "A style issue, with an optional safe edit."
    rule: str; path: str; lineno: int; msg: str; lines: list[str]
    edit: tuple[int, int, str] | None = None

    def violation(self) -> tuple: return self.path, self.lineno, self.rule, self.msg, self.lines

@dataclass
class SourceCtx:
    "Parsed source plus derived checker/fixer state."
    source: str; path: str; lines: list[str]; source_lines: list[str]; tree: object; offsets: list[int]
    suppressed: set[int]; str_spans: dict; line_infos: dict; class_fields: set

_LIST_KEYS = ("skip_paths", "ignore", "fix")

def _read_toml(path):
    if not os.path.exists(path): return {}
    with open(path, "rb") as f: return tomllib.load(f)

def _norm_keys(cfg: dict) -> dict:
    "Fold the `skip-paths` spelling into `skip_paths`."
    cfg = dict(cfg)
    if "skip-paths" in cfg: cfg["skip_paths"] = _as_list(cfg.pop("skip-paths")) + _as_list(cfg.get("skip_paths"))
    return cfg

def user_config() -> dict:
    "Settings shared by every project: `$XDG_CONFIG_HOME/chkstyle/config.toml`, `~/.config` by default."
    return _norm_keys(_read_toml(os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "chkstyle", "config.toml")))

def load_config(root="."):
    "Config from `root`'s pyproject.toml, added to the user config: lists concatenate, skip regexes join, other keys take the project's value."
    user, proj = user_config(), _norm_keys(_read_toml(os.path.join(root, "pyproject.toml")).get("tool", {}).get("chkstyle", {}))
    cfg = {**user, **proj}
    for k in _LIST_KEYS:
        if k in user and k in proj: cfg[k] = _as_list(user[k]) + _as_list(proj[k])
    if user.get("skip-path-re") and proj.get("skip-path-re"): cfg["skip-path-re"] = f"(?:{user['skip-path-re']})|(?:{proj['skip-path-re']})"
    return cfg

def _norm_skip(item) -> str:
    norm = os.path.normpath(str(item).strip()).replace(os.sep, "/")
    return "" if norm == "." else norm.removeprefix("./").strip("/")

def iter_py_files(root: str, skip_path_re=None, skip_paths=None):
    "Iter py and ipynb files, respecting `.gitignore` and configured skips."
    if not os.path.isdir(root): return
    skips = [p for item in _as_list(skip_paths) if (p := _norm_skip(item))]
    root_abs = os.path.abspath(root)
    for path in sorted(fd(root=root, ext=["py", "ipynb"], skip_dir=sorted(SKIP_DIRS | set(skips)), exclude=skips or None)):
        if path.is_symlink(): continue
        rel_os = os.path.relpath(path, root_abs)
        rel = rel_os.replace(os.sep, "/")
        if skip_path_re and (skip_path_re.match(rel) or any(skip_path_re.match(part) for part in rel.split("/"))): continue
        yield os.path.join(root, rel_os)

def dict_keyword_keys(node) -> list[str] | None:
    "Dict keys that can be represented as kwargs."
    keys = []
    for key in node.keys:
        if not isinstance(key, ast.Constant) or not isinstance(key.value, str): return None
        if not key.value.isidentifier() or keyword.iskeyword(key.value): return None
        keys.append(key.value)
    return keys if len(keys) == len(set(keys)) else None

def is_docstring_stmt(stmt) -> bool: return isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)

@functools.lru_cache(maxsize=8)
def _source_lines(source: str) -> list[str]: return source.splitlines(True)

def get_source_segment(source: str, node) -> str | None:
    "`ast.get_source_segment`, with the line split cached per source so a file stays linear however many nodes are asked about"
    if getattr(node, "end_lineno", None) is None or getattr(node, "lineno", None) is None: return None
    lines = _source_lines(source)[node.lineno-1:node.end_lineno]
    if not lines: return None
    lines[-1] = lines[-1].encode("utf-8")[:node.end_col_offset].decode("utf-8")
    lines[0] = lines[0].encode("utf-8")[node.col_offset:].decode("utf-8")
    return "".join(lines)

def segment_lines(source: str, node) -> list[str]:
    seg = get_source_segment(source, node)
    if not seg: return []
    return [line.rstrip() for line in seg.splitlines()]

def node_lines(source: str, lines: list[str], node) -> list[str]:
    seg = segment_lines(source, node)
    if seg: return seg
    lineno = getattr(node, "lineno", None)
    if lineno and 1 <= lineno <= len(lines): return [lines[lineno - 1].rstrip("\n")]
    return []

def first_line_indent(lines: list[str], lineno: int | None) -> int:
    if not lineno or not 1 <= lineno <= len(lines): return 0
    return line_indent(lines[lineno - 1])

def combined_len(seg_lines: list[str], indent: int) -> int: return sum(len(line.strip()) for line in seg_lines) + indent

def _has_trailing_comment(line: str) -> bool:
    "Check if line has a trailing comment (# not at start of stripped content)."
    return not line.lstrip().startswith("#") and "#" in line

def _has_comment(line: str) -> bool:
    "Check if line has a comment (conservative: also matches `#` inside strings)."
    return "#" in line

def line_indent(line: str) -> int: return len(line) - len(line.lstrip())

def is_inefficient_multiline(seg_lines: list[str], indent: int) -> bool:
    if len(seg_lines) <= 1: return False
    if any(_has_comment(line) for line in seg_lines): return False
    total = combined_len(seg_lines, indent)
    needed = math.ceil(total / WRAP_WIDTH)
    return needed < len(seg_lines)

def suite_len(lines: list[str], header_lineno: int | None, stmt_lineno: int | None) -> int | None:
    if not header_lineno or not stmt_lineno: return None
    if header_lineno < 1 or stmt_lineno < 1: return None
    if header_lineno > len(lines) or stmt_lineno > len(lines): return None
    first = lines[header_lineno - 1]
    second = lines[stmt_lineno - 1]
    return len(first.strip()) + 1 + len(second.strip()) + line_indent(first)

def find_suite_header(lines: list[str], start: int, stop: int, keyword: str) -> int:
    if start < 1 or stop < 1 or start > len(lines): return stop
    stop = max(1, min(stop, len(lines)))
    for idx in range(start - 1, stop - 2, -1):
        if lines[idx].lstrip().startswith(f"{keyword}:"): return idx + 1
    return stop

def with_hint(msg: str, hint: str | None = None) -> str:
    "Attach optional fix hint to violation message."
    return f"{msg} (hint: {hint})" if hint else msg

def filter_violations(violations: list[tuple], ignored: set[str] | None = None) -> list[tuple]:
    "Remove ignored violations."
    if not ignored: return violations
    if ALL_RULES in ignored: return []
    return [v for v in violations if v[2] not in ignored]

def _contains_multiline_str(node) -> bool:
    "Check if node or any descendant is a multiline string."
    for n in ast.walk(node):
        if isinstance(n, ast.Constant) and ((isinstance(n.value, str) and "\n" in n.value) or (isinstance(n.value, bytes) and b"\n" in n.value)): return True
        if isinstance(n, ast.JoinedStr) and any(isinstance(v, ast.Constant) and "\n" in str(v.value) for v in n.values): return True
    return False

def max_subscript_depth(node, depth: int = 0) -> int:
    if node is None: return depth
    if isinstance(node, ast.Subscript):
        depth += 1
        return max(depth, max_subscript_depth(node.value, depth), max_subscript_depth(node.slice, depth))
    depths = [max_subscript_depth(child, depth) for child in ast.iter_child_nodes(node)]
    return max(depths) if depths else depth

def class_annassigns(tree) -> set:
    "Annotated assignments in class bodies. These declare fields, so the lhs annotation rule leaves them alone."
    return {stmt for node in ast.walk(tree) if isinstance(node, ast.ClassDef) for stmt in node.body if isinstance(stmt, ast.AnnAssign)}

def _has_pragma(line, pragma):
    "Check if line has pragma in a comment (after #)."
    idx = line.find(pragma)
    if idx == -1: return False
    comment_idx = line.find('#')
    return comment_idx != -1 and comment_idx < idx

_LEN_EXEMPT_TOKS = {tokenize.STRING, tokenize.COMMENT} | {v for t in ('FSTRING_START', 'FSTRING_MIDDLE', 'FSTRING_END') if (v := getattr(tokenize, t, None))}


def ignored_line_len_token_spans(source: str, lines: list[str]) -> dict:
    "Return line->column spans ignored for line length."
    spans = {}
    try: tokens = tokenize.generate_tokens(io.StringIO(source).readline)
    except tokenize.TokenError: return spans
    for tok in tokens:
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

def token_line_infos(source: str) -> dict:
    "Return line start bracket stack and code tokens."
    infos, stack = {}, []
    try: tokens = tokenize.generate_tokens(io.StringIO(source).readline)
    except tokenize.TokenError: return infos
    skip = {tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, tokenize.COMMENT, tokenize.ENDMARKER}
    for tok in tokens:
        row = tok.start[0]
        info = infos.setdefault(row, {"stack": tuple(stack), "tokens": []})
        if tok.type in skip: continue
        info["tokens"].append(tok)
        if tok.type == tokenize.OP and tok.string in "([{": stack.append(row)
        elif tok.type == tokenize.OP and tok.string in ")]}" and stack: stack.pop()
    return infos

def _sym_scope_kind(tab) -> str:
    "Normalize symtable scope kinds."
    kind = tab.get_type()
    return "lambda" if kind == "function" and tab.get_name() == "lambda" else kind

def _scope_key(kind: str, name: str, lineno: int) -> tuple[str, str, int]: return kind, name, lineno

def _scope_bindings(tab) -> set[str]:
    return {sym.get_name() for sym in tab.get_symbols() if sym.is_local() or sym.is_imported() or sym.is_parameter() or sym.is_assigned() or sym.is_namespace()}

def _scope_globals(tab) -> set[str]: return {sym.get_name() for sym in tab.get_symbols() if hasattr(sym, "is_declared_global") and sym.is_declared_global()}

def _scope_nonlocals(tab) -> set[str]: return {sym.get_name() for sym in tab.get_symbols() if sym.is_nonlocal()}

def _new_scope(kind: str, name: str, lineno: int, parent=None, **kw):
    "Scope metadata dict."
    return dict(kind=kind, name=name, lineno=lineno, parent=parent, bindings=set(), globals=set(), nonlocals=set(),
        imports=[], used=set(), free=set(), children={}, kids=[]) | kw

def _build_scope_tree(tab, parent=None):
    "Build scope metadata tree from symtable."
    info = _new_scope(_sym_scope_kind(tab), tab.get_name(), tab.get_lineno(), parent, bindings=_scope_bindings(tab),
        globals=_scope_globals(tab), nonlocals=_scope_nonlocals(tab))
    for child in tab.get_children():
        child_info = _build_scope_tree(child, info)
        info["kids"].append(child_info)
        info["children"].setdefault(_scope_key(child_info["kind"], child_info["name"], child_info["lineno"]), []).append(child_info)
    return info

def _root_scope(scope):
    while scope["parent"] is not None: scope = scope["parent"]
    return scope

def _next_closure_scope(scope):
    scope = scope["parent"]
    while scope is not None and scope["kind"] == "class": scope = scope["parent"]
    return scope

def _resolve_nonlocal(scope, name: str):
    scope = _next_closure_scope(scope)
    while scope is not None and scope["kind"] != "module":
        if name in scope["bindings"]: return scope
        scope = _next_closure_scope(scope)
    return None

def _resolve_name(scope, name: str):
    "Resolve a load name to the scope that binds it."
    start,cur = scope,scope
    while cur is not None:
        if cur["kind"] in {"function", "lambda", "comp"}:
            if name in cur["globals"]: return _root_scope(cur)
            if name in cur["nonlocals"]: return _resolve_nonlocal(cur, name)
            if name in cur["bindings"]: return cur
            cur = _next_closure_scope(cur)
            continue
        if cur["kind"] == "class":
            if cur is start and name in cur["bindings"]: return cur
            cur = cur["parent"]
            continue
        return cur if name in cur["bindings"] else None
    return None

def _bind_names(node, names: set[str]):
    "Collect bound names from a target."
    if isinstance(node, ast.Name): names.add(node.id)
    elif isinstance(node, (ast.List, ast.Tuple)):
        for o in node.elts: _bind_names(o, names)
    elif isinstance(node, ast.Starred): _bind_names(node.value, names)

def _literal_strs(node):
    "Extract literal string names from __all__-like expressions."
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        if not all(isinstance(o, ast.Constant) and isinstance(o.value, str) for o in node.elts): return None
        return [o.value for o in node.elts]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left,right = _literal_strs(node.left),_literal_strs(node.right)
        return None if left is None or right is None else left + right
    return None

def exported_names(tree) -> set[str]:
    "Names exported through a simple static __all__."
    res = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets):
            if vals := _literal_strs(node.value): res.update(vals)
        elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name) and node.target.id == "__all__" and isinstance(node.op, ast.Add):
            if vals := _literal_strs(node.value): res.update(vals)
    return res

def _import_name(alias, from_import: bool=False) -> str:
    "Bound name for an import alias."
    if alias.asname: return alias.asname
    return alias.name if from_import else alias.name.split(".", 1)[0]

def _base_path(path: str) -> str: return path.split(":cell[", 1)[0]

def _all_args(args) -> list:
    "All arg nodes of a function, including vararg/kwarg."
    return args.posonlyargs + args.args + args.kwonlyargs + [arg for arg in (args.vararg, args.kwarg) if arg]

class _UnusedImportVisitor(ast.NodeVisitor):
    "Track imported names that are referenced."
    def __init__(self, scope): self.scope = scope

    def _child_scope(self, kind: str, name: str, lineno: int):
        kids = self.scope["children"].get(_scope_key(kind, name, lineno), [])
        if kids: return kids.pop(0)
        return _new_scope(kind, name, lineno, self.scope)

    def _visit_args(self, args):
        for o in args.defaults + args.kw_defaults:
            if o is not None: self.visit(o)
        for arg in _all_args(args):
            if arg.annotation is not None: self.visit(arg.annotation)

    def _push(self, scope):
        old,self.scope = self.scope,scope
        return old

    def _pop(self, old): self.scope = old

    def _visit_function(self, node, kind: str):
        for o in node.decorator_list: self.visit(o)
        self._visit_args(node.args)
        if getattr(node, "returns", None) is not None: self.visit(node.returns)
        old = self._push(self._child_scope(kind, node.name, node.lineno))
        for stmt in node.body: self.visit(stmt)
        self._pop(old)

    def _visit_comp(self, node, *parts):
        if not node.generators:
            for o in parts: self.visit(o)
            return
        first = node.generators[0]
        self.visit(first.iter)
        comp = _new_scope("comp", "comp", node.lineno, self.scope)
        old = self._push(comp)
        _bind_names(first.target, comp["bindings"])
        for o in first.ifs: self.visit(o)
        for gen in node.generators[1:]:
            self.visit(gen.iter)
            _bind_names(gen.target, comp["bindings"])
            for o in gen.ifs: self.visit(o)
        for o in parts: self.visit(o)
        self._pop(old)

    def visit_Import(self, node): self.scope["imports"].append((node, [_import_name(o) for o in node.names]))

    def visit_ImportFrom(self, node):
        if node.module == "__future__": return
        names = [_import_name(o, from_import=True) for o in node.names if o.name != "*"]
        if names: self.scope["imports"].append((node, names))

    def visit_Name(self, node):
        if not isinstance(node.ctx, ast.Load): return
        scope = _resolve_name(self.scope, node.id)
        if scope and node.id in scope["bindings"]:
            if any(name == node.id for _node,names in scope["imports"] for name in names): scope["used"].add(node.id)
            return
        self.scope["free"].add(node.id)

    def visit_FunctionDef(self, node): self._visit_function(node, "function")
    def visit_AsyncFunctionDef(self, node): self._visit_function(node, "function")

    def visit_ClassDef(self, node):
        for o in node.decorator_list: self.visit(o)
        for o in node.bases: self.visit(o)
        for o in node.keywords: self.visit(o)
        old = self._push(self._child_scope("class", node.name, node.lineno))
        for stmt in node.body: self.visit(stmt)
        self._pop(old)

    def visit_Lambda(self, node):
        self._visit_args(node.args)
        old = self._push(self._child_scope("lambda", "lambda", node.lineno))
        self.visit(node.body)
        self._pop(old)

    def visit_ListComp(self, node): self._visit_comp(node, node.elt)
    def visit_SetComp(self, node): self._visit_comp(node, node.elt)
    def visit_GeneratorExp(self, node): self._visit_comp(node, node.elt)
    def visit_DictComp(self, node): self._visit_comp(node, node.key, node.value)

def _analyze_usage(source: str, tree, path: str):
    "Build scope tree populated with import and free-name usage."
    root = _build_scope_tree(symtable.symtable(source, _base_path(path), "exec"))
    _UnusedImportVisitor(root).visit(tree)
    return root

def _collect_scope_names(scope, key: str) -> set[str]:
    "Collect a set-valued field from a scope tree."
    names = set(scope[key])
    for child in scope["kids"]: names.update(_collect_scope_names(child, key))
    return names

def _unused_import_items(scope, exports: set[str], items: list[tuple]):
    "Collect unused imports from a scope tree."
    keep = exports if scope["kind"] == "module" else set()
    for node,names in scope["imports"]:
        unused = [name for name in names if name not in scope["used"] and name not in keep]
        if unused: items.append((node, unused, scope["kind"]))
    for child in scope["kids"]: _unused_import_items(child, exports, items)

def unused_import_items(source: str, tree, path: str) -> list[tuple]:
    "Return unused import items, excluding package __init__.py re-export patterns."
    if os.path.basename(_base_path(path)) == "__init__.py": return []
    items = []
    _unused_import_items(_analyze_usage(source, tree, path), exported_names(tree), items)
    return items

def free_load_names(source: str, tree, path: str) -> set[str]:
    "Return unresolved loaded names."
    return _collect_scope_names(_analyze_usage(source, tree, path), "free")

def _is_short_single_import(node, lines: list[str]) -> bool:
    "Check if node is a short single-module import."
    if not isinstance(node, ast.Import): return False
    if getattr(node, "end_lineno", node.lineno) != node.lineno or len(node.names) != 1: return False
    line = lines[node.lineno - 1].rstrip("\n")
    if not line.strip().startswith("import "): return False
    return len(line) < 50 and not _has_trailing_comment(line)

def _import_names_src(nodes: list, lines: list[str]) -> str:
    "Joined module names for a run of import statements."
    return ", ".join(lines[node.lineno - 1].strip().removeprefix("import ").strip() for node in nodes)

def _combined_import_len(nodes: list, lines: list[str]) -> int:
    "Combined length for a run of import statements."
    return first_line_indent(lines, nodes[0].lineno) + len("import ") + len(_import_names_src(nodes, lines))

def line_len_without_spans(line: str, spans: list[tuple]) -> int:
    "Length after removing span ranges from a line."
    if not spans: return len(line)
    merged = []
    for start, end in sorted(spans):
        start, end = max(0, min(start, len(line))), max(0, min(end, len(line)))
        if start > end: start, end = end, start
        if not merged or start > merged[-1][1]: merged.append([start, end])
        else: merged[-1][1] = max(merged[-1][1], end)
    removed = sum(end - start for start, end in merged)
    return len(line) - removed

def should_skip_file(lines: list[str]) -> bool: return any(_has_pragma(line, "chkstyle: skip") for line in lines[:5])

def suppressed_lines(lines: list[str]) -> set[int]:
    suppressed = set()
    off = False
    ignore_next = False
    for lineno, line in enumerate(lines, start=1):
        stripped = line.strip()
        if _has_pragma(line, "chkstyle: on"):
            off = False
            ignore_next = False
            continue
        if _has_pragma(line, "chkstyle: off"):
            off = True
            ignore_next = False
            suppressed.add(lineno)
            continue
        if off: suppressed.add(lineno)
        if _has_pragma(line, "chkstyle: ignore"):
            if stripped.startswith("#"): ignore_next = True
            else: suppressed.add(lineno)
        elif ignore_next and stripped and not stripped.startswith("#"):
            suppressed.add(lineno)
            ignore_next = False
    return suppressed

def node_suppressed_lines(lines: list[str], tree) -> set[int]:
    "Lines covered by nodes starting on a `chkstyle: ignore-node` line (a comment-only pragma marks the next line)."
    marked = {i + line.strip().startswith("#") for i, line in enumerate(lines, start=1) if _has_pragma(line, "chkstyle: ignore-node")}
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

def _node_span(node, ctx: SourceCtx) -> tuple[int, int]:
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

def _has_comments(lines: list[str]) -> bool:
    "Check if any line has a comment."
    return any(_has_comment(line) for line in lines)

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
    "Line ranges of __all__ assignments (auto-generated by nbdev)."
    lines = set()
    for node in ast.iter_child_nodes(tree):
        is_all = (isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets)
            or isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name) and node.target.id == "__all__")
        if is_all: lines.update(range(node.lineno, node.end_lineno + 1))
    return lines

def _source_ctx(source: str, path: str) -> tuple[SourceCtx | None, list[Issue]]:
    "Build source context or syntax issue."
    lines = source.splitlines()
    if should_skip_file(lines): return None, []
    try: tree = ast.parse(source, filename=path)
    except SyntaxError as e: return None, [Issue("syntax-error", path, e.lineno or 1, f"syntax error: {e.msg}", [])]
    source_lines = source.splitlines(True)
    suppressed = suppressed_lines(lines) | _all_assign_lines(tree) | node_suppressed_lines(lines, tree)
    offsets = _line_offsets(source)
    ctx = SourceCtx(source, path, lines, source_lines, tree, offsets, suppressed, ignored_line_len_token_spans(source, lines),
        token_line_infos(source), class_annassigns(tree))
    return ctx, []

def _new_issue(ctx: SourceCtx, rule: str, lineno: int, msg: str, lines: list[str], edit=None) -> Issue | None:
    "Create issue unless the line is suppressed."
    if lineno in ctx.suppressed: return None
    return Issue(rule, ctx.path, lineno, msg, lines, edit)

def _append_issue(issues: list[Issue], issue: Issue | None):
    if issue is not None: issues.append(issue)

def _node_edit(ctx: SourceCtx, node, repl: str) -> tuple[int, int, str]:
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
    if is_inefficient_multiline(lines, indent): return None
    res = "\n".join(lines)
    try: ast.parse(res, mode="eval")
    except SyntaxError: return None
    return res


def _dict_fix_src(node, source: str, indent: int) -> str | None:
    "Replacement source for an eligible dict literal."
    keys = dict_keyword_keys(node)
    if not keys or any(value is None for value in node.values): return None
    parts = []
    for key,value in zip(keys, node.values):
        val_src = get_source_segment(source, value)
        if val_src is None: return None
        parts.append(f"{key}={val_src.strip()}")
    res = f"dict({', '.join(parts)})"
    if indent + len(res) <= COMBINE_WIDTH: return res
    return _resplit(res, node.col_offset, indent)

def _simplify_annotation(node, depth: int = 0):
    "Remove nested generic levels beyond depth 1."
    if isinstance(node, ast.Subscript):
        if depth >= 1: return _simplify_annotation(node.value, depth)
        return ast.copy_location(ast.Subscript(value=_simplify_annotation(node.value, depth),
            slice=_simplify_annotation(node.slice, depth + 1), ctx=ast.Load()), node)
    if isinstance(node, ast.Tuple):
        elts = [_simplify_annotation(elt, depth) for elt in node.elts]
        return ast.copy_location(ast.Tuple(elts=elts, ctx=ast.Load()), node)
    return node

def _single_docstring_issue(ctx: SourceCtx, stmt) -> Issue | None:
    "Issue for a one-line docstring using triple quotes."
    doc = stmt.value.value
    if "\n" in doc: return None
    seg = get_source_segment(ctx.source, stmt) or ""
    if not re.match(r'^[ \t]*[rRuUbBfF]*\"\"\"', seg): return None
    edit = None if _has_comments(segment_lines(ctx.source, stmt)) else _node_edit(ctx, stmt, repr(doc))
    msg = with_hint("single-line docstring uses triple quotes", "use single quotes or double quotes for one-line docstrings")
    return _new_issue(ctx, "single-line-docstring", stmt.lineno, msg, node_lines(ctx.source, ctx.lines, stmt), edit)

def _dict_issue(ctx: SourceCtx, node) -> Issue | None:
    "Issue for dict literal that can be written as dict kwargs."
    if len(node.keys) < 3 or not dict_keyword_keys(node): return None
    edit = None
    seg_lines = segment_lines(ctx.source, node)
    if not _has_comments(seg_lines):
        repl = _dict_fix_src(node, ctx.source, first_line_indent(ctx.lines, node.lineno))
        if repl: edit = _node_edit(ctx, node, repl)
    msg = with_hint("dict literal with 3+ identifier keys", "prefer dict(a=a, b=b, c=c) when keys are identifiers")
    return _new_issue(ctx, "dict-literal", node.lineno, msg, node_lines(ctx.source, ctx.lines, node), edit)

def _lhs_issue(ctx: SourceCtx, node) -> Issue | None:
    "Issue for lhs assignment annotation."
    if node in ctx.class_fields: return None
    edit = None
    if node.value is not None and not _has_comments(segment_lines(ctx.source, node)):
        target, value = get_source_segment(ctx.source, node.target), get_source_segment(ctx.source, node.value)
        if target and value: edit = _node_edit(ctx, node, f"{target.strip()} = {value.strip()}")
    msg = with_hint("lhs assignment annotation", "move the type hint to function signatures; keep plain assignments in normal code")
    return _new_issue(ctx, "lhs-assignment-annotation", node.lineno, msg, node_lines(ctx.source, ctx.lines, node), edit)

def _from_import_issue(ctx: SourceCtx, node) -> Issue | None:
    "Issue for multi-line from import."
    seg = get_source_segment(ctx.source, node) or ""
    if "\n" not in seg: return None
    import_lines = node_lines(ctx.source, ctx.lines, node)
    total_len = sum(len(line.strip()) for line in import_lines)
    edit = None
    if total_len <= COMBINE_WIDTH:
        repl = _from_import_src(node)
        if not _has_comments(import_lines) and first_line_indent(ctx.lines, node.lineno) + len(repl) <= COMBINE_WIDTH: edit = _node_edit(ctx, node, repl)
        msg = with_hint("multi-line from-import", "use a single-line import when it fits")
        return _new_issue(ctx, "multi-line-from-import", node.lineno, msg, import_lines, edit)
    if not is_inefficient_multiline(import_lines, first_line_indent(ctx.lines, node.lineno)): return None
    msg = with_hint("inefficient multi-line from-import", "condense to fewer lines")
    return _new_issue(ctx, "inefficient-multiline-from-import", node.lineno, msg, import_lines)

def _multiline_sig_issue(ctx: SourceCtx, node) -> Issue | None:
    "Issue for inefficient multiline signature/header."
    if not node.body: return None
    start, body_start = node.lineno, node.body[0].lineno
    if not start or not body_start or body_start <= start: return None
    seg_lines = [ctx.lines[i - 1].rstrip("\n") for i in range(start, body_start)]
    if any(line.lstrip().startswith("@") for line in seg_lines[1:]): return None
    if not is_inefficient_multiline(seg_lines, first_line_indent(ctx.lines, start)): return None
    msg = with_hint("inefficient multiline signature/header", "condense to fewer lines; avoid leaving `(`, `dict(`, or `{` on their own line")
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

def _multiline_expr_issue(ctx: SourceCtx, node, split_ranges=()) -> Issue | None:
    "Issue for inefficient multiline expression."
    if not node or getattr(node, "end_lineno", node.lineno) <= node.lineno: return None
    if _contains_multiline_str(node): return None
    if any(s <= node.lineno and node.end_lineno <= e for s, e in split_ranges): return None
    seg_lines = segment_lines(ctx.source, node)
    if not seg_lines or len(seg_lines) <= 1: return None
    if not is_inefficient_multiline(seg_lines, first_line_indent(ctx.lines, node.lineno)): return None
    edit = None
    if not _has_comments(seg_lines):
        indent = first_line_indent(ctx.lines, node.lineno)
        repl = _join_expr_lines(seg_lines, node)
        if repl is None and not re.search(r'(?:^|[^\w])[bBuUfF]*[rR][bBuUfF]*["\']', "\n".join(seg_lines)): repl = ast.unparse(node)
        if repl and indent + len(repl) > COMBINE_WIDTH: repl = _resplit(repl, node.col_offset, indent)
        if repl: edit = _node_edit(ctx, node, repl)
    msg = with_hint("inefficient multiline expression", "condense to fewer lines; avoid leaving `(`, `dict(`, or `{` on their own line")
    return _new_issue(ctx, "inefficient-multiline-expression", node.lineno, msg, seg_lines, edit)

def _annotation_issues(ctx: SourceCtx, node, check_nested: bool=False) -> list[Issue]:
    "Issues for an annotation node."
    issues = []
    if node is None: return issues
    if getattr(node, "end_lineno", node.lineno) > node.lineno:
        seg_lines = segment_lines(ctx.source, node)
        if is_inefficient_multiline(seg_lines, first_line_indent(ctx.lines, node.lineno)):
            msg = with_hint("inefficient multiline annotation", "condense to fewer lines or extract part of the type into a named alias")
            _append_issue(issues, _new_issue(ctx, "inefficient-multiline-annotation", node.lineno, msg, seg_lines))
    if not check_nested: return issues
    depth = max_subscript_depth(node)
    if depth >= 2:
        msg = with_hint(f"nested generics depth {depth}", "simplify or alias nested parts; less precise is fine if still correct")
        edit = _node_edit(ctx, node, ast.unparse(_simplify_annotation(node)))
        _append_issue(issues, _new_issue(ctx, "nested-generics", getattr(node, "lineno", 1), msg, node_lines(ctx.source, ctx.lines, node), edit))
    return issues

def _unused_import_issues(ctx: SourceCtx) -> list[Issue]:
    "Issues for unused imports."
    issues = []
    for node,unused,_kind in unused_import_items(ctx.source, ctx.tree, ctx.path):
        edit = None
        if getattr(node, "end_lineno", node.lineno) == node.lineno and not _has_comment(ctx.lines[node.lineno - 1]):
            aliases = [alias for alias in node.names if _import_name(alias, isinstance(node, ast.ImportFrom)) not in unused]
            start,end = _line_span(ctx.source_lines, ctx.offsets, node.lineno)
            if aliases:
                repl = ("import " + ", ".join(_alias_src(alias) for alias in aliases)) if isinstance(node, ast.Import) else _from_import_src(node, aliases)
                repl = " " * first_line_indent(ctx.lines, node.lineno) + repl + _line_ending(ctx.source_lines[node.lineno - 1])
            else: repl = ""
            edit = start, end, repl
        msg = with_hint(f"unused import: {', '.join(unused)}", UNUSED_IMPORT_HINT)
        _append_issue(issues, _new_issue(ctx, "unused-import", node.lineno, msg, node_lines(ctx.source, ctx.lines, node), edit))
    return issues

def _short_import_issues(ctx: SourceCtx) -> list[Issue]:
    "Issues for consecutive short imports."
    issues = []
    imports = sorted((node for node in ast.walk(ctx.tree) if isinstance(node, ast.Import)),
        key=lambda node: (node.lineno, getattr(node, "end_lineno", node.lineno)))
    run = []
    def flush():
        if len(run) < 2: return
        import_lines = [ctx.lines[node.lineno - 1].rstrip("\n") for node in run]
        start,end = _line_span(ctx.source_lines, ctx.offsets, run[0].lineno, run[-1].lineno)
        indent = " " * first_line_indent(ctx.lines, run[0].lineno)
        repl = f"{indent}import {_import_names_src(run, ctx.lines)}{_line_ending(ctx.source_lines[run[-1].lineno - 1])}"
        msg = with_hint("consecutive short imports", "combine consecutive short imports onto one line: `import a, b`")
        _append_issue(issues, _new_issue(ctx, "consecutive-short-imports", run[0].lineno, msg, import_lines, (start, end, repl)))
    for node in imports:
        if not _is_short_single_import(node, ctx.lines) or node.lineno in ctx.suppressed:
            flush()
            run = []
            continue
        if not run:
            run = [node]
            continue
        prev = run[-1]
        same_indent = first_line_indent(ctx.lines, node.lineno) == first_line_indent(ctx.lines, prev.lineno)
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

def _closer_drops_comma(ctx: SourceCtx, opener_row: int, closer: str) -> bool:
    "True when the trailing comma before `closer` is redundant. It always is before `]` or `}`. Before `)` it is only when the opener follows a name or a closing bracket, which excludes `(x,)` tuples."
    if closer != ")": return True
    toks = ctx.line_infos[opener_row]["tokens"]
    idxs = [i for i, t in enumerate(toks) if t.type == tokenize.OP and t.string == "("]
    if not idxs or not idxs[-1]: return False
    prev = toks[idxs[-1] - 1]
    return prev.string in ")]" or (prev.type == tokenize.NAME and not keyword.iskeyword(prev.string))

_STR_KINDS = {"str", "fstr", "tstr"}
def _str_prefix(s: str) -> str: return re.match(r"[a-zA-Z]*", s).group()
def _tok_off(ctx: SourceCtx, pos: tuple) -> int: return ctx.offsets[pos[0] - 1] + pos[1]
def _unescape_quotes(body: str, q: str) -> str: return re.sub(r"(?<!\\)((?:\\\\)*)\\" + q, r"\1" + q, body)

def _triple_body(val: str | bytes, q: str) -> str:
    "Escape `val` for a triple-quoted literal using quote `q`, preserving real newlines."
    nl, pfx = (b"\n", 1) if isinstance(val, bytes) else ("\n", 0)
    lines = [_unescape_quotes((r := repr(part))[pfx + 1:-1], r[pfx]) for part in val.split(nl)]
    body = "\n".join(lines).replace(q * 3, q * 2 + "\\" + q)
    return body[:-1] + "\\" + q if body.endswith(q) else body

def _format_split_str(orig_src: str, units: list) -> tuple[str | None, bool]:
    "Format implicitly concatenated plain/raw/bytes/f-string literals into one literal."
    try: node = ast.parse(f"(\n{orig_src}\n)", mode="eval").body
    except SyntaxError: return None, False
    orig_dump = ast.dump(node)
    s0 = units[0][1].string
    q0 = s0[len(_str_prefix(s0))]
    qs = (q0, "'" if q0 == '"' else '"')
    pfxs = [_str_prefix(u[1].string).lower() for u in units]
    all_raw, any_raw = all("r" in p for p in pfxs), any("r" in p for p in pfxs)
    if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
        val = node.value
        is_bytes = isinstance(val, bytes)
        nl, b_pfx = (b"\n", "b") if is_bytes else ("\n", "")
        is_ml = nl in val.strip(nl)
        if any_raw:
            try: text = val.decode("ascii") if is_bytes else val
            except UnicodeDecodeError: text = None
            if text is not None:
                raw_pfx = "rb" if is_bytes else "r"
                delims = [q * 3 for q in qs] if is_ml else [*qs, *(q * 3 for q in qs)]
                for delim in delims:
                    cand = f"{raw_pfx}{delim}{text}{delim}"
                    if _same_expr(cand, orig_dump): return cand, is_ml
            if all_raw: return None, is_ml
        if is_ml:
            raw_nl = val.decode("latin1") if is_bytes else val
            for q in sorted(qs, key=lambda q: (q * 3 in raw_nl, raw_nl.endswith(q))):
                cand = f"{b_pfx}{q * 3}{_triple_body(val, q)}{q * 3}"
                if _same_expr(cand, orig_dump): return cand, True
            return None, True
        r = repr(val)
        cands = [r]
        if q0 == '"' and r[len(b_pfx)] == "'":
            inner = r[len(b_pfx) + 1:-1]
            if '"' not in inner and "'" not in inner: cands.insert(0, f'{b_pfx}"{inner}"')
        for cand in cands:
            if _same_expr(cand, orig_dump): return cand, False
        return None, False
    if isinstance(node, ast.JoinedStr):
        lit = "".join(c.value for c in node.values if isinstance(c, ast.Constant) and isinstance(c.value, str))
        is_ml = "\n" in lit.strip("\n")
        def fval(v):
            u = ast.unparse(ast.JoinedStr([v]))
            return u[4:-3] if u[1:4] in ('"""', "'''") else u[2:-1]
        if any_raw:
            body = "".join(v.value.replace("{", "{{").replace("}", "}}") if isinstance(v, ast.Constant) else fval(v) for v in node.values)
            delims = [q * 3 for q in qs] if is_ml else [*qs, *(q * 3 for q in qs)]
            for delim in delims:
                cand = f"rf{delim}{body}{delim}"
                if _same_expr(cand, orig_dump): return cand, is_ml
            if all_raw: return None, is_ml
        if not is_ml:
            cand = ast.unparse(node)
            return (cand, False) if _same_expr(cand, orig_dump) else (None, False)
        for q in qs:
            body = "".join(_triple_body(v.value, q).replace("{", "{{").replace("}", "}}") if isinstance(v, ast.Constant) else fval(v) for v in node.values)
            cand = f"f{q * 3}{body}{q * 3}"
            if _same_expr(cand, orig_dump): return cand, True
        return None, True
    return None, False

def _group_str_items(tokens: list) -> list:
    "Group raw tokens into flat `(kind, start_tok, end_tok)` tuples, collapsing f/t-string spans."
    items, i, n = [], 0, len(tokens)
    while i < n:
        tok = tokens[i]
        if tok.type == tokenize.STRING:
            pfx = _str_prefix(tok.string).lower()
            items.append(("fstr" if "f" in pfx else ("tstr" if "t" in pfx else "str"), tok, tok))
            i += 1
        elif (_FSTART and tok.type == _FSTART) or (_TSTART and tok.type == _TSTART):
            is_f = tok.type == _FSTART
            start_t, end_t = (_FSTART, _FEND) if is_f else (_TSTART, _TEND)
            end_tok, depth, i = tok, 1, i + 1
            while i < n and depth:
                if tokens[i].type == start_t: depth += 1
                elif tokens[i].type == end_t: depth -= 1
                end_tok, i = tokens[i], i + 1
            items.append(("fstr" if is_f else "tstr", tok, end_tok))
        else:
            items.append((tok.type, tok, tok))
            i += 1
    return items

def _grouping_parens(items: list, run_start: int, run_end: int):
    "Return `(open_tok, close_tok, needs_space)` if the run is the sole expression in grouping parens."
    l, r = run_start - 1, run_end + 1
    while l >= 0 and items[l][0] == tokenize.NL: l -= 1
    while r < len(items) and items[r][0] == tokenize.NL: r += 1
    if l < 0 or r >= len(items) or items[l][0] != tokenize.OP or items[r][0] != tokenize.OP: return None
    ot, ct = items[l][1], items[r][1]
    if ot.string != "(" or ct.string != ")": return None
    p = l - 1
    while p >= 0 and items[p][0] in (tokenize.NL, tokenize.COMMENT): p -= 1
    if p < 0: return ot, ct, False
    if items[p][0] in _STR_KINDS: return None
    prev = items[p][1]
    if prev.type in (tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, tokenize.ENCODING): return ot, ct, False
    if prev.type == tokenize.OP and prev.string not in {")", "]", "}", "..."}: return ot, ct, False
    if prev.type == tokenize.NAME and keyword.iskeyword(prev.string) and prev.string not in {"True", "False", "None"}:
        return ot, ct, prev.end == ot.start
    return None

def _split_string_issues(ctx: SourceCtx):
    "Issues for multiline implicitly concatenated string literals, plus owned closer lines and string line ranges."
    issues, closers, ranges = [], set(), []
    try: tokens = list(tokenize.generate_tokens(io.StringIO(ctx.source).readline))
    except tokenize.TokenError: return issues, closers, ranges
    items = _group_str_items(tokens)
    i, n = 0, len(items)
    while i < n:
        if items[i][0] not in _STR_KINDS:
            i += 1
            continue
        run_start, units, has_comment, last_str, j = i, [items[i]], False, i, i + 1
        while j < n:
            kind = items[j][0]
            if kind in _STR_KINDS:
                units.append(items[j])
                last_str = j
            elif kind == tokenize.NL: pass
            elif kind == tokenize.COMMENT: has_comment = True
            else: break
            j += 1
        i = last_str + 1
        if len(units) < 2: continue
        first_tok, last_tok = units[0][1], units[-1][2]
        if first_tok.start[0] >= last_tok.end[0]: continue
        if last_str + 1 < n and items[last_str + 1][0] == tokenize.COMMENT: has_comment = True
        if has_comment:
            ranges.append((first_tok.start[0], last_tok.end[0]))
            continue
        parens = _grouping_parens(items, run_start, last_str)
        lineno = parens[0].start[0] if parens else first_tok.start[0]
        if lineno in ctx.suppressed or first_tok.start[0] in ctx.suppressed: continue
        if not parens:
            l = run_start - 1
            while l >= 0 and items[l][0] == tokenize.NL: l -= 1
            if l >= 0 and items[l][0] == tokenize.COMMENT and items[l][1].start[0] in ctx.suppressed: continue
        run_s, run_e = _tok_off(ctx, first_tok.start), _tok_off(ctx, last_tok.end)
        orig_src = ctx.source[run_s:run_e]
        repl, is_ml = (None, False) if any(u[0] == "tstr" for u in units) else _format_split_str(orig_src, units)
        edit = None
        if repl is not None:
            if parens:
                ot, ct, needs_space = parens
                edit = _tok_off(ctx, ot.start), _tok_off(ctx, ct.end), (" " if needs_space else "") + repl
            else: edit = run_s, run_e, repl
        end_line = parens[1].end[0] if parens else last_tok.end[0]
        if parens and parens[1].start[0] > parens[0].start[0]: closers.add(parens[1].start[0])
        ranges.append((lineno, end_line))
        hint = "use a triple-quoted multiline string literal" if is_ml else "join into a single-line string literal"
        _append_issue(issues, _new_issue(ctx, "split-string-literal", lineno, with_hint("split string literal", hint), ctx.lines[lineno - 1:end_line], edit))
    return issues, closers, ranges

def _standalone_closer_issues(ctx: SourceCtx, skip_lines: set[int] = ()) -> list[Issue]:
    "Issues for closing brackets on their own line."
    issues = []
    for lineno, info in sorted(ctx.line_infos.items()):
        if lineno in skip_lines: continue
        toks = info["tokens"]
        if len(toks) != 1 or not info["stack"]: continue
        tok = toks[0]
        if tok.type != tokenize.OP or tok.string not in ")]}": continue
        if _has_comment(ctx.lines[lineno - 1]) or ctx.lines[lineno - 1].strip() != tok.string: continue
        start,end = _line_span(ctx.source_lines, ctx.offsets, lineno - 1, lineno)
        prev = _line_body(ctx.source_lines[lineno - 2]).rstrip()
        if prev.endswith(",") and _closer_drops_comma(ctx, info["stack"][-1], tok.string): prev = prev[:-1]
        joined = f"{prev}{tok.string}{_line_ending(ctx.source_lines[lineno - 1])}"
        edit = None if _has_comment(ctx.lines[lineno - 2]) else (start, end, joined)
        msg = with_hint("closing bracket on its own line", "move `)`, `]`, or `}` to the end of the previous content line")
        _append_issue(issues, _new_issue(ctx, "closing-bracket", lineno, msg, [ctx.lines[lineno - 1]], edit))
    return issues

def _continuation_indent_issues(ctx: SourceCtx) -> list[Issue]:
    "Issues for continuation indentation."
    issues = []
    for lineno, info in sorted(ctx.line_infos.items()):
        if not info["stack"] or not info["tokens"]: continue
        first = info["tokens"][0]
        if first.type == tokenize.OP and first.string in ")]}": continue
        if first.type in STRING_PART_TYPES or first.start[1] != line_indent(ctx.lines[lineno - 1]): continue
        expected = first_line_indent(ctx.lines, info["stack"][-1]) + 4
        if line_indent(ctx.lines[lineno - 1]) == expected: continue
        start,end = _line_span(ctx.source_lines, ctx.offsets, lineno)
        edit = start, end, " " * expected + ctx.lines[lineno - 1].lstrip() + _line_ending(ctx.source_lines[lineno - 1])
        hint = "indent continuation lines exactly 4 spaces beyond the line that opened the block"
        _append_issue(issues, _new_issue(ctx, "continuation-indent", lineno, with_hint("continuation line indent", hint), [ctx.lines[lineno - 1]], edit))
    return issues

def _line_length_issues(ctx: SourceCtx) -> list[Issue]:
    issues = []
    hint = "wrap at a natural boundary (args/operators); if reformatted literals got taller, avoid lonely `dict(`/`{` lines"
    for lineno, line in enumerate(ctx.lines, start=1):
        if len(line) <= MAX_LINE_LEN: continue
        if line_len_without_spans(line, ctx.str_spans.get(lineno, [])) <= MAX_LINE_LEN: continue
        _append_issue(issues, _new_issue(ctx, "line-too-long", lineno, with_hint(f"line >{MAX_LINE_LEN} chars", hint), [line]))
    return issues

def _class_field_semicolon_line(ctx: SourceCtx, lineno: int) -> bool:
    "Check if a semicolon line only contains class field annotations."
    stmts = [node for node in ast.walk(ctx.tree) if isinstance(node, ast.stmt) and getattr(node, "lineno", None) == lineno]
    stmts = [node for node in stmts if not isinstance(node, ast.ClassDef)]
    return bool(stmts) and all(isinstance(node, ast.AnnAssign) and node in ctx.class_fields for node in stmts)

def _semicolon_issues(ctx: SourceCtx) -> list[Issue]:
    "Issues for semicolon statement separators."
    issues = []
    try: tokens = list(tokenize.generate_tokens(io.StringIO(ctx.source).readline))
    except tokenize.TokenError: return issues
    semis = {}
    for tok in tokens:
        if tok.type == tokenize.OP and tok.string == ";": semis.setdefault(tok.start[0], []).append(tok.start[1])
    for lineno, cols in semis.items():
        line = ctx.lines[lineno - 1]
        # A trailing `;` separates nothing (in notebook cells it's the output-suppression idiom) - only count separators with a statement after them
        cols = [c for c in cols if line[c + 1:].strip() and not line[c + 1:].lstrip().startswith("#")]
        if not cols: continue
        if _class_field_semicolon_line(ctx, lineno): continue
        if line.lstrip().startswith("class "): continue
        edit = None
        if not _has_comment(line) and ":" not in line[:min(cols)]:
            parts = [part.strip() for part in line.split(";")]
            if all(parts):
                start,end = _line_span(ctx.source_lines, ctx.offsets, lineno)
                indent, newline = " " * first_line_indent(ctx.lines, lineno), _line_ending(ctx.source_lines[lineno - 1])
                # `newline` is empty on a cell's final line - the separator between parts must still be a real newline
                sep = newline or "\n"
                edit = start, end, sep.join(indent + part for part in parts) + newline
        msg = with_hint("semicolon statement separator", "split into separate statements on separate lines")
        _append_issue(issues, _new_issue(ctx, "semicolon", lineno, msg, [line], edit))
    return issues

def _suite_issue(ctx: SourceCtx, parent_kind: str, node, suite) -> Issue | None:
    "Issue (with edit when safe) for a single-statement suite."
    if not suite or len(suite) != 1: return None
    stmt = suite[0]
    if is_docstring_stmt(stmt) or isinstance(stmt, COMPOUND_NODES): return None
    if parent_kind == "else" and isinstance(node, ast.If) and isinstance(stmt, ast.If): return None
    if getattr(stmt, "end_lineno", stmt.lineno) > stmt.lineno: return None
    header_lineno = getattr(node, "lineno", stmt.lineno)
    if parent_kind in ("else", "finally"): header_lineno = find_suite_header(ctx.lines, stmt.lineno, header_lineno, parent_kind)
    if stmt.lineno <= header_lineno: return None
    if any(_has_comment(ctx.lines[i - 1]) for i in range(header_lineno, stmt.lineno + 1)): return None
    total_len = suite_len(ctx.lines, header_lineno, stmt.lineno)
    if total_len is None or total_len > COMBINE_WIDTH: return None
    header_line, body_line = ctx.lines[header_lineno - 1], ctx.lines[stmt.lineno - 1]
    edit = None
    if stmt.lineno == header_lineno + 1:
        start,end = _line_span(ctx.source_lines, ctx.offsets, header_lineno, stmt.lineno)
        edit = start, end, f"{header_line.rstrip()} {body_line.strip()}{_line_ending(ctx.source_lines[stmt.lineno - 1])}"
    msg = with_hint(f"{parent_kind} single-statement body not one-liner", "put the simple body statement on the header line if it still reads clearly")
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

def source_issues(source: str, path: str, check_unused: bool=True) -> list[Issue]:
    "Collect style issues and optional fixes from source."
    ctx, issues = _source_ctx(source, path)
    if ctx is None: return issues
    split_issues, split_closers, split_ranges = _split_string_issues(ctx)
    issues += split_issues
    if check_unused: issues += _unused_import_issues(ctx)
    issues += _short_import_issues(ctx)
    issues += _standalone_closer_issues(ctx, skip_lines=split_closers)
    issues += _continuation_indent_issues(ctx)
    issues += _line_length_issues(ctx)
    issues += _semicolon_issues(ctx)
    if ctx.tree.body and is_docstring_stmt(ctx.tree.body[0]): _append_issue(issues, _single_docstring_issue(ctx, ctx.tree.body[0]))
    for node in ast.walk(ctx.tree):
        if isinstance(node, ast.Dict): _append_issue(issues, _dict_issue(ctx, node))
        if isinstance(node, ast.AnnAssign):
            _append_issue(issues, _lhs_issue(ctx, node))
            _append_issue(issues, _multiline_expr_issue(ctx, node.value, split_ranges))
            issues += _annotation_issues(ctx, node.annotation)
        if isinstance(node, ast.ImportFrom): _append_issue(issues, _from_import_issue(ctx, node))
        has_doc = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body
        if has_doc and is_docstring_stmt(node.body[0]): _append_issue(issues, _single_docstring_issue(ctx, node.body[0]))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _append_issue(issues, _multiline_sig_issue(ctx, node))
            if node.returns: issues += _annotation_issues(ctx, node.returns)
            for arg in _all_args(node.args):
                if arg.annotation: issues += _annotation_issues(ctx, arg.annotation, check_nested=True)
        if isinstance(node, ast.ClassDef): _append_issue(issues, _multiline_sig_issue(ctx, node))
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.Return)): _append_issue(issues, _multiline_expr_issue(ctx, node.value, split_ranges))
        if isinstance(node, ast.Expr) and not is_docstring_stmt(node): _append_issue(issues, _multiline_expr_issue(ctx, node.value, split_ranges))
        for kind,owner,suite in _suite_items(node): _append_issue(issues, _suite_issue(ctx, kind, owner, suite))
    return issues

def _fix_source_once(source: str, path: str, selected: set[str], notebook=False) -> str:
    "Apply one conservative fix pass."
    check_unused = _rule_enabled("unused-import", selected)
    issues = _cell_issues(source, path, check_unused) if notebook else source_issues(source, path, check_unused)
    edits = [issue.edit for issue in issues if issue.edit and _rule_enabled(issue.rule, selected)]
    return _apply_edits(source, edits)

def fix_source(source: str, path: str, selected: set[str], notebook=False) -> tuple[str, int]:
    "Fix source, returning new source and number of passes that changed it."
    changes = 0
    for _i in range(8):
        fixed = _fix_source_once(source, path, selected, notebook)
        if fixed == source: break
        source, changes = fixed, changes + 1
    return source, changes

def check_source(source: str, path: str, check_unused: bool=True) -> list[tuple]:
    "Check source code string for style violations."
    return [issue.violation() for issue in source_issues(source, path, check_unused=check_unused)]

def _is_generated(source: str) -> bool:
    "nbdev writes this header into every exported module, after the module docstring when there is one. The notebook is the source to check."
    return any(line.startswith("# AUTOGENERATED! DO NOT EDIT!") for line in source.splitlines())

def check_file(path: str) -> list[tuple]:
    "Check Python file for style violations. nbdev-generated modules are skipped."
    with open(path, encoding="utf-8") as f: source = f.read()
    return [] if _is_generated(source) else check_source(source, path)

def fix_file(path: str, selected: set[str]) -> bool:
    "Fix Python file in place. nbdev-generated modules are skipped."
    with open(path, encoding="utf-8") as f: source = f.read()
    if _is_generated(source): return False
    fixed, changes = fix_source(source, path, selected)
    if not changes: return False
    with open(path, "w", encoding="utf-8") as f: f.write(fixed)
    return True

def _cell_source(cell) -> str:
    source = cell.get("source", [])
    return source if isinstance(source, str) else "".join(source)


def _neutralize_ipython(lines: list[str]) -> list[str]:
    "Mask IPython syntax with equal-length Python placeholders, retaining source positions."
    from IPython.core.inputtransformer2 import TransformerManager, TokenTransformBase, make_tokens_by_line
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

def _cell_issues(source, path, check_unused=False):
    "Check Python around magics; never propose an edit spanning a command."
    if source.lstrip().startswith("%%"): return []
    original = source.splitlines(True)
    masked = _neutralize_ipython(source.splitlines())
    offsets = _line_offsets(source)
    protected = {i for i, (a, b) in enumerate(zip(original, masked)) if a.rstrip("\r\n") != b}
    parsed = "".join(b + a[len(a.rstrip("\r\n")):] for a, b in zip(original, masked))
    issues = source_issues(parsed, path, check_unused)
    def touches_command(issue):
        for i in protected:
            if issue.lineno - 1 <= i < issue.lineno - 1 + max(1, len(issue.lines)): return True
            if issue.edit and issue.edit[0] < offsets[i] + len(original[i]) and issue.edit[1] > offsets[i]: return True
        return False
    return [issue for issue in issues if not touches_command(issue)]

def _notebook_cells(nb, path: str) -> list[dict]:
    "Notebook code cell metadata."
    cells = []
    for cell in nb.get("cells", []):
        if cell.get("cell_type") != "code": continue
        source = _cell_source(cell)
        if not source.strip(): continue
        if source.lstrip().startswith("%%"): continue  # cell magic: the whole cell is non-Python
        cell_id = cell.get("id", "unknown")
        d = mk_cell(source, metadata=cell.get("metadata", {})).directives
        lines = _neutralize_ipython(source.splitlines())
        source = "\n".join(lines)
        cells.append(dict(id=cell_id, path=f"{path}:cell[{cell_id}]", source=source, lines=lines, original=_cell_source(cell),
            export=bool(NB_EXPORT_KEYS & d.keys()), skip=should_skip_file(lines) or "nbdev_export()" in source,
            mix_exempt=bool(NB_MIX_EXEMPT_KEYS & d.keys()) or d.get("eval", "").lower() == "false"))
    return cells

def _combine_notebook_cells(cells: list[dict]) -> tuple[str, dict]:
    "Combine notebook cell sources and map line numbers back to cells."
    combined, line_map = [], {}
    for i, cell in enumerate(cells):
        for lineno, line in enumerate(cell["lines"], start=1):
            line_map[len(combined) + 1] = (cell, lineno)
            combined.append(line)
        if i != len(cells) - 1: combined.append("")
    return "\n".join(combined), line_map

def _notebook_node_location(node, line_map: dict) -> tuple[str, int, list]:
    "Map a combined-source node back to its notebook cell."
    cell, lineno = line_map[node.lineno]
    end = lineno + getattr(node, "end_lineno", node.lineno) - node.lineno
    return cell["path"], lineno, cell["lines"][lineno - 1:end]

def _first_non_export_import_cell_id(cells: list[dict]) -> str | None:
    "First non-exported cell with top-level import/from statements."
    for cell in cells:
        try: tree = ast.parse(cell["source"], filename=cell["path"])
        except SyntaxError: continue
        if any(isinstance(node, (ast.Import, ast.ImportFrom)) for node in tree.body): return cell["id"]
    return None

def _check_notebook_unused_imports(cells: list[dict], path: str, violations: list[tuple]):
    "Check unused imports across exported notebook cells; a skipped cell still counts as a user of imports but gets no issues of its own."
    export_cells = [cell for cell in cells if cell["export"]]
    if not export_cells: return
    export_source, line_map = _combine_notebook_cells(export_cells)
    export_lines = export_source.splitlines()
    try: export_tree = ast.parse(export_source, filename=path)
    except SyntaxError: return
    suppressed = suppressed_lines(export_lines) | {n for n,(cell,_) in line_map.items() if cell["skip"]}
    non_export_cells = [cell for cell in cells if not cell["export"]]
    non_export_used = set()
    target_cell_id = _first_non_export_import_cell_id(non_export_cells)
    if non_export_cells:
        non_export_source, _ = _combine_notebook_cells(non_export_cells)
        try: non_export_tree = ast.parse(non_export_source, filename=path)
        except SyntaxError: non_export_tree = None
        if non_export_tree is not None: non_export_used = free_load_names(non_export_source, non_export_tree, path)
    move_hint = "move imports used only in non-exported cells into a non-exported imports cell"
    if target_cell_id: move_hint = f"move imports used only in non-exported cells to cell {target_cell_id}"
    for node,unused,kind in unused_import_items(export_source, export_tree, path):
        if node.lineno in suppressed: continue
        cell_path, lineno, node_src = _notebook_node_location(node, line_map)
        moved = [name for name in unused if kind == "module" and name in non_export_used]
        dead = [name for name in unused if name not in moved]
        if moved:
            msg = with_hint(f"exported-cell import only used in non-exported cells: {', '.join(moved)}", move_hint)
            violations.append((cell_path, lineno, "exported-import-nonexport", msg, node_src))
        if dead:
            msg = with_hint(f"unused import: {', '.join(dead)}", UNUSED_IMPORT_HINT)
            violations.append((cell_path, lineno, "unused-import", msg, node_src))

def _check_notebook_mixed_imports(cells: list[dict], violations: list[tuple]):
    "Flag non-exported cells mixing top-level imports with other code (nbdev's mixed imports+computations warning)."
    for cell in cells:
        if cell["skip"] or cell["mix_exempt"]: continue
        try: tree = ast.parse(cell["source"], filename=cell["path"])
        except SyntaxError: continue
        imports = [node for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom))]
        if not imports or not any(isinstance(node, (ast.Expr, ast.Assign)) for node in tree.body): continue
        lineno = imports[0].lineno
        if lineno in suppressed_lines(cell["lines"]): continue
        msg = with_hint("cell mixes imports and other code", "put imports in their own cell")
        violations.append((cell["path"], lineno, "mixed-imports", msg, [cell["lines"][lineno - 1]]))

def _docment_lines(tree) -> set[int]:
    "Lines whose trailing comments are docments: def headers and annotated assignments."
    lines = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)): lines.update(range(node.lineno, node.body[0].lineno))
        elif isinstance(node, ast.AnnAssign): lines.update(range(node.lineno, node.end_lineno + 1))
    return lines

def _cell_comment_lineno(source: str, tree) -> int | None:
    "First line with a comment that is not a directive, pragma, or docment."
    try: tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (tokenize.TokenError, SyntaxError): return None
    docments = _docment_lines(tree) if tree else set()
    for tok in tokens:
        if tok.type != tokenize.COMMENT or tok.string.startswith("#|") or "chkstyle:" in tok.string: continue
        if tok.start[0] not in docments: return tok.start[0]
    return None

def _narrative_cells(nb, path: str) -> tuple[list[dict], bool]:
    "All notebook cells in document order, with the metadata the narrative rules need."
    cells, has_exp = [], False
    for cell in nb.get("cells", []):
        source, typ = _cell_source(cell), cell.get("cell_type")
        if typ == "markdown" and source.strip():
            cells.append(dict(typ="md"))
            continue
        if typ != "code": continue
        d = mk_cell(source, metadata=cell.get("metadata", {})).directives
        lines = source.splitlines()
        n = sum(1 for l in lines if l.strip() and not l.lstrip().startswith("#|"))
        has_exp = has_exp or "default_exp" in d
        if not n: continue
        tree = None
        if not source.lstrip().startswith("%%"):
            neut = "\n".join(_neutralize_ipython(lines))
            try: tree = ast.parse(neut)
            except SyntaxError: pass
            if tree: n = sum(1 for t in tokenize.generate_tokens(io.StringIO(neut).readline) if t.type == tokenize.NEWLINE)
        cells.append(dict(typ="code", path=f"{path}:cell[{cell.get('id', 'unknown')}]", source=source, lines=lines, n=n,
            tree=tree, export=bool(NB_EXPORT_KEYS & d.keys()), hide="hide" in d,
            skip=should_skip_file(lines) or "nbdev_export()" in source))
    return cells, has_exp

def _first_code_lineno(cell: dict) -> int:
    "1-based first non-blank, non-directive line of a cell."
    return next(i for i, l in enumerate(cell["lines"], 1) if l.strip() and not l.lstrip().startswith("#|"))

def _narr_issue(cell: dict, lineno: int, rule: str, msg: str, hint: str, violations: list):
    if lineno in suppressed_lines(cell["lines"]): return
    violations.append((cell["path"], lineno, rule, with_hint(msg, hint), [cell["lines"][lineno - 1]]))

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

def _check_notebook_narrative(nb, path: str, violations: list):
    "Narrative rules for nbdev docs notebooks: keep cells small and interleave markdown prose with the code."
    cells, has_exp = _narrative_cells(nb, path)
    if not (os.path.basename(path) == "index.ipynb" or has_exp): return
    cells = [c for c in cells if c["typ"] == "md" or not (c["skip"] or c["hide"])]
    score = ex_run = 0
    markdown = False
    for c in cells:
        if c["typ"] == "md":
            ex_run, markdown = 0, True
            continue
        body = c["tree"].body if c["tree"] else []
        n = _statement_score(c["tree"]) if c["tree"] else c["n"]
        defs = [node for node in body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
        if len(defs) > MAX_CELL_DEFS:
            _narr_issue(c, defs[MAX_CELL_DEFS].lineno, "too-many-defs",
                f"cell has {len(defs)} top-level definitions", "give each idea its own cell", violations)
        if c["export"]:
            prev, score, ex_run = score, score + n, 0
            if n: markdown = False
            if c["n"] > MAX_EXPORT_CELL_LINES:
                _narr_issue(c, _first_code_lineno(c), "long-exported-cell", f"exported cell has {c['n']} code lines",
                    "split it, e.g. adding methods with @patch", violations)
            if prev <= MAX_IMPLEMENTATION_SCORE < score:
                _narr_issue(c, _first_code_lineno(c), "long-implementation-run",
                    f"exported statement score {score} since the last markdown/lesson pair (limit {MAX_IMPLEMENTATION_SCORE})",
                    "review the amount of implementation between lessons, not individual cell boundaries", violations)
        else:
            if n and markdown: score, markdown = 0, False
            if c["n"] > MAX_EXAMPLE_CELL_LINES:
                _narr_issue(c, _first_code_lineno(c), "long-example-cell", f"example cell has {c['n']} code lines",
                    "split it and show the intermediate results", violations)
            lineno = _cell_comment_lineno(c["source"], c["tree"])
            if lineno:
                _narr_issue(c, lineno, "comment-in-example", "comment in example cell",
                    "grow it into a markdown cell, splitting the cell if needed", violations)
            if any(isinstance(node, (ast.Import, ast.ImportFrom)) for node in body): continue
            ex_run += 1
            if ex_run == MAX_EXAMPLE_RUN + 1:
                _narr_issue(c, _first_code_lineno(c), "example-run",
                    f"more than {MAX_EXAMPLE_RUN} example cells in a row", "introduce what the examples show in markdown", violations)

def check_notebook(path: str) -> list[tuple]:
    "Check Jupyter notebook for style violations."
    with open(path, encoding="utf-8") as f: nb = json.load(f)
    cells = _notebook_cells(nb, path)
    violations = [issue.violation() for cell in cells if not cell["skip"] for issue in _cell_issues(cell["original"], cell["path"])]
    _check_notebook_unused_imports(cells, path, violations)
    _check_notebook_mixed_imports(cells, violations)
    _check_notebook_narrative(nb, path, violations)
    return violations

def fix_notebook(path: str, selected: set[str]) -> bool:
    "Fix notebook code cells in place."
    with open(path, encoding="utf-8") as f: nb = json.load(f)
    changed = False
    for cell in nb.get("cells", []):
        if cell.get("cell_type") != "code": continue
        source = _cell_source(cell)
        fixed, changes = fix_source(source, f"{path}:cell[{cell.get('id', 'unknown')}]", selected - {"unused-import"}, notebook=True)
        if not changes: continue
        cell["source"] = fixed if isinstance(cell.get("source", []), str) else fixed.splitlines(True)
        changed = True
    if not changed: return False
    with open(path, "w", encoding="utf-8") as f: json.dump(nb, f, ensure_ascii=False, indent=1)
    with open(path, "a", encoding="utf-8") as f: f.write("\n")
    return True

def check_path(path: str) -> list[tuple]:
    "Check a single file (py or ipynb) for style violations."
    return check_notebook(path) if path.endswith(".ipynb") else check_file(path)

def fix_path(path: str, selected: set[str]) -> bool:
    "Fix a single file."
    return fix_notebook(path, selected) if path.endswith(".ipynb") else fix_file(path, selected)

def _find_cfg_root(path: str) -> str | None:
    "Find nearest ancestor with pyproject.toml."
    cur = os.path.abspath(path)
    if os.path.isfile(cur): cur = os.path.dirname(cur)
    while True:
        if os.path.exists(os.path.join(cur, "pyproject.toml")): return cur
        parent = os.path.dirname(cur)
        if parent == cur: return None
        cur = parent

def _cfg_root(paths: list[str]) -> str:
    if len(paths) != 1: return "."
    return _find_cfg_root(paths[0]) or (paths[0] if os.path.isdir(paths[0]) else ".")

def _cfg_skip_paths(cfg: dict) -> list[str]: return cfg.get("skip_paths") or cfg.get("skip-paths") or []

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
    rules = _rule_set(cli_rules) or _rule_set(cfg.get("fix")) or {ALL_RULES}
    return SUPPORTED_FIX_RULES if ALL_RULES in rules else rules & SUPPORTED_FIX_RULES

_HELP_EPILOG = r'''config (pyproject.toml):
  [tool.chkstyle] accepts skip_paths, skip-path-re, ignore, fix, and nb-narrative, with the same
  meanings as the flags above. $XDG_CONFIG_HOME/chkstyle/config.toml (~/.config by default) holds
  the same keys at top level for every project; a project's lists add to it, and its other keys win.
  CLI skip flags override config; --ignore adds to it.
  Use --show-rule to see each violation's rule id (what ignore, fix, and --fix-rule take).

skip pragmas (comments in the code being checked):
  x = 1  # chkstyle: ignore           ignore this line (or put the pragma alone on the line above)
  x = f(a,  # chkstyle: ignore-node   ignore the whole statement starting on this line
  # chkstyle: off                     ignore until "# chkstyle: on"
  # chkstyle: skip                    skip the whole file - or notebook cell (must be in its first 5 lines)

notebooks:
  .ipynb files are checked automatically; violations show cell id and in-cell line
  number. Cells calling nbdev_export() are skipped, as are cells with a skip pragma:
  it applies per cell, and works even on a cell that cannot parse, unlike the
  other pragmas, which need parsed source.
  Narrative rules (nbdev notebooks with a `default_exp` cell, and index.ipynb) check
  that markdown prose accompanies the code; nb-narrative = false in config disables them all.

Exit status is 1 when violations are found. Full rule list with examples: README.md.
'''


def main(argv: list[str]) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="Check Python files and Jupyter notebooks for style violations",
        epilog=_HELP_EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="*", default=["."], help="Files and/or directories to check")
    parser.add_argument("--skip-path", action="append", default=None, help="Path to skip (repeatable)")
    parser.add_argument("--skip-path-re", help="Regex to skip normalized paths (uses Python re.match)")
    parser.add_argument("--ignore", action="append", default=None, help="Rule id to ignore (repeatable or comma-separated)")
    parser.add_argument("--fix", action="store_true", help="Fix files in place before checking")
    parser.add_argument("--fix-rule", action="append", default=None, help="Rule id to fix (repeatable or comma-separated)")
    parser.add_argument("--show-rule", action="store_true", help="Show rule ids in violation output")
    args = parser.parse_args(argv[1:])
    cfg = load_config(_cfg_root(args.paths))
    if cfg.get("disabled"): return 0
    skip_pattern = args.skip_path_re or cfg.get("skip-path-re")
    skip_path_re = re.compile(skip_pattern) if skip_pattern else None
    skip_paths = args.skip_path if args.skip_path is not None else _cfg_skip_paths(cfg)
    ignored = _rule_set(cfg.get("ignore"), args.ignore)
    if not cfg.get("nb-narrative", cfg.get("nb_narrative", True)): ignored |= NB_NARRATIVE_RULES
    fix_rules = _fix_rule_set(args.fix, args.fix_rule, cfg)
    all_violations = []
    targets = (path for root in args.paths
        for path in ([root] if os.path.isfile(root) else iter_py_files(root, skip_path_re, skip_paths)))
    for path in dict.fromkeys(targets):
        if fix_rules: fix_path(path, fix_rules)
        all_violations += check_path(path)
    all_violations = filter_violations(all_violations, ignored)
    for path, lineno, rule, msg, lines in sorted(all_violations, key=lambda v: v[:4]):
        print(f"# {path}:{lineno}: [{rule}] {msg}" if args.show_rule else f"# {path}:{lineno}: {msg}")
        for line in lines: print(line)
    print(f"found {len(all_violations)} potential violation(s)")
    if all_violations:
        print("Style guidance: fix violations in the spirit of the fast.ai style guide.")
        print("Aim for code that is elegant, readable, and concise, not merely checker-compliant.")
        print("Never apply a change that satisfies chkstyle but makes the code less clear.")
    return 1 if all_violations else 0

def cli(): raise SystemExit(main(sys.argv))

if __name__ == "__main__": cli()
