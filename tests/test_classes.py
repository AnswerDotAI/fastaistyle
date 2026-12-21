import chkstyle

def test_method_groups_include_patches_not_constructor_edges():
    src = r'''class Mail:
    MessageId: int
    def __init__(self, inbox:Inbox, queue:Queue):
        self.inbox, self.queue = inbox, queue
    def read(self): return self.inbox.pop()
    def send(self): return self.pending()

@patch
async def seen(self:Mail): return self.inbox.seen
@patch_to(Mail)
def pending(mail): return mail.queue.peek()
@patch(cls_method=True)
def empty(cls:Mail): return cls([], [])'''
    row, = [r for r in chkstyle.source_metrics(src, 'mail.py') if r['kind']=='class']
    assert (row['methods'], row['instance_methods'], row['fields'], row['cbo']) == (6, 4, 3, 2)
    assert row['lcom4']==2 and row['tcc']==2/6
    assert any(i.rule=='disconnected-methods' for i in chkstyle.source_issues(src, 'mail.py', smells=True))
    assert row['split_score']==4/6
    # A disconnected group that only delegates isn't evidence of separate state.
    delegated = src.replace('mail.queue.peek()', 'next(iter(mail))')
    assert not next(r for r in chkstyle.source_metrics(delegated) if r['kind']=='class')['split_score']
    assert not any(i.rule=='disconnected-methods' for i in chkstyle.source_issues(delegated, 'mail.py', smells=True))

def test_direct_cohesion_counts_implicit_and_shared_methods():
    src = r'''class Collection:
    def __getitem__(self, i): return self.items[i]
    def first(self): return self[0]
    def last(self): return self[-1]'''
    def measure(text): return next(r for r in chkstyle.source_metrics(text) if r['kind']=='class')
    row = measure(src)
    assert (row['tcc'], row['lcom4'], row['fields']) == (1, 1, 1)

    src = r'''class Queue:
    def __iter__(q): return iter(q.items)
    def __next__(q): return q.take()
    def take(q): return q.items.pop()
    def head_and_rest(q): return next(q), list(q)'''
    row = measure(src)
    assert row['tcc']==4/6 and row['lcom4']==1

def test_data_class_counts_trivial_accessors_not_all_properties():
    src = r'''class Cart:
    @property
    def price(self): return self._price
    @price.setter
    def price(self, p): self._price = p
    @property
    def total(self): return self._price * self.qty'''
    row, = [r for r in chkstyle.source_metrics(src, 'cart.py') if r['kind']=='class']
    assert row['accessors']==1 and row['behavioral_wmc']==1
    assert not any(i.rule=='data-class' for i in chkstyle.source_issues(src, 'cart.py', smells=True))

    patched = r'''class Box: pass
@patch(as_prop=True)
def val(self:Box): return self._val
@patch(set_prop=True)
def val(self:Box, v): self._val = v'''
    row, = [r for r in chkstyle.source_metrics(patched, 'box.py') if r['kind']=='class']
    assert row['accessors']==1 and not any(i.rule=='data-class' for i in chkstyle.source_issues(patched, 'box.py', smells=True))

    two = r'''class Pair:
    @property
    def a(self): return self._a
    @a.setter
    def a(self, v): self._a = v
    @property
    def b(self): return self._b'''
    row, = [r for r in chkstyle.source_metrics(two, 'pair.py') if r['kind']=='class']
    assert row['accessors']==2 and any(i.rule=='data-class' for i in chkstyle.source_issues(two, 'pair.py', smells=True))

    guarded = two.replace(': self._a = v', ':\n        if v < 0: raise ValueError()\n        self._a = v')
    row, = [r for r in chkstyle.source_metrics(guarded, 'pair.py') if r['kind']=='class']
    assert row['accessors']==1 and not any(i.rule=='data-class' for i in chkstyle.source_issues(guarded, 'pair.py', smells=True))

def test_inherited_calls_and_property_pairs_do_not_split_classes():
    # Inherited self.method() calls (e.g. dict.get/update) are not data fields; stored callable fields still are.
    sub = r'''class Formatter(dict):
    def for_type(self, typ, fn): self.update({typ: fn})
    def lookup(self, typ): return self.get(typ)
    def save(self, x): self.seen.add(x)
    def clear_seen(self): self.seen.clear()'''
    row, = [r for r in chkstyle.source_metrics(sub, 'fmt.py') if r['kind']=='class']
    assert row['fields']==1 and row['split_score']==0
    assert not any(i.rule=='disconnected-methods' for i in chkstyle.source_issues(sub, 'fmt.py', smells=True))

    # A single property getter+setter pair is one logical member, not a 2-method stateful group.
    prop = r'''class Learner:
    @property
    def metrics(self): return self._metrics
    @metrics.setter
    def metrics(self, v): self._metrics = v
    def fit(self): return self.model()
    def eval(self): return self.model.score'''
    row, = [r for r in chkstyle.source_metrics(prop, 'learn.py') if r['kind']=='class']
    assert row['method_groups']==1 and row['split_score']==0
    assert not any(i.rule=='disconnected-methods' for i in chkstyle.source_issues(prop, 'learn.py', smells=True))

    # behavioral_wmc intentionally excludes __init__ and @classmethod factories.
    fac = r'''class Loader:
    def __init__(self, x): self.x = x
    @classmethod
    def from_folder(cls, p):
        if p: return cls(p)'''
    row, = [r for r in chkstyle.source_metrics(fac, 'dl.py') if r['kind']=='class']
    assert row['wmc']==3 and row['behavioral_wmc']==0
