"""Record chkstyle observations in a local SQLite database, without importing the measured code.

Pass an open sqlite3 connection to each function. For a new review, call snapshot(db, 'before', repos), make the edits, then call snapshot(db, 'after', repos). Use examples(db, compare(db, 'before', 'after')) for one row per original function or class. Use fresh snapshot names for later reviews.

The database contains private source. Review the owner/repo identifiers and the contents before sharing anything.
"""

import ast, csv, hashlib, json, re
from collections import defaultdict
from importlib.metadata import version
from pathlib import Path

import nlines
from chkstyle import core, methods, review
from fastcore.nbio import dict2nb
from fastcore.pyparse import decor_id, patch_targets
from fastgit import Git
from fastws.core import _ws_entries

_here = Path(__file__).resolve().parent
_features = 'start_line end_line is_private is_method has_docstring is_async decorators'.split()
_cols = core._metric_columns() + _features
_text = {'path', 'cell_id', 'kind', 'name', 'module'}
_fields = ', '.join(f'{k} {"text" if k in _text else "numeric"}' for k in _cols)
_rules = ', '.join(f"coalesce(max(f.rule='{r}'),0) as flag_{r.replace('-', '_')}" for r in core._SMELL_GROUP)

def _schema(db):
    db.executescript(f"""
    create table if not exists snapshots(snapshot, repo, sha, checker, created default current_timestamp, primary key(snapshot, repo));
    create table if not exists files(snapshot, repo, path, cell_id, position, cell_type, source, primary key(snapshot, repo, path, position));
    create table if not exists metrics(id integer primary key, snapshot, repo, {_fields}, role, digest);
    create index if not exists location on metrics(snapshot, repo, path, cell_id, lineno);
    create table if not exists flags(snapshot, repo, path, cell_id, lineno, rule, metric_id integer);
    create index if not exists flagged on flags(metric_id);
    create table if not exists pairs(session, before_id integer, after_id integer, status, changed, reviewed, unique(session,before_id));
    create view if not exists training as
        select p.session, p.changed, m.id, m.repo, {','.join('m.'+k for k in _cols)}, count(f.rule) as n_flags, {_rules}
        from pairs p join metrics m on m.id=p.before_id left join flags f on f.metric_id=m.id
        where p.changed is not null group by p.session, p.before_id;
    """)

def _capture(db, name, repos, head):
    roots = {str(Path(path).resolve()):repo for repo,path in repos.items()}
    checked, ignored = {}, {}
    for root,_,cfg,_,paths in core._groups(roots, None, None):
        checked[root] = set(paths)
        ignored[root] = core._rule_set(cfg.get('ignore'))
    changes = defaultdict(dict)
    for f in nlines.diff(list(roots)).files:
        if f.lang!='Other' or f.path.endswith(('.vim','.ipynb','.py')): changes[f.root][f.path] = f
    scan, origins, sources = review.Review(), {}, {}
    checker = version('fastaistyle')
    for folder,repo in roots.items():
        root = Path(folder)
        git = Git(root, raise_exc=True)
        sha = git.head_sha
        db.execute('insert into snapshots(snapshot,repo,sha,checker) values(?,?,?,?)', (name,repo,sha,checker))
        files = {str(Path(p).relative_to(root)):False for p in checked.get(folder, ())}
        for path,change in changes[folder].items():
            files.pop(path, None)
            if head:
                if change.status not in ('added','untracked'): files[change.old_path or path] = True
            elif change.status!='deleted': files[path] = False
        for path,from_git in sorted(files.items()):
            src = root/path
            if src == Path(__file__).resolve() or (not from_git and src.is_symlink()): continue
            text = git.show(f'{sha}:{path}').stdout if from_git else src.read_text(encoding='utf-8')
            filename = str(src)
            analyze = folder in checked and (filename in checked[folder] or (from_git and not src.exists()))
            origins[filename] = repo,path,ignored.get(folder, ())
            if src.suffix=='.ipynb':
                raw = json.loads(text)
                for i,c in enumerate(raw['cells']):
                    c.pop('outputs', None)
                    c.pop('attachments', None)
                    if not c.get('id'): c['id'] = f'@{i}'
                nb = dict2nb(raw)
                rows = [(c.id, i, c.cell_type, c.source) for i,c in enumerate(nb.cells)]
                if analyze: scan.notebook(nb, filename)
            else:
                rows = [('', 0, 'file', text)]
                if analyze and src.suffix=='.py':
                    ctx,_ = core._parse_source(text, filename)
                    if ctx: scan.add([ctx], review._module_name(src))
            db.executemany('insert into files values(?,?,?,?,?,?,?)', ((name,repo,path,*row) for row in rows))
            if analyze:
                for cid,_,typ,s in rows:
                    if typ in ('file','code'): sources[filename,cid] = s.split('\n')
    _measure(db, name, scan.finish(), origins, sources)

def _definition(node, lines, row, members):
    decs = node.decorator_list
    first = decs[0].lineno if decs else node.lineno
    code = '\n'.join(lines[first-1:node.end_lineno]).rstrip('\r\n')
    targets = patch_targets(node)
    role = ','.join(targets) or next((decor_id(d) for d in decs if decor_id(d) in ('property','setter','deleter')), '')
    row.update(start_line=first, end_line=node.end_lineno, is_private=node.name.startswith('_'),
               is_method=node in members or bool(targets), has_docstring=ast.get_docstring(node) is not None,
               is_async=isinstance(node, ast.AsyncFunctionDef), decorators=len(decs))
    return role, hashlib.sha256(code.encode()).digest()

def _measure(db, name, scan, origins, sources):
    nodes = {id(r):node for node,r in scan.rows.items()}
    members = {fn for node in scan.rows if isinstance(node, ast.ClassDef) for fn in node.body if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))}
    for node in scan.rows:
        if isinstance(node, ast.Module): members.update(methods._attached_methods(node))
    sql = f"insert into metrics(snapshot, repo, {','.join(_cols)}, role, digest) values({','.join('?' for _ in range(len(_cols)+4))})"
    for orig in scan.records():
        file = orig['path']
        repo,path,_ = origins[file]
        row = dict(orig, path=path, cell_id=orig.get('cell_id') or '')
        role = digest = None
        if row['kind'] in ('function', 'class'):
            role,digest = _definition(nodes[id(orig)], sources[file,row['cell_id']], row, members)
        db.execute(sql, (name,repo,*(row.get(k) for k in _cols),role,digest))
    for issue in scan.issues:
        repo,path,ignore = origins[issue.path]
        if issue.rule not in ignore: _flag(db, name, repo, path, issue.cell_id or '', issue.lineno, issue.rule)

def _flag(db, name, repo, path, cell, line, rule):
    db.execute("""insert into flags select ?,?,?,?,?,?,(
        select id from metrics where snapshot=? and repo=? and path=? and cell_id=? and ? between start_line and end_line
        order by end_line-start_line limit 1)""", (name,repo,path,cell,line,rule,name,repo,path,cell,line))

def snapshot(db, name, repos, *, head=False):
    "Capture a mapping of owner/repo to checkout path. Use the working tree including untracked source, or HEAD with head=True."
    _schema(db)
    with db: _capture(db, name, repos, head)

def _groups(db, snapshot):
    groups = defaultdict(list)
    sql = 'select repo,path,kind,name,role,cell_id,id,digest from metrics where snapshot=? and digest is not null'
    for *key,cell,i,digest in db.execute(sql, (snapshot,)): groups[tuple(key)].append((cell,i,digest))
    return groups

def _pairs(old, new):
    if len(old)>1 or len(new)>1:
        cells = {c for c,_,_ in old+new}
        if len(cells)>1:
            for c in sorted(cells): yield from _pairs([r for r in old if r[0]==c], [r for r in new if r[0]==c])
            return
        # Overloaded methods can share name, role and cell. Match unchanged bodies first.
        for row in old.copy():
            match = next((r for r in new if r[2]==row[2]), None)
            if not match: continue
            old.remove(row)
            new.remove(match)
            yield row[1],match[1],'unchanged',0
    if not old:
        for _,i,_ in new: yield None,i,'added',None
    elif not new:
        for _,i,_ in old: yield i,None,'removed',1
    elif len(old)==len(new)==1:
        (_,i,a),(_,j,b) = old[0],new[0]
        yield i,j,'changed' if a!=b else 'unchanged',int(a!=b)
    else:
        for _,i,_ in old: yield i,None,'ambiguous',1
        for _,i,_ in new: yield None,i,'ambiguous',None

def compare(db, before, after):
    "Compare two snapshots of the same checkouts. Label each original definition by whether its source changed or disappeared, even if the replacement is ambiguous."
    def repos(name): return {r for r, in db.execute('select repo from snapshots where snapshot=?', (name,))}
    if not (roots:=repos(before)) or roots!=repos(after): raise ValueError('Snapshots must exist and cover the same repositories')
    session = f'{before}..{after}'
    if db.execute('select 1 from pairs where session=?', (session,)).fetchone(): return session
    a,b = _groups(db, before),_groups(db, after)
    with db:
        for key in sorted(a.keys() | b.keys()):
            db.executemany('insert into pairs values(?,?,?,?,?,null)', ((session,*row) for row in _pairs(a[key],b[key])))
    return session

def examples(db, session):
    "Return labelled original functions and classes with features, including tests and examples marked as such."
    rows = db.execute('select * from training where session=?', (session,))
    cols = [col[0] for col in rows.description]
    return [dict(zip(cols,row)) for row in rows]

def _reports(db, repos):
    by_root = {p.resolve():repo for repo,p in repos.items()}
    def location(path):
        p = (_here/path).resolve()
        root = next(d for d in p.parents if d in by_root)
        return by_root[root], str(p.relative_to(root))

    with (_here/'meta/workspace-metrics.csv').open(newline='') as f:
        rows = csv.DictReader(f)
        cols = rows.fieldnames
        if set(cols)-set(_cols): raise ValueError('Unknown baseline columns')
        fields = ', '.join(f'{k} {"text" if k in _text else "numeric"}' for k in cols)
        db.execute(f'create table frozen_metrics(head_id integer, repo, {fields})')
        sql = f"insert into frozen_metrics values(null,?{',?'*len(cols)})"
        for row in rows:
            repo,row['path'] = location(row['path'])
            db.execute(sql, (repo,*(row[k] if k=='cell_id' else row[k] or None for k in cols)))
    db.execute("""update frozen_metrics as f set head_id=(
        select m.id from metrics m where m.snapshot='head' and m.repo=f.repo and m.path=f.path and m.cell_id=f.cell_id
        and m.lineno=f.lineno and m.kind=f.kind and m.name=f.name and m.lines is f.lines
        and m.parameters is f.parameters and m.statements is f.statements and m.complexity is f.complexity)""")
    db.execute('create index frozen_head on frozen_metrics(head_id)')
    db.execute('create table frozen_flags(repo, path, cell_id, lineno, rule, head_id integer)')
    header = re.compile(r'^# (.+?\.(?:py|ipynb))(?::cell\[(.*?)\])?:(\d+): \[\S+\] \[(\S+)\]')
    with (_here/'meta/workspace-smells.txt').open() as f:
        for line in f:
            if not (m:=header.match(line)): continue
            path,cell,n,rule = m.groups()
            db.execute('insert into frozen_flags values(?,?,?,?,?,null)', (*location(path),cell or '',int(n),rule))
    db.execute("""update frozen_flags as f set head_id=(
        select m.id from metrics m join frozen_metrics b on b.head_id=m.id
        where m.snapshot='head' and m.repo=f.repo and m.path=f.path and m.cell_id=f.cell_id
        and f.lineno between m.start_line and m.end_line order by m.end_line-m.start_line limit 1)""")

def initial(db):
    """Import the workspace baseline into a fresh database. Returns the session name.

    Compare HEAD to the working tree with today's checker. Keep the original reports in frozen_metrics and frozen_flags. A frozen row links to HEAD when its location, name and basic structural metrics agree. This does not prove identical source.
    """
    _,entries = _ws_entries(_here.parent)
    repos = {name:path for name,path,_ in entries}
    _schema(db)
    with db:
        _capture(db, 'head', repos, True)
        _capture(db, 'worktree', repos, False)
        _reports(db, repos)
    return compare(db, 'head', 'worktree')
