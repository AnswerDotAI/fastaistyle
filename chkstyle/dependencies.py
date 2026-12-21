"Import dependencies between the Python modules included in a scan."
import ast
from graphlib import CycleError, TopologicalSorter
from importlib.util import resolve_name
from itertools import pairwise
from fastcore.pyparse import decor_id


def _imports(node):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)): return
    if isinstance(node, (ast.Import, ast.ImportFrom)): yield node
    elif isinstance(node, ast.If) and decor_id(node.test)=='TYPE_CHECKING':
        for stmt in node.orelse: yield from _imports(stmt)
    else:
        for child in ast.iter_child_nodes(node): yield from _imports(child)


def _targets(node, package, modules):
    if isinstance(node, ast.Import): return [alias.name for alias in node.names]
    try: base = resolve_name('.'*node.level + (node.module or ''), package)
    except ImportError: return ()
    return [sub if (sub := f'{base}.{alias.name}') in modules else base for alias in node.names]


def _reachable(graph, start):
    seen, todo = set(), [start]
    while todo:
        name = todo.pop()
        if name in seen: continue
        seen.add(name)
        todo.extend(graph[name])
    return seen


def _cycles(imports, users):
    "Yield one cycle and all mutually reachable modules per cyclic component."
    pending = imports.copy()
    while pending:
        try: TopologicalSorter(pending).prepare()
        except CycleError as e: cycle = e.args[1][::-1]  # graphlib reads edges as prerequisites
        else: return
        group = _reachable(imports, cycle[0]) & _reachable(users, cycle[0])
        for mod in group: del pending[mod]
        yield cycle, group


def _measure(imports, classes, emit, kind):
    users = {name:set() for name in imports}
    for src,targets in imports.items():
        for dst in targets: users[dst].add(src)
    stats = {}
    for name,targets in imports.items():
        ca,ce = len(users[name]),len(targets)
        flags = classes[name]
        a = sum(flags)/len(flags) if flags else None
        i = ce/(ca+ce) if ca+ce else None
        distance = abs(a+i-1) if flags and ca+ce else None
        stats[name] = dict(fan_in=ca, fan_out=ce, instability=i, abstractness=a, distance=distance, cycle_size=0)
    unit = 'modules' if kind=='import' else 'packages'
    for cycle,group in _cycles(imports, users):
        for name in group: stats[name]['cycle_size'] = len(group)
        emit(kind+'-cycle', f"{kind.capitalize()} cycle ({len(group)} {unit}): {' -> '.join(cycle)}",
            *(imports[a][b] for a,b in pairwise(cycle)))
    return stats

def analyze(modules, rows, emit):
    "Analyze the selected modules and group edges by their immediate Python package."
    trees = {name.removesuffix('.__init__'):tree for name,tree in modules.items()}
    imports = {name:{} for name in sorted(trees)}
    packages = {name.removesuffix('.__init__'):name.rpartition('.')[0] for name in modules}
    groups = {name:{} for name in sorted(set(packages.values())) if name in trees and packages[name]==name}
    classes, grouped = {}, {name:[] for name in groups}
    for src,tree in trees.items():
        package = packages[src]
        classes[src] = [rows[n]['abstract'] for n in tree.body if isinstance(n, ast.ClassDef) and n in rows]
        if package in groups: grouped[package].extend(classes[src])
        for node in _imports(tree):
            for dst in _targets(node, package, trees):
                if dst==src or dst not in trees: continue
                imports[src].setdefault(dst, node)
                other = packages[dst]
                if package in groups and other in groups and package!=other: groups[package].setdefault(other, node)

    for name,stats in _measure(imports, classes, emit, 'import').items(): rows[trees[name]].update(stats)
    return {trees[name]:stats for name,stats in _measure(groups, grouped, emit, 'package').items()}
