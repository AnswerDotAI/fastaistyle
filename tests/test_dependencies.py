import ast
from chkstyle.dependencies import analyze


def test_local_import_cycles():
    modules = {name:ast.parse(src) for name,src in {
        'pkg.__init__': 'from . import a',
        'pkg.a': 'from .sub import b\nfrom .sub.b import parse\nimport pathlib',
        'pkg.sub.b': 'from .. import c, d\nif typing.TYPE_CHECKING: import pkg',
        'pkg.c': 'import pkg.a as a\ndef lazy(): import pkg',
        'pkg.d': 'from .a import obj'}.items()}
    rows = {tree:{} for tree in modules.values()}
    found = []
    analyze(modules, rows, lambda *args: found.append(args))
    root,a,b,c,d = rows.values()
    assert root['cycle_size']==0 and root['fan_out']==1
    assert a['fan_in']==3 and a['fan_out']==1 and a['instability']==0.25
    assert all(r['cycle_size']==4 for r in (a,b,c,d))
    (rule, msg, *sites), = found
    assert rule=='import-cycle' and '(4 modules)' in msg and len(sites)==3
    assert {n.lineno for n in sites}=={1}

def test_packages_can_cycle_without_an_import_cycle(tmp_path):
    from chkstyle import metrics
    for a,b in [('web','db'),('db','web')]:
        folder = tmp_path/a
        folder.mkdir()
        (folder/'__init__.py').touch()
        (folder/'api.py').write_text(f'from {b}.types import Data')
        (folder/'types.py').write_text('class Data: pass')
    rows = metrics([tmp_path/'web', tmp_path/'db'])
    assert [r['cycle_size'] for r in rows if r['kind']=='package']==[2,2]
    assert not any(r['cycle_size'] for r in rows if r['kind']=='module')
