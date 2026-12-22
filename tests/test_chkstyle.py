# chkstyle: skip
import ast, csv, json, textwrap
from pathlib import Path

import chkstyle
from fastcore.nbio import mk_cell, new_nb, write_nb


def _source(src): return textwrap.dedent(src).lstrip()
def _rules(issues): return {v.rule for v in issues}
def _check(src): return chkstyle.check_source(_source(src), "t.py")

def _write(root, name, src):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_source(src), encoding="utf-8")
    return path

def _nb(cells):
    return new_nb([mk_cell(_source(c), id=f"cell{i}") if isinstance(c, str)
        else mk_cell(c["source"], c.get("cell_type", "code"), id=f"cell{i}", metadata=c.get("metadata", {}))
        for i, c in enumerate(cells)])

def _check_nb(cells, name="t.ipynb"): return chkstyle.check_nb(_nb(cells), name)

def _fix(src, rules=("all",)):
    fixed, _ = chkstyle.fix_source(_source(src), "t.py", set(rules))
    ast.parse(fixed)
    assert chkstyle.fix_source(fixed, "t.py", set(rules))[0] == fixed
    return fixed

def _run(src):
    ns = {}
    exec(src, ns)
    return ns

def test_source_rewrite_preserves_results_and_reaches_a_stable_clean_source():
    src = _source('''
        import math
        import json
        import os
        from math import (
            ceil,
        )

        def summarize(xs: list[list[int]]):
            """Calculate the summary."""
            bonus: int = 1
            cfg = {"scale": 2, "offset": bonus, "label": "→ next"}
            singleton = (
                sum(xs),
            )
            weights = [
                    2,
            ]
            a = math.floor(singleton[0]); b = ceil(weights[0])
            if xs:
                a += cfg["offset"]
            def _mul(x,  # factor
                     y,  # value
                    )->int:
                return x * y
            return json.loads(json.dumps(dict(
                value=_mul(a * b, cfg["scale"]),
                label=cfg["label"])))
        ''')
    expected = {"consecutive-short-imports", "unused-import", "multi-line-from-import", "single-line-docstring",
        "lhs-assignment-annotation", "dict-literal", "closing-bracket", "continuation-indent", "semicolon",
        "single-statement-body", "nested-generics", "inefficient-multiline-expression"}
    assert expected <= _rules(_check(src))
    fixed = _fix(src)
    assert _check(fixed) == []
    before, after = _run(src), _run(fixed)
    for xs in ([], [1, 2, 3]): assert before["summarize"](xs) == after["summarize"](xs)
    assert "def summarize(xs: list[list]):" in fixed and "\n    )->int:\n" in fixed and "→ next" in fixed
    nested = "f(\n    g(\n        1,\n    ),\n    (\n        2,\n    ),\n    h(3),\n)\n"
    fixed_cb = _fix(nested, ["closing-bracket"])
    assert fixed_cb == "f(\n    g(\n        1),\n    (\n        2,),\n    h(3))\n" and not ({"closing-bracket", "continuation-indent"} & _rules(_check(fixed_cb)))
    assert _fix(nested, chkstyle.SAFE_FIX_RULES) == "f(g(1), (2,), h(3))\n"
    assert _fix("x = (f(1),\n)\n", chkstyle.SAFE_FIX_RULES) == "x = (f(1),)\n"


def test_source_rewrite_protects_field_contracts_comments_and_literal_contents():
    src = _source('''
        from dataclasses import dataclass
        from typing import Optional, Union

        @dataclass
        class Item:
            value: int; kind: str = "constant"

        unbound: int
        col = "id"
        def keep(text): return text
        text = keep(f"""
            SELECT {col}
                    {col}
                    FROM t""")
        def choose(
            value: int,  # The value to preserve
        ):
            return value
        def pick(value: Optional[Union[int, str]]) -> int: return 1
        if col:  # Keep this explanation with the branch
            answer = choose(1)
        costs = dict(
            cpu=1,  # per minute
        )
        invalid_kwargs = {"class": 1, "b": 2, "c": 3}
        duplicate_keys = {"a": 1, "a": 2, "b": 3}
        unpacked = {"a": 1, "b": 2, "c": 3, **costs}
        ''')
    issues = _check(src)
    assert _rules(issues) == {"lhs-assignment-annotation", "closing-bracket", "nested-generics"}
    assert all(i.category == "manual" for i in issues) and "[manual]" in str(issues.summary())
    assert "[safe-fix: 1, manual: 1]" in str(_check("a = 1; b = 2\ntry: a = 1; b = 2\nexcept Exception: pass\n").summary())
    assert _fix('s = "a;b"; print(s);') == 's = "a;b"\nprint(s);'
    assert _fix("url = 'https://fast.ai'; print(url)") == "url = 'https://fast.ai'\nprint(url)"
    branch = "if x: a(); b()\nelse: c(); d()"
    assert _fix(branch) == branch
    fixed = _fix(src)
    assert fixed == src
    ns = _run(fixed)
    assert ns["Item"](3).kind == "constant" and ns["answer"] == 1
    assert ns["text"] == "\n    SELECT id\n            id\n            FROM t"
    assert _rules(_check("for k, v in {\n    'a': 1,\n}.items(): keep(k)\ndef f(\n    a: int,\n) -> int:\n    return a\n")) & {"single-statement-body"} == set()
    assert _check("def g(a):\n\n    b = a\n    return b\n") == []
    assert "inefficient-multiline-signature" in _rules(_check("def g(\n    a,\n    b):\n\n    return a + b\n"))


def test_split_string_literal_reports_uncommented_multiline_strings_without_autofixing():
    src = _source(r'''
        WARN = (
            # This comment precedes the literals, rather than separating them.
            'Large code write in clikernel exec. '
            'Check for bloat and duplication.'
        )
        BSLASH = 'alpha ' \
            'beta'
        def build(n):
            return (
                f'got {n} items '
                'total'
            )
        ''')
    issues = _check(src)
    assert _rules(issues) == {"split-string-literal", "closing-bracket"}
    assert [i.lineno for i in issues if i.rule == "split-string-literal"] == [3, 6, 10]
    assert _fix(src, ["split-string-literal"]) == src
    protected = _source('''
        PAT = (
            r'foo'  # match foo
            r'bar'  # match bar
        )
        TRAIL = (
            'foo '
            'bar'  # keep me
        )
        KEPT = (  # chkstyle: ignore-node
            'leave '
            'split'
        )
        # chkstyle: ignore
        IGNORED = (
            'also '
            'split'
        )
        ''')
    assert not ({"split-string-literal", "inefficient-multiline-expression"} & _rules(_check(protected)))


def test_width_decisions_distinguish_code_from_literal_and_comment_tokens():
    for width in (80, 81):
        src = f"if {'x' * width}:\n    return_value = {'y' * 40}\n"
        assert ("single-statement-body" in _rules(_check(src))) == (width == 80)
        fixed = _fix(src, ["single-statement-body"])
        assert fixed == (src.replace(":\n    ", ": ") if width == 80 else src)
    src = f"a = '{'x' * 180}'\nb = f'prefix {{x}} {'y' * 180}'\nc = 1 # {'z' * 220}\n{'v' * 161} = 'x' # comment\n"
    res = _check(src)
    assert [(v.rule, v.lineno) for v in res] == [("line-too-long", 4)]
    assert "3: c = 1" in str(res.view(before=1)) and "1 issue(s)" in repr(res) and "By rule:" in str(res.summary())
    wide = _source('''
        result = send({
            'client_id': client['client_id'], 'redirect_uri': redirect_uri, 'response_type': 'code',
            'scope': ' '.join(scopes), 'access_type': 'offline', 'prompt': 'consent',
            'include_granted_scopes': 'true', 'code_challenge': challenge,
            'code_challenge_method': 'S256', 'state': state})
        ''')
    fixed = _fix(wide)
    assert "dict(client_id=client['client_id']" in fixed and _check(fixed) == []
    assert all(len(line) <= 140 for line in fixed.splitlines())
    str_d = f"cfg = {{'alpha': 'a' * 200, 'beta': '{'x' * 130}', 'gamma': 3}}\n"
    assert "dict(alpha=" in _fix(str_d, ["dict-literal"]) and _check(_fix(str_d, ["dict-literal"])) == []
    unsplittable = f"cfg = {{'alpha': 'a' * 200, 'beta': {' + '.join(['very_long_name'] * 10)}, 'gamma': 3}}\n"
    assert _fix(unsplittable, ["dict-literal"]) == unsplittable


def test_pragmas_and_generated_headers_protect_sources_from_checking_and_fixing():
    src = _source('''
        x: int = 1  # chkstyle: ignore
        # chkstyle: ignore
        y: int = 2
        # chkstyle: off
        z: int = 3
        # chkstyle: on
        registry = {  # chkstyle: ignore-node
            'a/b': lambda x: x,
            'c/d': lambda x: x * 2,
        }
        text = "chkstyle: off"
        answer: int = 4
        ''')
    assert [(v.rule, v.lineno) for v in _check(src)] == [("lhs-assignment-annotation", 12)]
    fixed = _fix(src)
    assert fixed == src.replace("answer: int", "answer")
    assert _check(fixed) == []
    generated = '"""' + "Module documentation. " * 15 + '"""\n# AUTOGENERATED! DO NOT EDIT! File to edit: ../nbs/core.ipynb.\nimport os\n'
    documented = '"""Pragmas:\n# chkstyle: skip\n"""\nanswer: int = 4\n'
    assert [(i.rule, i.lineno) for i in _check(documented)] == [("lhs-assignment-annotation", 4)]
    for name, content in (("generated.py", generated), ("skipped.py", "# chkstyle: skip\nnot valid Python(\n")):
        assert chkstyle.check_source(content, name) == []
        assert chkstyle.fix_source(content, name, {"all"}) == (content, 0)


def test_import_analysis_resolves_closures_annotations_exports_and_modern_scopes():
    assert _fix("import os; x = 1") == "x = 1"
    src = "def f():\r\n\timport os\r\n\timport sys\r\n\treturn os.name, sys.path"
    joined = _fix(src)
    assert joined == "def f():\r\n\timport os, sys\r\n\treturn os.name, sys.path"
    assert _fix(joined.replace(", sys.path", "")) == "def f():\r\n\timport os\r\n\treturn os.name"
    src = _source('''
        from typing import TYPE_CHECKING
        import os, sys, math, pathlib, json, re
        from collections import Counter
        if TYPE_CHECKING:
            import typing
        __all__ = ["Counter"]
        def outer():
            def inner(): return os.getcwd()
            return inner()
        f = lambda: sys.version_info
        xs = [math for math in range(3)]
        def typed(value: pathlib.Path, extra: "typing.Any") -> pathlib.Path:
            if (hit := json.loads("1")):
                match hit:
                    case 1: return value
            return value
        ''')
    assert [v.msg.split(" (hint:")[0] for v in _check(src) if v.rule == "unused-import"] == ["unused import: math, re"]
    fixed = _fix(src, ["unused-import"])
    assert "import os, sys, pathlib, json\n" in fixed and "unused-import" not in _rules(_check(fixed))
    assert _run(src)["xs"] == _run(fixed)["xs"] == [0, 1, 2]
    assert chkstyle.check_source("from .mod import foo\n", "pkg/__init__.py") == []


def test_source_segment_matches_the_stdlib_for_multiline_and_utf8_nodes():
    src = 'x = {"a": 1,\n     "é": [2, 3]}\ny = "ü"; z = f(1,\n  2)\n'
    ctx,_ = chkstyle.core._source_ctx('t.py', *chkstyle.core._split_source(src))
    for node in ast.walk(ctx.tree):
        if hasattr(node, "lineno"): assert chkstyle.core._get_source_segment(ctx, node) == ast.get_source_segment(src, node)
    src = 's = "a\u2028abcdefghij"\r\nx: int = 2; print(x)'
    assert _fix(src) == 's = "a\u2028abcdefghij"\r\nx = 2\r\nprint(x)'


def test_notebook_fix_preserves_ipython_commands_literal_text_and_diagnostic_locations():
    sources = ["v = %apl ⍳3\nx: int = 2", "files = !ls\ny: int = 3", "len??\nz: int = 4",
        "if ready:\n    v = %apl ⍳3\nx: int = 5", 'text = """literal\n%apl ⍳3\n"""\nx: int = 6',
        "!codex exec --json \\\n    -c key=val \\\n    'p' > out.jsonl\nz: int = 7", "%%bash\nls | wc -l", "# comment\n%%bash\nls | wc -l", "#| chkstyle: skip\nnot valid Python!\n",
        "import nbdev; nbdev.nbdev_export()", "import fastship; fastship.ship_export()",
        "x = load(); x", "x = load(); show(x)", "x = 1; y = 2; x", "a = 1; b = 2"]
    nb = _nb(sources)
    issues = chkstyle.check_nb(nb, "t.ipynb")
    assert "syntax-error" not in _rules(issues)
    assert [(v.cell_id, v.lineno) for v in issues if v.rule == "lhs-assignment-annotation"] == [
        ("cell0", 2), ("cell1", 2), ("cell2", 2), ("cell3", 3), ("cell4", 4), ("cell5", 4)]
    crlf = "v = %apl ⍳3\r\nx: int = 2\r\n"
    edit, error = _check_nb([crlf, "x = ("])
    (start, end), repl = edit.edit
    assert crlf[:start] + repl + crlf[end:] == "v = %apl ⍳3\r\nx = 2\r\n"
    assert (error.rule, error.cell_id, error.lineno) == ("syntax-error", "cell1", 1)
    assert chkstyle.fix_nb(nb, {"lhs-assignment-annotation", "single-statement-body", "semicolon"}, "t.ipynb")
    assert [c.source for c in nb.cells] == [s.replace(": int", "") for s in sources[:-3]] + ["x = load()\nshow(x)", "x = 1\ny = 2\nx", "a = 1\nb = 2"]
    assert chkstyle.check_nb(nb, "t.ipynb") == []
    before = [c.source for c in nb.cells]
    assert not chkstyle.fix_nb(nb, {"all"}, "t.ipynb") and [c.source for c in nb.cells] == before
    assert _rules(chkstyle.check_source("x = load(); x\n", "t.py")) == {"semicolon"}
    assert _rules(chkstyle.check_nb(_nb(["s = 'ship_export()'; y = 1", "def ship_export():\n    return 1"]), "t.ipynb")) == {"semicolon", "single-statement-body"}
    bpl_nb = new_nb([mk_cell('+/÷≢ 1 2 3')], meta={'kernelspec': {'language': 'bpl'}})
    assert chkstyle.check_nb(bpl_nb, "bpl.ipynb") == [] and not chkstyle.fix_nb(bpl_nb, {"all"}, "bpl.ipynb")


def test_notebook_imports_are_analyzed_as_an_exported_module_not_as_isolated_cells():
    used = _nb(["#| export\nimport os", "#| export\nhere: str = os.getcwd()"])
    assert chkstyle.fix_nb(used, {"all"})
    assert [c.source for c in used.cells] == ["#| export\nimport os", "#| export\nhere = os.getcwd()"]
    nb = _nb(["#| export\nimport os, sys, math\n", "import json\n", "print(sys.version_info)\n",
        dict(source="print(os.getcwd())\n", metadata={"nbdev": {"export": "true"}}),
        "from contextlib import nullcontext\nwith nullcontext(): pass\n", "#| exec_doc\nimport typing\nprint(typing.Any)\n",
        "#| export\n#| chkstyle: skip\nprint(math.pi)\n",
        "import nbdev; nbdev.nbdev_export()\n"])
    issues = chkstyle.check_nb(nb, "t.ipynb")
    assert [(v.rule, v.cell_id, v.lineno) for v in issues] == [
        ("exported-import-nonexport", "cell0", 2), ("mixed-imports", "cell4", 1)]
    assert "sys" in issues[0].msg and "cell1" in issues[0].msg
    assert "cell0:c:" in str(issues[0].view(lnhashs=True)) and "|" in str(issues[0].view(lnhashs=True))
    assert "cell4:c-" in str(issues[0].view(after=1, summary=True)) or "cell1:c-" in str(issues[0].view(after=1, summary=True))
    nb.cells[2].metadata = {"nbdev": {"export": "true"}}
    nb.cells[4].source = "from contextlib import nullcontext  # chkstyle: ignore\nwith nullcontext(): pass\n"
    assert chkstyle.check_nb(nb, "t.ipynb") == []
    nb.cells[0].source += "import collections\n"
    assert _rules(chkstyle.check_nb(nb, "t.ipynb")) == {"unused-import"}
    nb.cells.append(mk_cell("#| export\n_all_ = ['collections']\n", id="cell8"))
    assert chkstyle.check_nb(nb, "t.ipynb") == []
    mix = "note = '# chkstyle: off'\nimport os\nos.getcwd()\n"
    assert chkstyle.check_nb(_nb([mix]), "plain.ipynb") == []
    assert _rules(chkstyle.check_nb(_nb(["show_doc(int)\n", mix]), "sd.ipynb")) == {"mixed-imports"}
    skipped = _nb([dict(source="x: int = 1", metadata={"nbdev": {"chkstyle": "skip"}})])
    assert not chkstyle.check_nb(skipped, "index.ipynb") and not chkstyle.fix_nb(skipped, {"all"})
    assert chkstyle.check_nb(new_nb([mk_cell("# Title\n\n- skip_showdoc: true\n", "markdown"), mk_cell("#| export\nx = 1\n"), mk_cell(mix)]), "skip.ipynb") == []
    assert chkstyle.check_nb(new_nb([mk_cell("---\nskip_showdoc: true\n---\n", "raw"), mk_cell("#| export\nx = 1\n"), mk_cell(mix)]), "skip2.ipynb") == []
    ev_nb = _nb(["#| export\nimport sys\n", "#| eval: false\nimport os\n", "print(sys.version_info)\n", "import fastship; fastship.ship_export()\n"])
    ev_iss = chkstyle.check_nb(ev_nb, "ev.ipynb")
    assert len(ev_iss) == 1 and ev_iss[0].rule == "exported-import-nonexport" and "cell1" not in ev_iss[0].msg and "cell3" not in ev_iss[0].msg


def test_notebook_import_usage_tracks_the_original_node():
    cells = ["#| export\nimport sys\n", "print(sys.version_info)\n"]
    expected = _check_nb(cells)
    assert _rules(expected) == {"exported-import-nonexport"}
    assert _check_nb([*cells, "#| chkstyle: skip\nnot valid Python!\n"]) == expected
    repeated = ["#| export\nimport sys", "#| exec_doc\nimport sys\nprint(sys.version_info)"]
    assert _rules(_check_nb(repeated)) == {"unused-import"}


def test_notebook_narrative_tracks_lessons_in_document_order_not_cell_layout():
    intro = ["#| default_exp core\n", dict(cell_type="markdown", source="Introduction")]
    exported = "#| export\n" + "".join(f"x{i} = {i}\n" for i in range(24))
    extra = "#| export\ny = 1\n"
    lesson = [dict(cell_type="markdown", source="Use the helper."), "helper()\n"]
    rule = "long-implementation-run"
    cells = [*intro, exported, dict(cell_type="markdown", source="Prose alone"), extra,
        exported, *lesson, exported, extra]
    issues = _check_nb(cells)
    runs = issues.filter(lambda v: v.rule == rule)
    assert [(v.cell_id, v.lineno) for v in runs] == [("cell2", 2), ("cell8", 2)]
    assert "score 49 across 3 exported cells (cell2..cell5" in runs[0].msg and "score 25 across 2 exported cells (cell8..cell9" in runs[1].msg
    assert runs[0].context_ids == ("cell4", "cell5") and "cell4:c-" in str(runs[0].view(summary=True))
    assert "cell2:c:\n1: #| export" in str(runs[0].view())
    for gap in (["helper()\n"], [lesson[0], "import math\n"], [lesson[0], extra, lesson[1]]):
        assert rule in _rules(_check_nb([*intro, exported, *gap, extra]))
    setup = ["#| export\nimport math\n", "#| export\n", "#| hide\nhelper()\n", "#| chkstyle: skip\nhelper()\n"]
    assert rule not in _rules(_check_nb([*intro, exported, lesson[0], *setup, lesson[1], exported]))
    for prose in ("## Setup -", "#| chkstyle: skip\nExplanations", "#| echo: false"):
        assert rule in _rules(_check_nb([*intro, exported, dict(cell_type="markdown", source=prose), lesson[1], extra]))
    visible = dict(cell_type="markdown", source="## How to use # chkstyle: skip")
    assert rule not in _rules(_check_nb([*intro, exported, visible, lesson[1], extra]))
    assert _rules(_check_nb([*intro, "#| export\n# chkstyle: ignore\n" + "x = 1\n" * 24 + "y: int = 2\n"])) == {"lhs-assignment-annotation"}


def test_notebook_narrative_scores_structure_and_exempts_docs_and_non_narrative_notebooks():
    intro, rule = ["#| default_exp core\n"], "long-implementation-run"
    for helper in ("def f(): return 1\n", "async def f(): return await g()\n", "def f():\n    'Docs.'\n    import math\n    return math.pi\n"):
        for cells in (["#| export\n" + helper * 24], [dict(source=helper, metadata={"nbdev": {"export": "true"}})] * 24):
            assert rule not in _rules(_check_nb(intro + cells))
            assert rule in _rules(_check_nb(intro + cells + ["#| export\nx = 1"]))
    setup = "#| export\n" + "x = 1\n" * 23
    for body in ("if x: return 1", "if x:\n        return 1", "def g(): return 1"):
        assert rule in _rules(_check_nb([*intro, setup, "#| export\ndef f():\n    " + body]))
    cells = [*intro, "#| export\ndef a(): pass\ndef b(): pass\ndef c(): pass\ndef d(): pass\n",
        "#| export\n" + "x = 1\n" * 51, dict(cell_type="markdown", source="Examples"),
        "y = 1\n" * 11, "y # explain\n", "y\n", "y + 1\n"]
    issues = _check_nb(cells)
    assert _rules(issues) == {
        "too-many-defs", "long-exported-cell", "long-implementation-run", "long-example-cell", "comment-in-example", "example-run"}
    grouped = str(issues.view(0))
    assert grouped.count("cell1:c:") == 1 and "cell1]:2: [long-implementation-run]" in grouped and "cell1]:5: [too-many-defs]" in grouped
    assert grouped.index("[long-implementation-run]") < grouped.index("[too-many-defs]") and "cell2:c-" in grouped
    ex = [*intro, "#| exportd\ny\n", "show_doc(a)\n", "y\n", "show_doc(b)\n", "y\n", "y\n", "y\n"]
    assert "example-run" not in _rules(_check_nb(ex)) and "example-run" in _rules(_check_nb([*ex, "y\n"]))
    priv = "#| export\n" + "".join(f"def _h{i}(): return {i}\n" for i in range(4)) + "def pub(): return 1\n"
    assert "too-many-defs" not in _rules(_check_nb([*intro, priv]))
    over = _check_nb([*intro, priv + "def _extra(): return 0\n"]).filter(lambda v: v.rule == "too-many-defs")
    assert len(over) == 1 and over[0].lineno == 7 and "weighted 3.5" in over[0].msg
    assert "too-many-defs" in _rules(_check_nb([*intro, "#| export\n" + "def _a():\n    return 1\n" * 2 + "def __x__(): return 1\ndef __y__(): return 2\n"]))
    logical = [*intro, '#| export\ndef f():\n    """' + "- Documentation.\n" * 60 + '"""\n    return 1\n',
        dict(cell_type="markdown", source="A literal is one unit"), 'ask("""' + "line\n" * 15 + '""")\n']
    assert _check_nb(logical) == []
    assert _check_nb(["y # explain\n"]) == []
    assert _rules(_check_nb(["y # explain\n"], "index.ipynb")) == {"comment-in-example"}


def test_cli_combines_user_project_config_traverses_sources_and_overrides_fix_selection(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    _write(tmp_path, "xdg/chkstyle/config.toml", 'skip_paths = ["_proc"]\nignore = ["lhs-assignment-annotation"]\n')
    root = tmp_path / "proj"
    _write(root, "pyproject.toml", '''
        [tool.chkstyle]
        skip_paths = ["gen"]
        skip-path-re = "_modidx.py"
        ignore = ["semicolon"]
        fix = ["dict-literal"]
        ''')
    src = 'x: int = 1\ndata = {"a": 1, "b": 2, "c": 3}\na = 1; b = 2\n'
    _write(root, ".gitignore", "ignored/\n")
    files = {name: _write(root, name, src) for name in ("_proc/t.py", "gen/t.py", "ignored/t.py", "pkg/_modidx.py", "pkg/a.py")}
    (root / "pkg/link.py").symlink_to(files["ignored/t.py"])
    nb_path = root / "pkg/t.ipynb"
    write_nb(_nb([src]), nb_path)
    monkeypatch.chdir(tmp_path)
    assert chkstyle.main(["chkstyle", "--fix", "proj/pkg"]) == 0
    assert chkstyle.main(["chkstyle", "--fix", "proj"]) == 0
    assert files["pkg/a.py"].read_text() == src.replace('{"a": 1, "b": 2, "c": 3}', "dict(a=1, b=2, c=3)")
    assert "data = dict(" in "".join(json.loads(nb_path.read_text())["cells"][0]["source"])
    for name in ("_proc/t.py", "gen/t.py", "ignored/t.py", "pkg/_modidx.py"): assert files[name].read_text() == src
    capsys.readouterr()
    assert chkstyle.main(["chkstyle", "--fix", "--fix-rule", "lhs-assignment-annotation", "--skip-path", "_proc",
        "--skip-path-re", "^never$", "proj"]) == 1
    for name in ("gen/t.py", "pkg/_modidx.py"): assert files[name].read_text() == src.replace("x: int", "x")
    for name in ("_proc/t.py", "ignored/t.py"): assert files[name].read_text() == src
    out = capsys.readouterr().out
    assert "gen/t.py" in out and "pkg/_modidx.py" in out and "_proc/t.py" not in out and "ignored/t.py" not in out and "link.py" not in out
    assert "lhs-assignment-annotation" not in _rules(chkstyle.check_notebook(str(nb_path)))
    other = _write(tmp_path, "other/m.py", "import os\na = 1; b = 2\n")
    _write(tmp_path, "off/pyproject.toml", "[tool.chkstyle]\ndisabled = true\n")
    _write(tmp_path, "off/x.py", "a = 1; b = 2\n")
    capsys.readouterr()
    assert chkstyle.main(["chkstyle", "--summary", "proj", "other", "off"]) == 1
    out = capsys.readouterr().out
    assert "By rule:" in out and "By path:" in out and "other" in out and "off" not in out
    assert "unused-import" in out and "[risky-fix]" in out and "[safe-fix]" in out
    capsys.readouterr()
    assert chkstyle.main(["chkstyle", "--fix", "--summary", "other"]) == 1
    assert other.read_text() == "import os\na = 1\nb = 2\n"
    out = capsys.readouterr().out
    assert "1 violation(s) in 1/1 file(s) (risky-fix: 1)" in out and "By file:" not in out
    assert chkstyle.main(["chkstyle", "--context", "0", "other"]) == 1
    assert "1: import os" in capsys.readouterr().out
    capsys.readouterr()
    assert chkstyle.main(["chkstyle", "--fix", "--fix-rule", "unused-import", "--summary", "other"]) == 0
    assert "0 violations in 1 file(s)" in capsys.readouterr().out
    crlf = tmp_path / "other/crlf.py"
    crlf.write_bytes(b'def f(x):\r\n    """Wrap\r\n    here."""\r\n    if x:\r\n        return 1\r\n')
    issue = next(i for i in chkstyle.check_file(crlf) if i.rule == 'hard-wrapped-docstring')
    (a,b),_ = issue.edit
    assert crlf.read_bytes()[a:b] == b'"""Wrap\r\n    here."""'
    assert chkstyle.fix_file(str(crlf), chkstyle.SAFE_FIX_RULES)
    assert crlf.read_bytes() == b"def f(x):\r\n    'Wrap here.'\r\n    if x: return 1\r\n"
    _write(tmp_path, "pyproject.toml", '[project]\nrequires-python = "==3.13.*"\n[tool.uv.workspace]\nmembers = ["./*"]\n')
    for name, req, rc in (("p311", ">=3.11", 1), ("p311_cap", ">=3.11,<3.13", 1), ("p312", ">=3.12", 0), ("no_toml", None, 1)):
        if req: _write(tmp_path, f"{name}/pyproject.toml", f'[project]\nrequires-python = "{req}"\n')
        (tmp_path / name / ".git").mkdir(parents=True, exist_ok=True)
        _write(tmp_path, f"{name}/a.py", 'msg = f"{d["a"]}"\n')
        assert chkstyle.main(["chkstyle", str(tmp_path / name)]) == rc
    assert chkstyle.main(["chkstyle", str(tmp_path / "no_toml/a.py")]) == 1

    _write(tmp_path, "ign/pyproject.toml", '[tool.chkstyle]\nignore = ["closing-bracket", "inefficient-multiline-expression"]\n')
    ign_py = _write(tmp_path, "ign/a.py", "def f():\n    c = Card(\n            Ul(1),\n            header=add\n            )\n")
    assert chkstyle.main(["chkstyle", "--fix", "--fix-rule", "all", str(tmp_path / "ign")]) == 0
    assert ign_py.read_text() == "def f():\n    c = Card(\n        Ul(1),\n        header=add\n    )\n"
    assert "closing-bracket" in _rules(chkstyle.check_path(ign_py)) and chkstyle.fix_path(ign_py, chkstyle.SAFE_FIX_RULES)
    big = _write(tmp_path, "other/big.py", "d = {\n" + "".join(f'    "k{i}": {i},\n' for i in range(18)) + "}\n")
    capsys.readouterr()
    assert chkstyle.main(["chkstyle", str(big)]) == 1
    assert "... (10 lines omitted)" in capsys.readouterr().out
    _write(tmp_path, "ns/pyproject.toml", '[tool.chkstyle]\nnb-narrative-skip = ["ship/ui", "17_landing.ipynb"]\n')
    narr_nb = _nb(["#| default_exp ui\n", "#| export\na = 1; b = 2\n", "#| export\n" + "\n".join(f"x{i} = {i}" for i in range(26)) + "\n"])
    (tmp_path / "ns/ship/ui").mkdir(parents=True)
    write_nb(narr_nb, tmp_path / "ns/ship/17_landing.ipynb")
    write_nb(narr_nb, tmp_path / "ns/ship/ui/01_home.ipynb")
    write_nb(narr_nb, tmp_path / "ns/ship/00_core.ipynb")
    capsys.readouterr()
    assert chkstyle.main(["chkstyle", "--show-rule", str(tmp_path / "ns")]) == 1
    ns_out = capsys.readouterr().out
    assert "17_landing.ipynb:cell[cell1]:2: [semicolon]" in ns_out and "17_landing.ipynb" not in ns_out.replace("17_landing.ipynb:cell[cell1]:2: [semicolon]", "")
    assert "01_home.ipynb:cell[cell1]:2: [semicolon]" in ns_out and "long-implementation-run" in ns_out and "00_core.ipynb" in ns_out


def test_hard_wrapped_docstrings():
    src = _source(r'''
        """Module line one
        line two.

        a|b
        -|-
        1|2
        """
        def ok():
            """Summary.

            ```py
            not
            joined
            ```
            """
            return 1
        def wrapped():
            r"""Return \n path
            from x."""
            return 2
        def with_comment():
            """Line one
            line two."""  # keep
            return 3
        ''')
    assert [v.lineno for v in _check(src) if v.rule == "hard-wrapped-docstring"] == [1, 18, 22]
    fixed = _fix(src)
    assert '"""Module line one line two.\n\na|b\n-|-\n1|2\n"""' in fixed
    assert _run(fixed)["wrapped"].__doc__ == r"Return \n path from x." and "\"\"\"Return" not in fixed
    assert 'Line one\n    line two."""  # keep' in fixed
    assert _rules(_check_nb(["def f():\n    '''One\n    two.'''\n    return 1\n"])) == {"hard-wrapped-docstring"}

    escaped = _source(r'''
        def f():
            """
            Read the
            following list:

            \x2d one
            \x2d two
            """
        ''')
    assert _fix(escaped) == escaped.replace("the\n    following", "the following")


def test_long_loop_smell():
    body = "    x += i\n" * 19 + "\n    # note\n    x += i\n"
    src = f"for i in items:\n{body}while x < 0:\n{body}    x += 1\nfor i in items:  # chkstyle: ignore\n{body}    x += 2\n"
    assert "long-loop" not in _rules(_check(src))
    loop, = chkstyle.source_issues(src, "t.py", smells=True)
    assert loop.rule == "long-loop" and "while x < 0:" in loop.lines and "    x += 1" in loop.lines


def test_cognitive_complexity_boundary_and_nested_function():
    guard = "    if x: return\n"
    src = "def ok(x):\n" + guard * 25 + "def outer():\n    async def high(x):\n" + textwrap.indent(guard * 26, "    ")
    assert "cognitive-complexity" not in _rules(_check(src))
    issues = chkstyle.source_issues(src, "t.py", smells=True)
    assert [i.lineno for i in issues if i.rule=="long-function"] == [28]
    by_line = {i.lineno:i for i in issues if i.rule=="cognitive-complexity"}
    assert set(by_line)=={27,28}
    outer,high = by_line[27],by_line[28]
    assert "high has cognitive complexity 26" in high.msg
    for issue,points in [(outer, "+2"), (high, "+1")]:
        assert any(points in line and "if x: return" in line for line in issue.compact().splitlines())

def test_smells_group_by_function_and_respect_opt_outs(tmp_path, capsys):
    py = _write(tmp_path, 'records.py', r'''
        def records(raw):
            rows = []
            for record in raw.split('\0'):
                if not record: continue
                code,path = record[:2],record[3:]
                rows.append((code, path))
            return rows

        def name(path):
            def first(s): return s.split('/')[0]
            return first(path.replace('\\', '/'))
    ''')
    nb = _nb(["def tidy(s): return re.sub(' +', ' ', s.replace('_', ' '))", "a = 1; b = 2", "def draw(x, y, w, h, color, label): pass"])
    write_nb(nb, tmp_path/'names.ipynb')
    args = ['chkstyle', '--smells', '--show-rule', str(tmp_path)]
    assert chkstyle.main(args) == 0
    out = capsys.readouterr().out
    assert out.count('[accumulator-loop]') == 1 and out.count('[data-munging]') == 2
    assert "code,path = record[:2],record[3:]" in out and "if not record:" not in out
    acc = next(i for i in chkstyle.source_issues(py.read_text(), py.name, smells=True) if i.rule == "accumulator-loop")
    assert "if not record:" not in acc.preview() and "if not record:" in acc.view() and "rows.append" in acc.view()
    assert 'names.ipynb:cell[cell0]' in out and '[semicolon]' not in out
    assert chkstyle.main([*args, '--ignore', 'data-munging', '--skip-path', py.name]) == 0
    out = capsys.readouterr().out
    assert '[accumulator-loop]' not in out and '[data-munging]' not in out
    assert chkstyle.main([*args, '--summary'])==0
    summary = capsys.readouterr().out
    assert 'design: 3' in summary and 'maintainability: 1' in summary
    assert chkstyle.main([*args, '--group', 'maintainability'])==0
    out = capsys.readouterr().out
    assert '[long-parameter-list]' in out and '[accumulator-loop]' not in out and '[data-munging]' not in out

def test_accumulator_loop_skips_exits_side_effects_and_non_append_uses():
    cases = [
        "if not x: break\n    r.append(x)", "if x < 0: return r\n    r.append(x)", "if x < 0: raise ValueError\n    r.append(x)",
        "if r and r[-1] == x: continue\n    r.append(x)", "r.extend(x) if isinstance(x, list) else r.append(x)",
        "out[x] = x\n    r.append(x)", "obj.last = x\n    r.append(x)", "total += x\n    r.append(x)"]
    for body in cases:
        src = f"def f(items, out, obj, total):\n    r = []\n    for x in items:\n        {body.replace(chr(10), chr(10) + '    ')}\n"
        assert not [i for i in chkstyle.source_issues(src, 'a.py', smells=True) if i.rule == 'accumulator-loop'], body
    later = "def f(items):\n    r = []\n    for x in items: r.append(x)\n    r.append(0)\n"
    assert not [i for i in chkstyle.source_issues(later, 'a.py', smells=True) if i.rule == 'accumulator-loop']
    kept = _source('''
        def kept(items):
            rows = []
            for x in items:
                rec = dict(v=x)
                for y in range(2):
                    if y: break
                rec['n'] = x
                rows.append(rec)
            return rows
    ''')
    acc = [i for i in chkstyle.source_issues(kept, 'a.py', smells=True) if i.rule == 'accumulator-loop']
    assert len(acc) == 1 and 'build rows' in acc[0].msg

def test_metrics_link_exports_across_cells_but_not_examples(tmp_path, capsys):
    nb = _nb(["#| default_exp sample",
        "#| export\nimport math\ndef _read(x, strict=False, mode='a'):\n    if strict: return x, mode\ndef _keep(x, k=1): return x + k\ndef _cb(x, k=1): return x + k",
        "#| export\ndef first(x): return _read(x, True, 'b'), _keep(x, 2), _cb(x, 2)",
        "#| export\ndef last(x): return _read(x, strict=True, mode='c')",
        "_read(1)\n_keep(1, 3)\nf = _cb\ndef demo(a, b, c, d, e, f): pass",
        "#| chkstyle: skip\ndef skipped(): pass"])
    write_nb(nb, tmp_path/'sample.ipynb')
    write_nb(_nb(['import sample']), tmp_path/'math.ipynb')
    rows = {r['name']:r for r in chkstyle.metrics(tmp_path)}
    assert rows['sample']['cycle_size']==0 and rows['sample']['fan_out']==0
    assert 'skipped' not in rows and rows['_read']['cell_id']=='cell1' and rows['demo']['example']==1
    assert rows['_read']['constant_options']==1 and rows['_read']['impact_score']==3 and rows['_read']['unused_defaults']==0
    assert rows['_keep']['unused_defaults']==1 and rows['_keep']['call_sites']==1 and rows['_cb']['unused_defaults']==0
    assert chkstyle.main(['chkstyle', '--metrics', '--group', 'design', str(tmp_path)])==0
    selected = {r['name']:r for r in csv.DictReader(capsys.readouterr().out.splitlines())}
    assert selected['_read']['constant_options']=='1' and selected['_read']['unused_defaults']=='0' and 'impact_score' not in selected['_read']
    assert selected['first']['constant_options']=='0' and selected['last']['cell_id']=='cell3' and selected['_read']['test']=='0'
    assert chkstyle.main(['chkstyle', '--smells', str(tmp_path)])==0
    report = capsys.readouterr().out
    assert 'strict=True' in report and '_keep: k always supplied' in report and '_read: strict' not in report and '_cb:' not in report
    assert 'cell2:2' in report and 'cell3:2' in report and 'demo' not in report

def test_fastship_ship_path_tutorials_cycles_and_test_flag(tmp_path, capsys):
    assert [chkstyle.review._is_test_path(p) for p in ('demo/test.py', 'ship/00_test.ipynb', 'ship/03a_test.ipynb',
        'tests/helpers.py', 'tests/__init__.py', 'conftest.py', 'a_test.ipynb')] == [False, False, False, True, True, True, True]
    for f, txt in [('pyproject.toml', '[project]\nname = "demo"\n[tool.fastship]\n'), ('demo/__init__.py', ''),
            ('demo/sub/__init__.py', ''), ('demo/core.py', 'from demo.sub.ext import ok\n'), ('site/ship.toml', 'ship-path = "docs"\n')]:
        _write(tmp_path, f, txt)
    smelly = "def f(a, b, c, d, e, f): return a"
    for f, cells in [('ship/01_ext.ipynb', ['#| default_exp sub.ext', '#| export\ndef ok(): return 1']),
            ('disabled/99_old.ipynb', ['#| default_exp sub.old', '#| export\nfrom demo.core import ok\ndef old(): return ok()']),
            ('ship/tutorial.ipynb', [smelly]), ('tools/script.ipynb', [smelly]), ('site/docs/guide.ipynb', [smelly]), ('site/util.ipynb', [smelly])]:
        (tmp_path/f).parent.mkdir(parents=True, exist_ok=True)
        write_nb(_nb(cells), tmp_path/f)
    by_file = {(Path(r['path']).relative_to(tmp_path).as_posix(), r['kind']):r for r in chkstyle.metrics(tmp_path)}
    assert by_file[('demo/__init__.py', 'package')]['cycle_size']==0 and by_file[('demo/__init__.py', 'package')]['test']==0
    assert (by_file[('ship/tutorial.ipynb', 'function')]['example'], by_file[('tools/script.ipynb', 'function')]['example']) == (1, 0)
    assert (by_file[('site/docs/guide.ipynb', 'function')]['example'], by_file[('site/util.ipynb', 'function')]['example']) == (1, 0)
    assert chkstyle.main(['chkstyle', '--smells', str(tmp_path)])==0
    out = capsys.readouterr().out
    assert 'tools/script.ipynb' in out and 'ship/tutorial.ipynb' not in out and 'Package cycle' not in out

def test_nested_builder_call_formats_trees_and_coexists_with_multiline_checks():
    src = _source('''
        page = Card(Stack(H2('Profile'), Field('Name', Input(name='name', id='profile-name')), Cluster(Btn('Save'), Btn('Cancel', variant='secondary'))))
        form = Form(Field('Email', Input(type='email', name='email')), Btn('Sign in', type='submit'), hx_post=signin, stack=True)
        chained = Form(hx_post=signin, stack=True)(Field('Email', Input(type='email', name='email')), Btn('Sign in', type='submit'))
        multi_fn = Form(
            hx_post=signin,
            cls='very-long-class-name', id='signin-form')(Field('Email', Input(type='email', name='email')), Btn('Sign in', type='submit'))
        wide = Div(Btn('Save'), Btn('Cancel'), cls='very-long-class-name-1', id='very-long-id-name-2', data_x='very-long-attr-name-3', hx_post='/save')
        short = Card(
            H2('Hi'),
            P('Yo'))
        keep_low = api_call(render_a(1), render_b(2), extra_arg='long-enough-to-exceed-one-hundred-characters-on-one-line')
        keep_chain_low = make_el(cls='card')(H2('Profile'), Field('Name', Input(name='name', id='profile-name')), Btn('Save'))
        keep_kw = Btn('Save changes to profile', icon=Lucide('check'), variant='secondary', cls='wide-action-button')
        keep_wrap = P(I('Loading is delayed by one full second to demonstrate an aria-busy spinner in the preview.'))
        keep_arg = test_eq(to_xml(Morph('#status', P('ok'))), to_xml(HxPartial(P('ok'), hx_target='#status', hx_swap='innerMorph')))
        commented = Card(H2('Title'), P('Some longer text inside a commented card builder line'), Btn('Save'))  # keep
        ''')
    assert [v.lineno for v in _check(src) if v.rule == "nested-builder-call"] == [1, 2, 3, 6, 7, 16]
    fixed = _fix(src)
    assert _source('''
        page = Card(
            Stack(
                H2('Profile'),
                Field('Name', Input(name='name', id='profile-name')),
                Cluster(Btn('Save'), Btn('Cancel', variant='secondary'))))
        form = Form(
            Field('Email', Input(type='email', name='email')),
            Btn('Sign in', type='submit'),
            hx_post=signin, stack=True)
        chained = Form(hx_post=signin, stack=True)(
            Field('Email', Input(type='email', name='email')),
            Btn('Sign in', type='submit'))
        multi_fn = Form(
            hx_post=signin,
            cls='very-long-class-name', id='signin-form')(
                Field('Email', Input(type='email', name='email')),
                Btn('Sign in', type='submit'))
        wide = Div(
            Btn('Save'),
            Btn('Cancel'),
            cls='very-long-class-name-1', id='very-long-id-name-2', data_x='very-long-attr-name-3',
            hx_post='/save')
        short = Card(H2('Hi'), P('Yo'))
        ''') in fixed
    assert "commented = Card(H2('Title'), P('Some longer text inside a commented card builder line'), Btn('Save'))  # keep\n" in fixed
    assert [v.rule for v in _check(fixed)] == ["nested-builder-call"]
    assert "single-statement-body" not in _rules(_check(
        "def view(signin):\n    return Form(Field('Email', Input(type='email', name='email')), Btn('Sign in', type='submit'), hx_post=signin, stack=True)\n"))

    leaf_p = 'x = P("You can get the ratings here from this very long paragraph text:", A("Download", href="/download_db"))\n'
    assert _check(leaf_p) == []
    titled = 'x = Titled("My Page Title", H1("Hello there everyone"), P("Welcome to the site", cls="long-class-name-here-for-testing"))\n'
    assert _fix(titled) == 'x = Titled("My Page Title",\n    H1("Hello there everyone"),\n    P("Welcome to the site", cls="long-class-name-here-for-testing"))\n'
    hang = "def f():\n    return Main(H1('Hi'),\n                               Div(H2('Sub'), P('Body text here'), cls='wide-card-body-class'),\n                               cls='container')\n"
    assert _fix(hang, ["all"]) == "def f():\n    return Main(H1('Hi'),\n        Div(H2('Sub'), P('Body text here'), cls='wide-card-body-class'),\n        cls='container')\n"
    seq = "app, rt = fast_app(pico=False, hdrs=(\n    Meta(charset='UTF-8'),\n    Meta(name='viewport', content='width=device-width, initial-scale=1.0'),\n    Script(src='https://cdn.tailwindcss.com')))\n"
    assert _check(seq) == []


def test_py312_string_rule():
    bad = [
        'a = f"{d["a"]}"\n', "b = f'{d['a']}'\n", 'c = f"{f"{x}"}"\n', 'e = f"""{d["""a"""]}"""\n',
        'g = f"{"\\n".join(xs)}"\n', 'h = f"{1 + \\\n 2}"\n', 'i = f"{\n x\n}"\n', 'j = f"""{x # note\n}"""\n',
        'k = f"{f\'a\\nb\'}"\n', 'm = f"{f\'\'\'a\nb\'\'\'}"\n', 'n = f"{x:{d["a"]}}"\n', 'p = f"{1:{\'\\n\'}}"\n']
    for src in bad: assert "py312-string" in _rules(_check(src)), src
    ok = [
        'a = f"{d[\'a\']}"\n', 'b = f"""{d["a"]}"""\n', 'c = f"""hello\n{x}\nworld"""\n', 'e = f"""{\n x\n}"""\n',
        'g = f"{ {1: 2} }"\n', 'h = f"{x:10s}"\n', 'i = f"{1:\\n>3}"\n', 'j = f"{f\'{x:10s}\'}"\n', 'k = f"{d["a"]}"  # chkstyle: ignore\n']
    for src in ok: assert "py312-string" not in _rules(_check(src)), src
    nested = '''msg = f"""{labels[f'{value:{width}}'] +
    row["""suffix"""]:{width}}"""'''
    issue, = [i for i in _check(nested) if i.rule == "py312-string"]
    assert issue.lineno == 1 and "quote reuse in f-string expression" in issue.msg



def test_closer_alignment_barrels_tables_and_return_generics():
    chained = 'xs = (\n    "a".splitlines(\n        keepends=True\n    ),\n)\n'
    assert _fix(chained, ["all"]) == 'xs = ("a".splitlines(keepends=True),)\n'
    two_t = "hdrs = (\n    SortableJS('.s'),\n    MarkdownJS('.m'),\n)\n"
    assert _fix(two_t, ["closing-bracket"]) == "hdrs = (\n    SortableJS('.s'),\n    MarkdownJS('.m'))\n"
    one_t = "x = (\n    f(1),\n)\n"
    assert _fix(one_t, ["closing-bracket"]) == "x = (\n    f(1),)\n"
    sub = 'x = d[\n    key,\n]\n'
    for rules in (["closing-bracket"], ["inefficient-multiline-expression"], ["all"]):
        assert ast.dump(ast.parse(_fix(sub, rules))) == ast.dump(ast.parse(sub))
    star_ret = 'def f(xs):\n    return *xs, Div(\n        hx_get="/more",\n        hx_swap="afterend",\n    )\n'
    assert _fix(star_ret, ["all"]) == 'def f(xs): return *xs, Div(hx_get="/more", hx_swap="afterend")\n'
    assert chkstyle.check_source("from os import path\nfrom sys import argv\n", "pkg/barrel.py") == []
    assert "unused-import" in _rules(chkstyle.check_source("from os import path\nx = 1\n", "pkg/mod.py"))
    comm_src = _source("""
        app = FastHTML(before=bware,
           # first comment
           exc={404: f},
           hdrs=(p,
                 # nested comment
                 SortableJS('.s')))
        """)
    assert _fix(comm_src, ["continuation-indent"]) == _source("""
        app = FastHTML(before=bware,
            # first comment
            exc={404: f},
            hdrs=(p,
                # nested comment
                SortableJS('.s')))
        """)
    tbl = "d = {\n    'a':   1,\n    'bb':  2,\n    'ccc': 3}\n"
    assert _check(tbl) == []
    pad2 = 'd = {\n    "a":    1,\n    "bb":   "keep  spaces"}\n'
    assert _fix(pad2, ["inefficient-multiline-expression"]) == 'd = {"a": 1, "bb": "keep  spaces"}\n'
    ret_g = "def step(grid: list[list[int]]) -> list[list[int]]: return grid\n"
    assert _fix(ret_g, ["nested-generics"]) == "def step(grid: list[list]) -> list[list]: return grid\n"
    wrapped = 'def step(xs: Annotated[list[int], tags[a[b]]]) -> typing.Annotated[list[list[int]], "rows", tags[a[b]]]: return xs\n'
    assert [i.rule for i in _check(wrapped)] == ["nested-generics"]
    assert _fix(wrapped, ["nested-generics"]) == wrapped.replace("list[list[int]]", "list[list]")
    assert "continuation-indent" in chkstyle.SAFE_FIX_RULES and "inefficient-multiline-expression" in chkstyle.SAFE_FIX_RULES
    assert chkstyle.RISKY_FIX_RULES == {"unused-import"}
    assert chkstyle.check_source("from . import admin\nfrom .app import app\n__all__ = ['app']\n", "pkg/setup_app.py") == []
    split_call = 'def f():\n    return Response(\n        "Version is outdated. "\n        "Please upgrade",\n        status_code=426)\n'
    assert 'outdated. " "Please' not in _fix(split_call, ["all"]) and "split-string-literal" in _rules(_check(_fix(split_call, ["all"])))
    assert _fix("d = dict(  prod=1,\n    dev=2  )\n", ["inefficient-multiline-expression"]) == "d = dict(prod=1, dev=2)\n"
    long_d = 'd = {\n    "name": "Pol Alvarez",\n    "headshot": "/static/pol.jpg",\n    "quote": "' + "a" * 200 + '",\n    "title": "Engineer"}\n'
    assert _check(_fix(long_d, ["all"])) == [] and "dict(name=" in _fix(long_d, ["all"])
    prose = "x = P(Small('New here? Read the ', A('tutorials', href='/tutorials'), ', or ask on ', A('Discord', href='/discord', target='_blank'), '.'))\n"
    assert _check(prose) == []
    inner_ml = "def f(insts):\n    rows = [Btn(Cluster(Strong(f'#{i.id} {i.name}'), Code(i.vid or 'x'), Small(i.host or 'x', cls='text-muted'), cls='gap-2'),\n        _ibadge(i), cls='justify-between') for i in insts]\n"
    fixed_ml = _fix(inner_ml, ["nested-builder-call"])
    assert "rows = [Btn(\n        Cluster(\n            Strong(" in fixed_ml and _check(fixed_ml) == []
    assert chkstyle.check_source('from .server import app\nimport uvicorn\nif __name__ == "__main__": uvicorn.run("pkg.main:app")\n', "pkg/main.py") == []
    tight_rows = "exp = [['usage_1', i1.id, cid1, BW, 150_000-2**17, _to_billable(BW, 150_000-2**17), T],\n    ['usage_1', i1.id, cid1, CPU, 555, _to_billable(CPU, 555), T],\n    ['usage_1', i1.id, cid1, RAM, 2**30*30.0, _to_billable(RAM, 2**30*30.0), T]]\n"
    assert _check(tight_rows) == []
    nested_d = "def f(a):\n    return dict(title=truncstr(f'Err: {a}', 256), color=15158332,\n        fields=[dict(name='User', value=str(a or '-'), inline=True),\n            dict(name='Route', value=truncstr(f'{a.method} {a.url.path}?{a.url.query or \"\"}', 1024), inline=True),\n            dict(name='Ref', value=str(a.headers.get('referer') or '-'), inline=True)],\n        footer=dict(text=dt.now().strftime('%b %d')))\n"
    assert _check(nested_d) == []
    multi_t = "d = dict(\n    A=[(1, 2)],\n    Other=[\n        ('fireworks_ai/qwen', 'Qwen 4 Max'),\n        ('fireworks_ai/mini', 'MiniMax Flash'),\n        ('fireworks_ai/kimi', 'Kimi Pro'),\n        ('fireworks_ai/glm', 'GLM 5.3'),\n        ('fireworks_ai/ds', 'DeepSeek Flash')])\n"
    fixed_mt = _fix(multi_t, ["inefficient-multiline-expression"])
    assert all(len(l) <= 140 for l in fixed_mt.splitlines()) and _check(fixed_mt) == []
