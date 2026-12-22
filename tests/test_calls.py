from chkstyle import source_issues, source_metrics

def _smells(src): return {i.rule:i for i in source_issues(src, "app.py", smells=True)}

def test_constant_option_handles_defaults_and_unknown_callers():
    src = r'''def _read(path, fast=False, *, strict=True):
    if fast: return path
    if strict: raise ValueError
def one(path): return _read(path, True)
def two(path): return _read(path, fast=True, strict=False)'''
    options = [i for i in source_issues(src, "app.py", smells=True) if i.rule=="constant-option"]
    assert len(options)==1 and "fast=True" in options[0].msg
    for extra in ("_read(path)", "_read(path, **opts)", "callback = _read"):
        assert not {'constant-option', 'unused-default'} & _smells(src+"\n"+extra).keys()

def test_unused_defaults_group_supplied_arguments():
    src = r"""def _load(size=8, /, mode='r', *, path, limit=None): pass
_load(4, path='a', limit=2)"""
    assert 'size, limit' in _smells(src)['unused-default'].msg
    assert next(r for r in source_metrics(src, group='design') if r['name']=='_load')['unused_defaults']==2

def test_repeated_discovery_maps_positional_to_keyword():
    src = r'''def files(root): return root.glob('*')
def build(folder): return list(files(root=folder))
def show(path): return files(path), build(path)'''
    rows = {r['lineno']:r for r in source_metrics(src, "app.py") if r['kind']=='function'}
    assert rows[1]['callers']==rows[3]['callees']==2 and rows[3]['repeated_discovery']==1
    assert "repeated-discovery" not in _smells(src.replace("build(path)", "build(other)"))

def test_repeated_discovery_flags_sibling_helpers_not_plain_fanout():
    src = r'''def raw(path): return path.read_text()
def config(path, strict=False): return raw(path)
def inner(folder): return config(folder)
def build(*, folder): return inner(folder)
def check(root): return config(root, False)
def run(root): return root
def clean(dest): pass
def audit(dest): pass
def plain(repo): return build(folder=repo), run(repo), clean(repo), audit(repo)
def shared(repo): return build(folder=repo), check(repo)'''
    issues = [i for i in source_issues(src, "app.py", smells=True) if i.rule=='repeated-discovery']
    assert len(issues)==1 and 'config' in issues[0].msg and 'build -> inner' in issues[0].msg and 'check' in issues[0].msg
    assert 'raw' not in issues[0].msg
    rows = {r['name']:r for r in source_metrics(src, group='design') if r['kind']=='function'}
    assert rows['plain']['max_argument_helpers']==4 and rows['shared']['max_argument_helpers']==2 and rows['shared']['repeated_discovery']==1

def test_repeated_discovery_separates_rebindings_and_comprehensions():
    src = r'''def config(path): return path.read_text()
def a(x): return config(x)
def b(x): return config(x)
def c(x): return x
def d(x): return x
def scoped(xs, ys, x):
    _ = [a(item) for item in xs]
    _ = [b(item) for item in ys]
    x = c(x)
    return b(x), d(x)'''
    assert 'repeated-discovery' not in _smells(src)
    row = next(r for r in source_metrics(src, group='design') if r['name']=='scoped')
    assert row['max_argument_helpers']==2

def test_repeated_dispatch_and_shared_parameters():
    src = r'''def render(msg, fmt, start, end):
    match msg.kind:
        case "code": return msg.text
        case "note": return msg.body
def check(msg, fmt, start, end):
    if msg.kind == "note": return True
    elif msg.kind == "code": return False'''
    issues = _smells(src)
    assert "msg.kind" in issues["repeated-dispatch"].msg
    assert "end, fmt, msg, start" in issues["data-clump"].msg and "@delegates" in issues["data-clump"].msg
    fields = "def a(x): return x.p, x.q, x.r, x.s\ndef b(y): return y.p, y.q, y.r, y.s"
    assert "data-clump" not in _smells(fields)

def test_unused_parameter_catches_methods_patches_delegates_store_attr_and_recursion():
    src = r'''def walk(d, list_func=list):
    return list(map(walk, d)) if isinstance(d, list) else d
def other(walk): return walk + 1
class Sub(Base):
    def __init__(self, a=1, b=2): store_attr('a, a')
    def drop_but(self, a=1, b=2): store_attr(but='b')
    @delegates(Base.load)
    def load(self, path, with_opt=None): return super().load(path)
@patch
def fit(self:Learner, n, start_epoch=0): return self.run(n)'''
    got = {(i.msg.split(':')[0], i.msg) for i in source_issues(src, "app.py", smells=True) if i.rule=='unused-parameter'}
    assert {k for k,_ in got} == {'walk', '__init__', 'drop_but', 'load', 'fit'}
    by_fn = dict(got)
    assert 'list_func' in by_fn['walk'] and 'b' in by_fn['__init__'] and 'b' in by_fn['drop_but']
    assert 'with_opt' in by_fn['load'] and 'start_epoch' in by_fn['fit']
    rows = {r['name']:r['unused_parameters'] for r in source_metrics(src, group='design') if r['kind']=='function'}
    assert rows['walk']==rows['Sub.__init__']==rows['fit']==1 and rows['other']==0

def test_unused_parameter_skips_reads_dynamic_protocols_and_callbacks():
    src = r'''def used(req, _ign=1, cmd='', opt=2):
    cmd += 'x'
    def nested(unused_inner=3): return 0
    return (lambda: opt), req
def bare_sa(self, x=1): store_attr()
def uses_loc(x=1): return locals()
def stub(x=1):
    "doc"
    raise NotImplementedError('todo')
def cb(x, opt=1): return x
def hooks():
    def adapt(cb): return lambda x: cb(x)
    return [adapt(cb)]
class Proto:
    def _repr_mimebundle_(self, include=None, exclude=None): return {'text/plain': str(self)}
    def __get__(self, obj, cls=None): return obj
@call_parse
def cli(x=1): return 0
@dispatch
def show(x, ctxs=None): return x
@Transform
def tfm(x, split_idx=None): return x
@patch
def dup(self:A, opt=1): return self
@patch
def dup(self:B, opt=1): return self.x + opt'''
    assert not [i for i in source_issues(src, "app.py", smells=True) if i.rule=='unused-parameter']

def test_workspace_callers_and_candidate_options(tmp_path, monkeypatch):
    import pytest
    from chkstyle.review import Review
    nlines = pytest.importorskip('nlines')
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path/'cache'))
    app, lib = tmp_path/'app', tmp_path/'lib'
    for d in (app,lib): d.mkdir()
    target, user = lib/'api.py', app/'use.py'
    target.write_text('''def parse_item(x, strict=False):
    if isinstance(x, str): x = x.strip()
    if strict: return int(x)
    return x''')
    user.write_text('''from api import parse_item
def first(): return parse_item('42', True), parse_item('7', True)
def second(): return parse_item('0', strict=True)''')
    idx = nlines.CodeIndex(tmp_path)
    def scan():
        idx.update([app,lib])
        review = Review()
        review.file(str(target))
        return review.finish(workspace=tmp_path)
    review = scan()
    row = next(r for r in review.records() if r['name']=='parse_item')
    assert (row['callers'],row['workspace_callers'],row['external_callers'],row['caller_repos'])==(0,2,2,1)
    rules = {'external-only', 'workspace-unused-default', 'workspace-constant-option', 'uniform-input'}
    assert rules <= {i.rule for i in review.issues}
    with user.open('a') as f: f.write('\ndef unknown(opts): return parse_item(1, **opts)')
    assert not rules.intersection(i.rule for i in scan().issues)
    (app/'different.py').write_text('def parse_item(x): return x')
    ambiguous = next(r for r in scan().records() if r['name']=='parse_item')
    assert 'workspace_callers' not in ambiguous
