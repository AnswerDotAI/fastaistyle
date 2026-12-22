import ast
from chkstyle.clones import analyze, workspace
from chkstyle.review import Review


def test_repeated_runs():
    tree = ast.parse(r"""
def save_a(x):
    begin()
    x = normalize(x)
    save(x)
    close()
    audit('a')

def save_b(x):
    begin()
    x=normalize(x)  # different layout
    save(x)
    close()
    audit('b')
""")
    rows = {node:{} for node in (tree, *tree.body)}
    found = {}
    analyze(rows, lambda rule,msg,*nodes: found.setdefault(rule, []).append(nodes))
    fragment, = found['duplicate-fragment']
    assert set(found) == {'duplicate-fragment'}
    assert fragment == (*tree.body[0].body[:4], *tree.body[1].body[:4])
    assert [r['duplicate_fragments'] for r in rows.values()] == [0,1,1]

def test_overlapping_candidates():
    tree = ast.parse(r"""begin(); save(); send(); wait(); send(); wait(); send()
begin(); save(); send()
send(); wait(); send()""")
    rows, found = {tree:{}}, []
    analyze(rows, lambda rule,msg,*nodes: found.append(nodes))
    assert found == [(*tree.body[:3], *tree.body[7:10]), (*tree.body[4:7], *tree.body[10:])]

def test_cross_repo_copies(tmp_path):
    a,b = tmp_path/'a',tmp_path/'b'
    a.mkdir()
    b.mkdir()
    review = Review()
    for path in (a/'mod.py', a/'other.py', b/'test_mod.py', b/'lib.py'):
        shared = 'begin()\nsave()\nclose()'
        local = '' if path.name=='lib.py' else '\nx = 1\ny = 2\nz = 3'
        path.write_text(shared+local)
        review.file(str(path))
    workspace(review.rows, review.emit, [a,b])
    issue, = [i for i in review.issues if i.rule=='workspace-duplicate']
    assert issue.path==str(a/'mod.py') and str(b/'lib.py') in issue.msg and 'test_mod.py' not in issue.msg
