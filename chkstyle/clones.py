"Exact repeated statement runs within a module and across repositories."
import ast
from collections import defaultdict
from pathlib import Path
from functools import cache
from itertools import chain
from .core import _local_nodes

def _blocks(scopes):
    for scope,owner in scopes:
        for node in chain((scope,), _local_nodes(scope.body)):
            for _,body in ast.iter_fields(node):
                if isinstance(body, list) and len(body)>=3 and isinstance(body[0], ast.stmt): yield body, owner

def _fragments(scopes, *, cross=False):
    "Index triples, then extend each repeated triple through the common run."
    groups, covered = defaultdict(list), set()
    skip = ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom
    for body, owner in _blocks(scopes):
        keys = [None if isinstance(stmt, skip) else ast.dump(stmt) for stmt in body]
        for i in range(len(keys)-2):
            key = tuple(keys[i:i+3])
            if None in key or len(set(key))==1: continue
            groups[key].append((body, keys, i, owner))
    for hits in groups.values():
        if len(hits)<2: continue
        copies = []
        for body,keys,i,owner in hits:
            if not covered.isdisjoint(body[i:i+3]): continue
            if copies and copies[-1][0] is body and i<copies[-1][2]+3: continue
            copies.append((body, keys, i, owner))
        owners = {owner for *_,owner in copies}
        if len(copies)<2 or cross and len(owners)<2: continue
        covered.update(body[i] for body,_,i,_ in copies)
        size = 3
        while all(i+size<len(keys) and body[i+size] not in covered for body,keys,i,_ in copies):
            next_keys = {keys[i+size] for _,keys,i,_ in copies}
            if None in next_keys or len(next_keys)>1: break
            size += 1
        res = [body[i:i+size] for body,_,i,_ in copies]
        for frag in res: covered.update(frag)
        yield owners, res

def analyze(rows, emit):
    "Count repeated statement runs once per participating scope, not once per possible pair."
    for row in rows.values(): row['duplicate_fragments'] = 0
    for owners, copies in _fragments((scope, scope) for scope in rows):
        for owner in owners: rows[owner]['duplicate_fragments'] += 1
        msg = f'{len(copies)} copies of {len(copies[0])} statements. Should these change together?'
        emit('duplicate-fragment', msg, *(stmt for body in copies for stmt in body))

def workspace(rows, emit, roots):
    "Report matching statement runs in production scopes from different indexed checkouts."
    roots = set(map(Path, roots))
    @cache
    def repo(path): return next((p for p in Path(path).resolve().parents if p in roots), None)
    scopes = [(node, root) for node,r in rows.items() if not r['test'] and not r['example'] and (root := repo(r['path']))]
    if len({root for _,root in scopes})<2: return
    for _, copies in _fragments(scopes, cross=True):
        msg = f'{len(copies)} copies of {len(copies[0])} statements across repositories. Should these change together?'
        emit('workspace-duplicate', msg, *(stmt for body in copies for stmt in body))
