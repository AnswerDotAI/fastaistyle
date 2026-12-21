"Class metrics for methods defined in a class body or patched onto a local class."

import ast
from collections import defaultdict
from itertools import combinations
from math import comb
from fastcore.pyparse import decor_id, patch_targets
from .core import _all_args, _is_docstring_stmt, _local_nodes
from .methods import receiver
from .dependencies import _reachable

def _abstract(cls, methods):
    bases = (b.value if isinstance(b, ast.Subscript) else b for b in cls.bases)
    return (any(decor_id(b) in ('ABC','Protocol') for b in bases)
        or any(k.arg=='metaclass' and decor_id(k.value)=='ABCMeta' for k in cls.keywords)
        or any(decor_id(d)=='abstractmethod' for m in methods for d in m.decorator_list))

def _coupling(cls, methods):
    "Count distinct class-like names used in annotations, bases and expressions, without inferring runtime types."
    roots = [*cls.bases, *cls.body]
    for m in methods: roots.extend(ast.iter_child_nodes(m))
    names = {decor_id(n) for n in _local_nodes(roots) if isinstance(n, (ast.Name, ast.Attribute)) and isinstance(n.ctx, ast.Load)}
    return sum(name[:1].isupper() and not name.isupper() and name!=cls.name for name in names)

def _own(obj, name):
    return isinstance(obj, ast.Attribute) and isinstance(obj.value, ast.Name) and obj.value.id==name

def _accessor(method, name):
    body = method.body[1:] if _is_docstring_stmt(method.body[0]) else method.body
    match body:
        case [ast.Return(value=value)]: return _own(value, name)
        case [ast.Assign(targets=[target], value=ast.Name(id=arg))]:
            return _own(target, name) and any(p.arg==arg for p in _all_args(method.args))
    return False

_binary = {ast.Add:'add', ast.Sub:'sub', ast.Mult:'mul', ast.MatMult:'matmul', ast.Div:'truediv', ast.FloorDiv:'floordiv',
    ast.Mod:'mod', ast.Pow:'pow', ast.LShift:'lshift', ast.RShift:'rshift', ast.BitOr:'or', ast.BitXor:'xor', ast.BitAnd:'and'}
_unary = {ast.UAdd:'pos', ast.USub:'neg', ast.Invert:'invert', ast.Not:'bool'}
_compare = {ast.Eq:('eq','eq'), ast.NotEq:('ne','ne'), ast.Lt:('lt','gt'), ast.LtE:('le','ge'),
    ast.Gt:('gt','lt'), ast.GtE:('ge','le'), ast.In:(None,'contains'), ast.NotIn:(None,'contains')}
_builtin = {n:n for n in 'len iter next aiter anext str repr int float complex bool bytes abs round reversed hash format'.split()}
_builtin.update(dict.fromkeys('list tuple dict set frozenset all any sorted sum enumerate'.split(), 'iter'))

def _protocols(node):
    "Operands and the special methods their syntax can invoke."
    match node:
        case ast.Subscript(value=obj, ctx=ctx):
            yield obj, {ast.Load:'getitem', ast.Store:'setitem', ast.Del:'delitem'}[type(ctx)]
        case ast.For(iter=obj) | ast.comprehension(iter=obj):
            yield obj, 'aiter' if getattr(node, 'is_async', False) else 'iter'
        case ast.AsyncFor(iter=obj): yield obj, 'aiter'
        case ast.Call(func=fn, args=args):
            yield fn, 'call'
            if isinstance(fn, ast.Name) and args and fn.id in _builtin: yield args[0], _builtin[fn.id]
        case ast.BinOp(left=a, op=op, right=b):
            yield a, _binary[type(op)]
            yield b, 'r'+_binary[type(op)]
        case ast.AugAssign(target=obj, op=op):
            yield obj, 'i'+_binary[type(op)]
            if isinstance(obj, ast.Subscript): yield obj.value, 'getitem'
        case ast.UnaryOp(op=op, operand=obj): yield obj, _unary[type(op)]
        case ast.Compare(left=a, ops=ops, comparators=others):
            for op,b in zip(ops, others):
                if pair := _compare.get(type(op)):
                    if pair[0]: yield a, pair[0]
                    yield b, pair[1]
                a = b

def _implicit_refs(nodes, name):
    return {f'__{op}__' for n in nodes for obj,op in _protocols(n) if isinstance(obj, ast.Name) and obj.id==name}

def _patch_flag(d, *flags):
    return isinstance(d, ast.Call) and decor_id(d) in ('patch', 'patch_to') and any(
        k.arg in flags and isinstance(k.value, ast.Constant) and k.value.value is True for k in d.keywords)

def _class_method(d): return decor_id(d)=='classmethod' or _patch_flag(d, 'cls_method')

def _is_prop(m):
    return any(decor_id(d)=='property' or _patch_flag(d, 'as_prop', 'set_prop')
        or (isinstance(d, ast.Attribute) and d.attr in ('getter', 'setter', 'deleter')) for d in m.decorator_list)

def _member_key(m): return m.name if _is_prop(m) else m

def _cohesion(uses, fields):
    "TCC is the fraction of direct edges; LCOM4 is the number of connected groups."
    neighbors = {m:set() for m in uses}
    shared = 0
    for a,b in combinations(uses, 2):
        if _member_key(a)==_member_key(b) or a.name in uses[b] or b.name in uses[a] or not uses[a].isdisjoint(uses[b]):
            neighbors[a].add(b)
            neighbors[b].add(a)
            shared += 1
    groups = []
    while neighbors:
        group = _reachable(neighbors, next(iter(neighbors)))
        for m in group: del neighbors[m]
        groups.append(group)
    stateful = [g for g in groups if len({_member_key(m) for m in g})>1 and any(uses[m] & fields for m in g)]
    pairs = comb(len(uses), 2)
    if not pairs: return groups, stateful, 1., 0.
    # Disconnected groups can't share fields. Missing field access isn't evidence of separate state.
    separated = sum(len(a)*len(b) for a,b in combinations(stateful, 2))
    return groups, stateful, shared/pairs, separated/pairs

def _measure(cls, methods, rows, emit):
    names = {m.name for m in methods}
    fields = {s.target.id for s in cls.body if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name)}
    uses, accessors = {}, set()
    for m in methods:
        name = receiver(m)
        if not name or any(map(_class_method, m.decorator_list)): continue
        nodes = list(_local_nodes(m.body))
        called = {n.func for n in nodes if isinstance(n, ast.Call)}
        refs = {n.attr for n in nodes if _own(n, name)}
        fields.update({n.attr for n in nodes if _own(n, name) and n not in called} - names)
        if m.name in ('__init__','__new__'): continue
        uses[m] = refs.union(_implicit_refs(nodes, name))
        if _accessor(m, name): accessors.add(m)
    groups,stateful,tcc,separation = _cohesion(uses, fields)
    connected = [g for g in groups if len({_member_key(m) for m in g})>1]
    weights = {m:1+rows[m]['complexity'] for m in methods}
    wmc = sum(weights.values())
    behavior = sum(weights[m] for m in uses.keys() - accessors)
    by_key = defaultdict(list)
    for m in uses: by_key[_member_key(m)].append(m)
    acc = [ms for ms in by_key.values() if all(m in accessors for m in ms)]
    atfd = sum(rows[m]['foreign_attrs'] for m in methods)
    rows[cls].update(methods=len(methods), fields=len(fields), accessors=len(acc), instance_methods=len(uses),
        abstract=int(_abstract(cls, methods)), cbo=_coupling(cls, methods), lcom4=len(groups), method_groups=len(connected), tcc=tcc, wmc=wmc,
        behavioral_wmc=behavior, atfd=atfd, split_score=separation)
    if len(stateful)>1:
        names = ' | '.join(', '.join(sorted({m.name for m in group})) for group in stateful)
        emit('disconnected-methods', f"{cls.name} has independent method groups: {names}. Are these separate responsibilities?",
            cls, *sorted(set.union(*stateful), key=lambda m:m.lineno))
    if wmc>=47 and tcc<.33 and atfd>5:
        emit('god-class', f'{cls.name}: method weight {wmc}, cohesion {tcc:.2f}, {atfd} foreign attributes. Which work belongs elsewhere?', cls, *methods)
    if len(acc)>=2 and 3*len(acc)>2*len(by_key) and behavior<=3:
        emit('data-class', f'{cls.name}: {len(acc)}/{len(by_key)} methods just access fields. Do callers repeat operations on them?',
            cls, *(m for ms in acc for m in ms))

def analyze(tree, rows, emit):
    patches = defaultdict(list)
    for fn in tree.body:
        if fn not in rows: continue
        for target in patch_targets(fn): patches[target].append(fn)
    for cls in rows:
        if not isinstance(cls, ast.ClassDef): continue
        methods = [m for m in cls.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m in rows]
        if cls in tree.body: methods.extend(patches[cls.name])
        _measure(cls, methods, rows, emit)
