from chkstyle import source_issues, source_metrics

def test_body_metrics_exclude_nested_functions_and_signature_expressions():
    source = r'''@patch
def total(order:Order, item, /, extra=fee(), *, tax):
    def inner(): return round(fee())
    net = item.qty * item.price + extra
    if net > 0: return order.adjust(net, tax)'''
    row = next(r for r in source_metrics(source, 'sales.py') if r['lineno']==2)
    assert (row['parameters'], row['positional'], row['required']) == (3, 2, 2)
    assert (row['assignments'], row['calls'], row['conditions']) == (1, 1, 1)
    assert (row['own_attrs'], row['foreign_attrs'], row['nesting']) == (1, 2, 1)
    assert (row['operators'], row['operands'], row['vocabulary']) == (10, 12, 17)

def test_deep_path_and_feature_envy_methods_only():
    source = r'''def show(row):
    if row.skip: return
    elif row.data:
        for value in row.data:
            if row.visible:
                if row.valid:
                    if row.enabled: print(value)'''
    issues = {i.rule:i for i in source_issues(source, 'rows.py', smells=True)}
    assert 'feature-envy' not in issues
    assert '5 blocks' in issues['deep-nesting'].msg and '    if row.skip: return' not in issues['deep-nesting'].lines
    assert next(r for r in source_metrics(source, 'rows.py') if r['name']=='show')['max_foreign_attrs'] == 5

    methods_src = r'''class View:
    def render(self, row):
        return row.a, row.b, row.c, row.d, row.e
    def parse(self, key):
        return key.lower(), key.upper(), key.isalpha(), key.isdigit(), key.isalnum()
def _set(self, v):
    self.a = self.b = self.c = self.d = self.e = v
View.val = property(None, _set)'''
    envy = [i for i in source_issues(methods_src, 'view.py', smells=True) if i.rule=='feature-envy']
    assert len(envy) == 1 and 'render uses 5 attributes of row' in envy[0].msg
    rows = {r['name']:r for r in source_metrics(methods_src, 'view.py') if r['kind']=='function'}
    assert rows['View.parse']['foreign_attrs'] == 0
    assert (rows['_set']['own_attrs'], rows['_set']['foreign_attrs'], rows['_set']['parameters']) == (5, 0, 1)
