"Design questions that need both the definition and other sites in its module."

import ast
from collections import Counter, defaultdict
from itertools import combinations
from pathlib import Path
from functools import cache

from fastcore.pyparse import decor_id, patch_targets

from .core import _is_docstring_stmt, _local_nodes
from .methods import _attached_methods

_funcs = ast.FunctionDef, ast.AsyncFunctionDef
_scopes = *_funcs, ast.ClassDef, ast.Lambda
_PROTO_DUNDERS = set('''__exit__ __aexit__ __get__ __set__ __delete__ __set_name__ __deepcopy__ __reduce_ex__
__init_subclass__ __format__ __round__ __rich_console__ __from_request__ _repr_pretty_ _repr_mimebundle_'''.split())
_SKIP_DECS = set('''abstractmethod overload call_parse dispatch typedispatch singledispatch singledispatchmethod
rt ar route get post put delete line_magic cell_magic line_cell_magic register_line_magic register_cell_magic
register_line_cell_magic'''.split())

def _bindings(tree):
    "Count possible competing bindings, even inside nested scopes."
    for n in ast.walk(tree):
        if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load): yield n.id
        elif isinstance(n, ast.arg): yield n.arg
        elif isinstance(n, ast.alias): yield n.asname or n.name.partition('.')[0]
        elif isinstance(n, (*_funcs, ast.ClassDef, ast.ExceptHandler, ast.MatchAs, ast.MatchStar)): yield n.name

def _bind(fn, call):
    "Provided argument nodes by parameter name, or None for unpacking."
    if any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords): return
    pos = fn.args.posonlyargs + fn.args.args
    if len(call.args)>len(pos): return
    return {p.arg:a for p,a in zip(pos, call.args)} | {k.arg:k.value for k in call.keywords}

def _defaults(fn):
    pos = fn.args.posonlyargs + fn.args.args
    d = dict(zip(pos[-len(fn.args.defaults):], fn.args.defaults)) if fn.args.defaults else {}
    return d | {a:v for a,v in zip(fn.args.kwonlyargs, fn.args.kw_defaults) if v is not None}

def _options(fn, body, sites, extra=()):
    "Find unused defaults and constant boolean branches among visible direct calls."
    if not sites or None in sites: return
    defaults = _defaults(fn)
    if None not in extra:
        used = [*sites, *extra]
        unused = [arg for arg in defaults if all(arg.arg in bound for bound in used)]
        if unused:
            msg = f"{fn.name}: {', '.join(a.arg for a in unused)} always supplied by visible callers. Does any other caller rely on a default?"
            yield 'unused-default', msg, unused
    if len(sites)<2: return
    guards = {n.id:cond for cond in body if isinstance(cond, (ast.If, ast.IfExp, ast.While))
        for n in ast.walk(cond.test) if isinstance(n, ast.Name)}
    def boolean(v): return v.value if isinstance(v, ast.Constant) and isinstance(v.value, bool) else None
    for arg,default in defaults.items():
        name = arg.arg
        if name not in guards or boolean(default) is None: continue
        values = {boolean(bound.get(name, default)) for bound in sites}
        if len(values)!=1 or None in values: continue
        msg = f"{fn.name}: all {len(sites)} direct calls use {name}={values.pop()}. Does the other mode have a caller?"
        yield 'constant-option', msg, [guards[name]]

def _walk_bindings(node, scope, seen, seq):
    if node is None or isinstance(node, _scopes): return
    match node:
        case ast.Name(ctx=ast.Load()): seen[node] = (node.id, scope.get(node.id, 0))
        case ast.Name(ctx=ast.Store()):
            seq[node.id] += 1
            scope[node.id] = seq[node.id]
        case ast.ListComp() | ast.SetComp() | ast.DictComp() | ast.GeneratorExp():
            sub = scope.copy()
            for g in node.generators:
                for child in (g.iter, g.target, *g.ifs): _walk_bindings(child, sub, seen, seq)
            for child in ((node.key, node.value) if isinstance(node, ast.DictComp) else (node.elt,)): _walk_bindings(child, sub, seen, seq)
        case ast.Assign() | ast.AugAssign() | ast.NamedExpr():
            _walk_bindings(node.value, scope, seen, seq)
            for target in (node.targets if isinstance(node, ast.Assign) else (node.target,)): _walk_bindings(target, scope, seen, seq)
        case ast.For() | ast.AsyncFor():
            for child in (node.iter, node.target, *node.body, *node.orelse): _walk_bindings(child, scope, seen, seq)
        case _:
            for child in ast.iter_child_nodes(node): _walk_bindings(child, scope, seen, seq)

def _local_bindings(fn):
    "Map each local Name load to `(name, version)`, separating rebindings and comprehensions."
    seen, seq, env = {}, Counter(), {}
    for stmt in fn.body: _walk_bindings(stmt, env, seen, seq)
    return seen

def _call_env(bound, defaults, resolve, strict=True):
    "Map arguments and omitted defaults to tracked caller bindings and constants."
    args = {}
    for k,a in bound.items():
        if isinstance(a, ast.Name) and (v := resolve(a)) is not None: args[k] = v
        elif isinstance(a, ast.Constant): args[k] = ('const', ast.unparse(a))
        elif strict: return None
    for k,a in defaults.items():
        if k not in args: args[k] = ('const' if isinstance(a, ast.Constant) else 'default', ast.unparse(a))
    return args if any(v[0]=='var' for v in args.values()) else None

def _descendants(helper, env, edges, info, visited):
    seen = info[helper][0]
    resolve = lambda a: env.get(a.id) if seen.get(a)==(a.id, 0) else None
    for call,(target, bound) in edges[helper].items():
        if not bound or target in visited: continue
        if not (args := _call_env(bound, info[target][1], resolve)): continue
        yield target, frozenset(args.items()), call, (helper,)
        yield from ((t, fa, c, (helper, *ch)) for t,fa,c,ch in _descendants(target, args, edges, info, visited | {target}))

def _redundant(items, fn):
    return any((c1[0] if c1 else None) is not (c2[0] if c2 else None) and (c1[-1] if c1 else fn) is not (c2[-1] if c2 else fn)
        for (_,_,c1),(_,_,c2) in combinations(items, 2))

def _discovery(fn, edges, info, row, emit):
    "Count distinct helpers per binding and flag direct or sibling calls rederiving the same call."
    seen = info[fn][0]
    groups, derived = defaultdict(set), defaultdict(list)
    resolve = lambda a: ('var', seen[a]) if a in seen else None
    for site,(helper, bound) in edges[fn].items():
        if helper is fn or not bound: continue
        for a in bound.values():
            if isinstance(a, ast.Name) and (key := seen.get(a)): groups[key].add(helper)
        if direct := _call_env(bound, info[helper][1], resolve): derived[helper, frozenset(direct.items())].append((site, site, ()))
        if env := _call_env(bound, info[helper][1], resolve, strict=False):
            for target,fargs,inner,chain in _descendants(helper, env, edges, info, frozenset({fn, helper})):
                derived[target, fargs].append((site, inner, chain))
    row['max_argument_helpers'] = max(map(len, groups.values()), default=0)
    for (target, fargs), items in derived.items():
        if not _redundant(items, fn): continue
        row['repeated_discovery'] += 1
        chains = list(dict.fromkeys(' -> '.join(h.name for h in ch) for _,_,ch in items if ch))
        if any(not ch for _,_,ch in items):
            msg = f"{fn.name} and {', '.join(chains)} call {target.name} with the same arguments. Could one pass the result?"
        else:
            vnames = ', '.join(dict.fromkeys(v[1][0] for _,v in sorted(fargs) if v[0]=='var'))
            msg = f"{fn.name} calls {target.name} via {', '.join(chains)} with the same arguments ({vnames}). Could these helpers share derived state?"
        emit('repeated-discovery', msg, fn, *dict.fromkeys(n for s,i,_ in items for n in (s, i)))

def _shared(groups, minimum):
    "Maximal sets of names shared by two or more groups, each keyed to its source sites."
    matches = defaultdict(dict)
    large = ((site,names) for site,names in groups if len(names)>=minimum)
    for (left, a),(right, b) in combinations(large, 2):
        overlap = a & b
        if len(overlap)>=minimum:
            matches[frozenset(overlap)].update({left:None, right:None})
    for names,sites in matches.items():
        if not any(names < larger for larger in matches): yield names,sites

def _clumps(params, edges, rows, emit):
    "Repeated parameter sets shared by two or more functions."
    for names,owners in _shared(params.items(), 4):
        evidence = [call for fn in owners for call,(target,args) in edges[fn].items()
            if target in owners and args and names <= args.keys()]
        for fn in owners: rows[fn]['data_clumps'] += 1
        msg = f"Shared parameters: {', '.join(sorted(names))}. Could @delegates, a shared class, or a single helper avoid repeating them?"
        emit('data-clump', msg, *owners, *evidence)

def _dispatch(node):
    if isinstance(node, ast.Match):
        values = {ast.unparse(p) for case in node.cases for p in ast.walk(case.pattern) if isinstance(p, (ast.MatchValue, ast.MatchSingleton))}
        return node.subject, values
    if not isinstance(node, ast.If): return
    values = set()
    subject = None
    while isinstance(node, ast.If):
        match node.test:
            case ast.Compare(left=lhs, ops=[ast.Eq() | ast.Is()], comparators=[ast.Constant() | ast.Attribute() as val]):
                if subject and ast.dump(subject)!=ast.dump(lhs): break
                subject = lhs
                values.add(ast.unparse(val))
            case _: break
        if len(node.orelse)!=1: break
        node = node.orelse[0]
    if subject: return subject, values

def _dispatches(bodies, rows, emit):
    "Two or more decisions on the same subject handle overlapping sets of values."
    groups = defaultdict(list)
    for fn,body in bodies.items():
        tails = {n.orelse[0] for n in body if isinstance(n, ast.If) and len(n.orelse)==1}
        for node in body:
            if node in tails or not (cases := _dispatch(node)): continue
            subject, values = cases
            if len(values)>=2 and isinstance(subject, (ast.Name, ast.Attribute, ast.Subscript)):
                groups[ast.unparse(subject)].append(((fn,node), values))
    for subject, sites in groups.items():
        for values, shared in _shared(sites, 2):
            for fn in {f for f,n in shared}: rows[fn]['repeated_dispatch'] += 1
            msg = f"Multiple decisions on {subject} handle {', '.join(sorted(values))}. Would a new case require editing each?"
            emit('repeated-dispatch', msg, *(node for fn,node in shared))

def _example_calls(examples, targets):
    "Collect direct call bindings (or None for indirect/unpacked uses) from notebook example cells."
    extra = defaultdict(list)
    for ex in examples:
        bound_names = set(_bindings(ex))
        refs = Counter(n.id for n in ast.walk(ex) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load))
        calls = defaultdict(list)
        for n in ast.walk(ex):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in targets: calls[n.func.id].append(n)
        for name,fn in targets.items():
            if name in bound_names or not refs[name]: continue
            if refs[name]!=len(calls[name]): extra[fn].append(None)
            else: extra[fn].extend(_bind(fn, c) for c in calls[name])
    return extra

def _top_funcs(node, cls=None):
    for child in ast.iter_child_nodes(node):
        if isinstance(child, _funcs): yield child, cls
        elif isinstance(child, ast.ClassDef): yield from _top_funcs(child, child)
        else: yield from _top_funcs(child, cls)

def _static_names(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str): return {x.strip() for x in node.value.split(',') if x.strip()}
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)) and all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.elts):
        return {e.value for e in node.elts}

def _dynamic_reads(body, names):
    "Parameters read via `store_attr`/`locals`/frame calls, or `None` when all count as used."
    used = set()
    for n in _local_nodes(body):
        if not isinstance(n, ast.Call): continue
        nm = decor_id(n.func)
        if nm in ('locals', 'currentframe', '_getframe') or (nm=='vars' and not n.args and not n.keywords): return None
        if nm!='store_attr': continue
        if any(isinstance(a, ast.Starred) for a in n.args) or any(k.arg is None for k in n.keywords): return None
        kw = {k.arg:k.value for k in n.keywords}
        target, but_node = n.args[0] if n.args else kw.get('names'), n.args[2] if len(n.args)>2 else kw.get('but')
        but = set() if but_node is None else _static_names(but_node)
        src = names if target is None or (isinstance(target, ast.Constant) and target.value is None) else _static_names(target)
        if but is None or src is None: return None
        used.update(src - but)
    return used

def _val_refs(tree):
    "Names referenced as values (outside direct calls) in an enclosing or sibling scope."
    called = {n.func for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    def walk(node):
        out = set()
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load) and child not in called: out.add(child.id)
            elif isinstance(child, (*_funcs, ast.Lambda)): out.update(walk(child) - set(_bindings(child)))
            else: out.update(walk(child))
        return out
    return walk(tree)

def _fn_unused(fn, names):
    body = fn.body[1:] if _is_docstring_stmt(fn.body[0]) else fn.body
    if not body: return ()
    if len(body)==1:
        s = body[0]
        if isinstance(s, ast.Pass) or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and s.value.value is ...): return ()
        if isinstance(s, ast.Raise) and s.exc is not None and decor_id(s.exc)=='NotImplementedError': return ()
    defs = [a for a in _defaults(fn) if a.arg in names and not a.arg.startswith('_')]
    if not defs or (dyn := _dynamic_reads(body, names)) is None: return ()
    reads = dyn | {n.id if isinstance(n, ast.Name) else n.target.id for s in body for n in ast.walk(s)
        if (isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load))
        or (isinstance(n, ast.AugAssign) and isinstance(n.target, ast.Name))}
    return [a for a in defs if a.arg not in reads]

def _unused_params(tree, params):
    "Yield `(fn, unused_args)` for unread defaulted parameters on non-stub module functions and methods."
    funcs = [(fn, cls) for fn,cls in _top_funcs(tree) if fn in params]
    attached, vrefs = _attached_methods(tree), _val_refs(tree)
    patched = Counter(fn.name for fn,cls in funcs if cls is None and patch_targets(fn))
    for fn,cls in funcs:
        decs = [decor_id(d) for d in fn.decorator_list]
        if fn.name in _PROTO_DUNDERS or any(d in _SKIP_DECS or (d and d[0].isupper()) for d in decs): continue
        pt = patch_targets(fn) if cls is None else []
        if (pt and patched[fn.name]>=2) or (cls is None and not pt and fn not in attached and fn.name in vrefs): continue
        if unused := _fn_unused(fn, params[fn]): yield fn, unused

def analyze(tree, rows, emit, bodies, params, *, examples=()):
    "Index unambiguous direct calls to module-level functions and compare their uses."
    counts = Counter(_bindings(tree))
    targets = {fn.name:fn for fn in tree.body if fn in bodies and counts[fn.name]==1}
    refs = Counter(n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load))
    extra = _example_calls(examples, targets) if examples else {}
    edges, incoming, callers = defaultdict(dict), defaultdict(dict), defaultdict(set)
    for owner,body in [(tree, _local_nodes(tree.body)), *bodies.items()]:
        for call in body:
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name) or not (fn := targets.get(call.func.id)): continue
            bound = _bind(fn, call)
            edges[owner][call] = fn, bound
            incoming[fn][call] = bound
            if owner is not tree and owner is not fn: callers[fn].add(owner)
    info = {fn:(_local_bindings(fn), {a.arg:v for a,v in _defaults(fn).items()}) for fn in bodies}
    for fn in bodies:
        callees = {t for t,args in edges[fn].values()} - {fn}
        row = rows[fn]
        row.update(callers=len(callers[fn]), callees=len(callees), call_sites=len(incoming[fn]),
            constant_options=0, unused_defaults=0, unused_parameters=0, data_clumps=0, repeated_discovery=0, repeated_dispatch=0)
        if fn.name.startswith('_') and not fn.decorator_list and refs[fn.name]==len(incoming[fn]):
            for rule,msg,nodes in _options(fn, bodies[fn], incoming[fn].values(), extra.get(fn, ())):
                row['unused_defaults' if rule=='unused-default' else 'constant_options'] += len(nodes)
                emit(rule, msg, fn, *nodes, *incoming[fn])
        _discovery(fn, edges, info, row, emit)
    for fn,unused in _unused_params(tree, params):
        rows[fn]['unused_parameters'] = len(unused)
        emit('unused-parameter', f"{fn.name}: {', '.join(a.arg for a in unused)} never read. Is it dropped or obsolete?", fn, *unused)
    _clumps(params, edges, rows, emit)
    _dispatches(bodies, rows, emit)

def _indexed_def(index, fn, row):
    defs = [h for h in index.defs(fn.name) if h.lang=='Python']
    if len(defs)!=1: return
    hit, = defs
    path = Path(row['path']).resolve()
    if path.suffix=='.ipynb':
        if path.is_relative_to(hit.root) and Path(hit.path).match(row['module'].replace('.', '/')+'.py'): return hit
    elif path==hit.file and fn.lineno==hit.line: return hit

def _uses(path):
    "Locate direct calls and plain imports in one candidate file, keyed by the index's character coordinates."
    try:
        text = path.read_text(encoding='utf-8')
        tree = ast.parse(text)
    except (OSError, UnicodeError, SyntaxError): return {}
    lines, uses = text.split('\n'), {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name): token = node.func
        elif isinstance(node, ast.alias) and not node.asname: token = node
        else: continue
        column = len(lines[token.lineno-1].encode()[:token.col_offset].decode())+1
        uses[token.lineno,column] = node
    return uses

def _workspace_sites(fn, refs, uses):
    "Don't infer options from a subset if any use is indirect, stale, qualified or unbindable."
    sites = []
    for hit in refs:
        node = uses(hit.file).get((hit.line, hit.column))
        if isinstance(node, ast.alias) and node.name==fn.name: continue
        if not isinstance(node, ast.Call) or node.func.id!=fn.name: return
        if (bound := _bind(fn, node)) is None: return
        sites.append(bound)
    return sites

def _literal_type(arg):
    if isinstance(arg, ast.Constant): return type(arg.value).__name__
    if isinstance(arg, (ast.List, ast.Tuple, ast.Dict, ast.Set)): return type(arg).__name__.lower()

def _workspace_issues(fn, body, sites, emit):
    for rule,msg,nodes in _options(fn, body, sites): emit('workspace-'+rule, msg, fn, *nodes)
    for node in body:
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name) or node.func.id!='isinstance': continue
        if len(node.args)!=2 or not isinstance(node.args[0], ast.Name): continue
        name = node.args[0].id
        kinds = {_literal_type(s.get(name)) for s in sites}
        if len(kinds)!=1 or None in kinds: continue
        emit('uniform-input', f'{fn.name}: {name} is a {kinds.pop()} literal in all {len(sites)} visible calls. Is this dispatch needed?', fn, node)

def workspace(index, rows, emit):
    "Count candidate callers of uniquely named production functions. Leave unknown metrics blank."
    uses = cache(_uses)
    for fn,row in rows.items():
        if not isinstance(fn, _funcs) or row['example'] or row['test']: continue
        if not (d := _indexed_def(index, fn, row)): continue
        refs = [r for r in index.refs(fn.name) if r.lang=='Python']
        calls = [r for r in refs if r.kind=='call']
        callers = {(h.root,h.path,h.scope) for h in calls if h.scope}
        callers.discard((d.root,d.path,row['name']))
        repos = {root for root,_,_ in callers}
        row.update(workspace_callers=len(callers), external_callers=sum(root!=d.root for root,_,_ in callers), caller_repos=len(repos))
        if not emit or not calls or d.scope or fn.decorator_list: continue
        single = len(callers)==1 and fn.name.startswith('_') and row['statements']>=10
        external = len(callers)>=2 and len(repos)==1 and d.root not in repos
        other = [h for h in calls if (h.root,h.path)!=(d.root,d.path)]
        if not single and not other: continue
        if not (sites := _workspace_sites(fn, refs, uses)): continue
        hit = (other or calls)[0]
        where = f'{Path(hit.root).name}/{hit.path}:{hit.line}'
        if single: emit('single-caller', f'{fn.name}: one indexed caller at {where}. Does this need its own helper?', fn)
        if external: emit('external-only', f'{fn.name}: all {len(callers)} indexed callers in {Path(hit.root).name}. Move it closer to {where}?', fn)
        if other and len(sites)>=2: _workspace_issues(fn, list(_local_nodes(fn.body)), sites, emit)
