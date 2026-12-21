"Exact repeated statement runs within a module and across repositories."
import ast
from collections import defaultdict
from pathlib import Path

def _blocks(modules):
    for tree,repo in modules:
        for node in ast.walk(tree):
            for _,body in ast.iter_fields(node):
                if isinstance(body, list) and len(body)>=3 and isinstance(body[0], ast.stmt): yield body, repo

def _fragments(modules, *, cross=False):
    "Index triples, then extend each repeated triple through the common run."
    groups, covered = defaultdict(list), set()
    skip = ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom
    for body, repo in _blocks(modules):
        keys = [None if isinstance(stmt, skip) else ast.dump(stmt) for stmt in body]
        for i in range(len(keys)-2):
            key = tuple(keys[i:i+3])
            if None in key or len(set(key))==1: continue
            hits = groups[key]
            if hits and hits[-1][0] is body and i<hits[-1][2]+3: continue
            hits.append((body, keys, i, repo))
    for hits in groups.values():
        if len(hits)<2: continue
        copies = [(body, keys, i, repo) for body,keys,i,repo in hits if not covered.intersection(body[i:i+3])]
        if len(copies)<2 or cross and len({repo for *_,repo in copies})<2: continue
        covered.update(body[i] for body,_,i,_ in copies)
        size = 3
        while all(i+size<len(keys) and body[i+size] not in covered for body,keys,i,_ in copies):
            next_keys = {keys[i+size] for _,keys,i,_ in copies}
            if None in next_keys or len(next_keys)>1: break
            size += 1
        res = [body[i:i+size] for body,_,i,_ in copies]
        for frag in res: covered.update(frag)
        yield res

def analyze(tree, rows, emit):
    "Count repeated statement runs once per participating scope, not once per possible pair."
    for row in rows.values(): row['duplicate_fragments'] = 0
    parents = {child:node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    def scope(node):
        while node not in rows: node = parents[node]
        return node
    for copies in _fragments([(tree, None)]):
        for owner in {scope(body[0]) for body in copies}: rows[owner]['duplicate_fragments'] += 1
        msg = f'{len(copies)} copies of {len(copies[0])} statements. Should these change together?'
        emit('duplicate-fragment', msg, *(stmt for body in copies for stmt in body))

def workspace(rows, emit, roots):
    "Report matching statement runs in production modules from different indexed checkouts."
    roots = set(map(Path, roots))
    modules = []
    for tree,r in rows.items():
        if not isinstance(tree, ast.Module) or r['test'] or r['example']: continue
        repo = next((p for p in Path(r['path']).resolve().parents if p in roots), None)
        if repo: modules.append((tree, repo))
    if len({repo for _,repo in modules})<2: return
    for copies in _fragments(modules, cross=True):
        msg = f'{len(copies)} copies of {len(copies[0])} statements across repositories. Should these change together?'
        emit('workspace-duplicate', msg, *(stmt for body in copies for stmt in body))
