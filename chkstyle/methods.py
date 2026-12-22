"Function metrics from Python syntax. ABC and Halstead use the function body, excluding its docstring and nested definitions."
import ast, math
from collections import Counter, defaultdict
from fastcore.pyparse import decor_id, patch_targets
from .core import _is_docstring_stmt, _local_nodes

_FUNCTIONS = ast.FunctionDef, ast.AsyncFunctionDef
_BLOCKS = ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try, ast.TryStar, ast.Match
_ASSIGNMENTS = ast.Assign, ast.AugAssign, ast.AnnAssign, ast.NamedExpr

def receiver(fn):
    "First positional parameter of an instance or class method, if any."
    args = fn.args.posonlyargs + fn.args.args
    if args and 'staticmethod' not in map(decor_id, fn.decorator_list): return args[0].arg

def _signature(fn, owner, row, emit):
    args = fn.args
    pos = (args.posonlyargs + args.args)[int(owner is not None):]
    required = max(0, len(pos) - len(args.defaults)) + args.kw_defaults.count(None)
    row.update(parameters=len(pos)+len(args.kwonlyargs), positional=len(pos), required=required)
    if len(pos)>5 and 'call_parse' not in map(decor_id, fn.decorator_list):
        emit('long-parameter-list', f'{fn.name} takes {len(pos)} positional parameters. Which arguments belong together?', fn, *pos)
    return {a.arg for a in pos + args.kwonlyargs}

def _attributes(nodes, fn, owner, params, row, emit):
    called = {n.func for n in nodes if isinstance(n, ast.Call)}
    attrs = defaultdict(dict)
    for node in nodes:
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            name = node.value.id
            if name==owner or (name in params and node not in called): attrs[name].setdefault(node.attr, node)
    own = len(attrs.pop(owner, {}))
    name = max(attrs, key=lambda k: len(attrs[k]), default=None)
    foreign = attrs.get(name, {})
    row.update(own_attrs=own, foreign_attrs=sum(map(len, attrs.values())), max_foreign_attrs=len(foreign))
    if owner is not None and len(foreign)>=5 and len(foreign)>2*own:
        msg = f'{fn.name} uses {len(foreign)} attributes of {name}. Could {name} supply this operation?'
        emit('feature-envy', msg, fn, *foreign.values())

def _nesting(body, path=()):
    "Return one deepest chain of compound statements. An elif is a sibling decision."
    deepest = path
    for node in body:
        if not isinstance(node, (*_BLOCKS, ast.ExceptHandler, ast.match_case)): continue
        parents = path
        if isinstance(node, ast.If) and path and isinstance(path[-1], ast.If) and node.col_offset==path[-1].col_offset:
            parents = path[:-1]
        if isinstance(node, _BLOCKS): parents = (*parents, node)
        chain = _nesting(ast.iter_child_nodes(node), parents)
        if len(chain)>len(deepest): deepest = chain
    return deepest

def _operations(nodes, row):
    "Count explicit AST operators, statements, calls and lookups. Operands are names, attribute names and literals."
    ops, values = Counter(), Counter()
    for node in nodes:
        if isinstance(node, ast.Name): values[node.id] += 1
        elif isinstance(node, ast.Constant): values[repr(node.value)] += 1
        elif isinstance(node, ast.Attribute):
            ops[ast.Attribute] += 1
            values[node.attr] += 1
        elif isinstance(node, ast.BoolOp): ops[type(node.op)] += len(node.values)-1
        elif not isinstance(node, ast.Expr) and isinstance(node, (ast.stmt, ast.operator, ast.unaryop, ast.cmpop,
                ast.Call, ast.Subscript, ast.NamedExpr, ast.IfExp, ast.Await)):
            ops[type(node)] += 1
    a = sum(ops[k] for k in _ASSIGNMENTS)
    b = ops[ast.Call]
    c = sum(n for k,n in ops.items() if issubclass(k, (ast.cmpop, ast.boolop, ast.Not)))
    row.update(assignments=a, calls=b, conditions=c, abc=math.hypot(a,b,c), returns=ops[ast.Return])
    vocabulary, length = len(ops)+len(values), ops.total()+values.total()
    volume = length * math.log2(max(1, vocabulary))
    difficulty = len(ops)/2 * values.total()/len(values) if values else 0
    row.update(distinct_operators=len(ops), distinct_operands=len(values), operators=ops.total(), operands=values.total(),
        vocabulary=vocabulary, length=length, volume=volume, difficulty=difficulty, effort=difficulty*volume, estimated_bugs=volume/3000)

def _module_stmts(nodes):
    for n in nodes:
        yield n
        if isinstance(n, (*_BLOCKS, ast.ExceptHandler, ast.match_case)): yield from _module_stmts(ast.iter_child_nodes(n))

def _bound_pairs(target, value):
    if isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, (ast.Tuple, ast.List)) and len(target.elts)==len(value.elts):
        for t,v in zip(target.elts, value.elts): yield from _bound_pairs(t, v)
    else: yield target, value

def _bound_names(node):
    if isinstance(node, ast.Name): yield node.id
    elif isinstance(node, ast.Call):
        kind = decor_id(node.func)
        if kind=='classmethod' and node.args: args = (node.args[0],)
        elif kind=='property': args = (*node.args[:3], *(k.value for k in node.keywords if k.arg in ('fget','fset','fdel')))
        else: return
        for a in args:
            if isinstance(a, ast.Name): yield a.id

def _attached_methods(tree):
    "Module-scope functions bound onto a local class via attribute or `property(...)` assignment."
    stmts = list(_module_stmts(tree.body))
    classes = {n.name for n in stmts if isinstance(n, ast.ClassDef)}
    funcs = {n.name:n for n in stmts if isinstance(n, _FUNCTIONS)}
    if not classes or not funcs: return set()
    pairs = (p for n in stmts if isinstance(n, ast.Assign) for t in n.targets for p in _bound_pairs(t, n.value))
    return {funcs[nm] for t,v in pairs
        if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id in classes
        for nm in _bound_names(v) if nm in funcs}

def analyze(tree, rows, emit):
    bodies, signatures = {}, {}
    methods = {m for cls in rows if isinstance(cls, ast.ClassDef) for m in cls.body if isinstance(m, _FUNCTIONS)} | _attached_methods(tree)
    for fn,row in rows.items():
        if isinstance(fn, ast.Module): continue
        row['is_method'] = fn in methods or bool(patch_targets(fn))
        if not isinstance(fn, _FUNCTIONS): continue
        owner = receiver(fn) if row['is_method'] else None
        params = _signature(fn, owner, row, emit)
        body = fn.body[1:] if _is_docstring_stmt(fn.body[0]) else fn.body
        nodes = list(_local_nodes(body))
        bodies[fn], signatures[fn] = nodes, params
        _attributes(nodes, fn, owner, params, row, emit)
        _operations(nodes, row)
        path = _nesting(body)
        stmts = [n for n in nodes if isinstance(n, ast.stmt)]
        row.update(lines=fn.end_lineno-fn.lineno+1, statements=len(stmts), nesting=len(path))
        if len(path)>4: emit('deep-nesting', f'{fn.name} nests {len(path)} blocks. Can a guard flatten the inner work?', fn, *path)
        if len(stmts)>50: emit('long-function', f'{fn.name} has {len(stmts)} statements. Are there distinct tasks here?', fn, *body)
    return bodies, signatures
