# fastaistyle

```bash
pip install fastaistyle
```

A style checker that enforces the [fast.ai coding style](https://docs.fast.ai/dev/style.html)—a compact, readable approach to Python that keeps more code visible on screen and reduces cognitive load.

## Why This Style?

Most style guides optimize for the wrong thing. They add vertical space, mandate verbose names, and scatter related code across many lines. The result? You see less code at once, which means more scrolling, more context-switching, and more mental effort to understand what's happening.

The fast.ai style takes a different approach, rooted in decades of experience with APL, J, K, and scientific programming. The core insight comes from Kenneth Iverson: **"brevity facilitates reasoning."**

### Your Brain Can Only Hold So Much

When you're reading code, your working memory is limited. If a function spans 50 lines, you can't see the whole thing at once. You scroll down, forget what was at the top, scroll back up. Each scroll is a context switch. Each context switch costs mental energy.

But if that same function fits in 15 lines? You see the whole picture. Your eyes can jump between related parts instantly. Patterns become obvious. Bugs stand out.

This isn't about cramming code together—it's about *removing unnecessary vertical space* so your brain can do what it's good at: recognizing patterns across visible information.

### One Line, One Idea

The goal is density without confusion. Each line should express one complete thought:

```python
# Good: you see the whole pattern at once
if not data: return None
for item in items: process(item)
def _is_ready(self): return self._ready.is_set()

# Bad: same logic, but now it's 6 lines instead of 3
if not data:
    return None
for item in items:
    process(item)
def _is_ready(self):
    return self._ready.is_set()
```

When the body is simple, keep it on the same line. Save vertical space for code that actually needs it.

### Names Should Be Short (When Used Often)

This follows "Huffman coding" for variable names—frequently used things get short names:

```python
# Good: conventional, recognizable
img, i, msg, ctx

# Bad: verbose for no benefit
image_data, loop_index, message_object, context_instance
```

Domain experts recognize `nll` (negative log likelihood) instantly. Spelling it out doesn't help them, and the extra characters push code off the right edge of the screen.

## Installation

```bash
pip install fastaistyle
```

Or install from source:

```bash
git clone https://github.com/AnswerDotAI/fastaistyle
cd fastaistyle
pip install -e .
```

## Usage

Check the current directory:
```bash
chkstyle
```

Check a specific path:
```bash
chkstyle path/to/code/
```

Check multiple files/folders in one run:
```bash
chkstyle path/to/code tests unit.py
```

Show each violation's rule id (the name that `ignore`, `--ignore`, and `--fix-rule` take):
```bash
chkstyle --show-rule
```

Show a compact count summary by category (`safe-fix`, `risky-fix`, `manual`, `narrative`), rule, and file or root path:
```bash
chkstyle --summary path/to/code
chkstyle --summary repo1 repo2
chkstyle --context 1 path/to/notebook.ipynb
```

Fix safe mechanical violations in place (the risky fixer `unused-import` requires explicit `--fix-rule` or config `fix` opt-in):
```bash
chkstyle --fix path/to/code
chkstyle --fix --fix-rule dict-literal --fix-rule single-statement-body path/to/code
```

Skip paths matching a regex. This uses Python `re.match`, so add `^` / `$` yourself when you want exact matches:
```bash
chkstyle --skip-path-re 'test|migrations|vendor|src/gen'
```

Skip specific paths by name/path (repeatable):
```bash
chkstyle --skip-path vendor --skip-path src/generated
```

Directory traversal respects `.gitignore` and `.ignore` files automatically alongside `skip_paths` and `--skip-path-re`.

The checker prints violations with file paths, line numbers, the offending code, and a short fix hint. When violations are found, it also prints a reminder to prioritize clarity and match the spirit of the style guide.

### Reviewing design smells

Run `chkstyle --smells` to see design questions instead of style violations. The command checks Python files and notebook cells. It never edits code, and findings leave the exit status at zero.

```bash
chkstyle --smells src/
chkstyle --smells --ignore data-munging --skip-path vendor
```

- `accumulator-loop`: A loop appends to a list that starts empty. Would a comprehension make the transformation clearer? If each item takes several steps, could you name and test those steps in a helper?
- `data-munging`: A function contains at least two splitting, partitioning, replacement, regex or slicing expressions. The report groups them by function and counts nested functions separately. Could the producer return structured data, or could an existing parser read it?

A loop that appends parsed records can trigger both checks. Look at the input first. Getting structured records directly may remove the whole loop.

The usual path exclusions, rule ignores and inline pragmas apply.

### Jupyter Notebook Support

`chkstyle` automatically checks Python `.ipynb` files alongside `.py` files (notebooks with non-Python kernels such as BPL or APL are skipped). For notebooks, violations show the cell ID and line number within the cell:

```
# notebook.ipynb:cell[abc123]:3: lhs assignment annotation
x: int = 1
```

Cells calling `ship_export()` or `nbdev_export()` (the standard closing export cell) are skipped by all rules, matching fastship's own behavior.

`chkstyle` uses `ipycore` to recognize notebook commands such as `%time`, `v = %apl ⍳3`, `files = !ls`, and `name?`. The checker and autofixer preserve these commands and check the surrounding Python. Diagnostics use the original cell line numbers. Cell-magic bodies belong to their own language and are left intact.

Python modules whose header says `AUTOGENERATED! DO NOT EDIT!` (fastship exports) are skipped by both checking and `--fix`. Check and fix the notebook that generates them.

## Configuration

Configure `chkstyle` in your `pyproject.toml`:

```toml
[tool.chkstyle]
skip_paths = ["vendor", "src/generated"]
skip-path-re = "test|migrations|vendor|src/gen"
ignore = ["line-too-long"]
fix = ["dict-literal", "single-statement-body"]
nb-narrative = false  # disable the notebook narrative rules
nb-narrative-skip = ["ship/ui", "17_landing.ipynb"]  # skip narrative rules on matching notebooks only
```

Command-line skip arguments override config values. `--ignore` adds rule IDs to configured ignores; `--fix-rule` selects the fixer rules for that run when provided. Rule ids are shown in each section header below, and `--show-rule` includes them in violation output.

Settings shared by all your projects go in `$XDG_CONFIG_HOME/chkstyle/config.toml` (`~/.config/chkstyle/config.toml` by default), with the same keys at top level. A project's `[tool.chkstyle]` adds to it: `skip_paths`, `ignore`, `fix`, and `nb-narrative-skip` lists are concatenated, `skip-path-re` patterns are joined so either matches, and other keys take the project's value.

```toml
skip_paths = ["_docs", "_proc", "_modidx.py", "node_modules"]
```

## What It Checks

### `dict literal with 3+ identifier keys` (`dict-literal`)
Use `dict()` for keyword-like keys when all keys can be valid Python keyword arguments—it's easier to scan and produces cleaner diffs.

```python
# Bad
payload = {"host": host, "port": port, "timeout": timeout}

# Good
payload = dict(host=host, port=port, timeout=timeout)
```

### `single-statement body not one-liner` (`single-statement-body`)
If the body is one simple statement, keep it on the header line when the result is short enough and no comments need to move.

```python
# Bad
if ready:
    return True

# Good
if ready: return True
```

### `single-line docstring uses triple quotes` (`single-line-docstring`)
Triple quotes are for multi-line strings. Single-line docstrings should use regular quotes.

```python
# Bad
def foo():
    """Return the value."""
    return x

# Good
def foo():
    "Return the value."
    return x
```

### `hard-wrapped prose in docstring` (`hard-wrapped-docstring`)
Keep each prose paragraph in a module, class, or function docstring on a single line (editors soft-wrap), separated by blank lines. Semantic line breaks—fenced code blocks, lists, pipe tables, headings, doctests, and indented blocks—are left alone.

```python
# Bad
def foo():
    """Return the value
    computed from x."""
    return x

# Good
def foo():
    "Return the value computed from x."
    return x
```

### `multi-line from-import` (`multi-line-from-import`)
If it fits on one line, keep it on one line. When it can't fit on one line but still uses more lines than needed, it's reported as `inefficient-multiline-from-import`.

```python
# Bad
from os import (
    path,
    environ,
)

# Good
from os import path, environ
```

### `consecutive short imports` (`consecutive-short-imports`)
If you have a run of short `import foo` lines, combine them.

```python
# Bad
import os
import sys
import pathlib

# Good
import os, sys, pathlib
```

### `unused import` (`unused-import`)
Remove imports that are never referenced.

```python
# Bad
import os

# Good
import os
print(os.getcwd())
```

Imports named in a simple static `__all__` (or `_all_` in exported notebook cells) count as used. Package `__init__.py` files and pure import-only barrel `.py` modules are exempt from this rule so re-export modules stay quiet.

For notebooks, `unused import` is checked across `#| export` / `#| exports` / `#| exporti` cells as one exported module. If an exported-cell import is only referenced from non-exported cells, `chkstyle` asks you to move it into a non-exported imports cell, recommending the first non-exported cell that already has imports when it can find one. That move-this-import case is reported as `exported-import-nonexport`.

### `cell mixes imports and other code` (`mixed-imports`)
Notebooks only. In fastship, the docs build runs every non-exported cell that contains an import, so mixing imports with other code in one cell either breaks the build or runs code at doc time. This is the same rule fastship's own "mix of imports and computations" warning uses. Put imports in their own cell.

```python
# Bad (one cell)
import some_module
some_module.something()

# Good (two cells)
import some_module

some_module.something()
```

Only notebooks with `#| default_exp`, exported cells, or `show_doc(...)` calls are checked, and notebooks with `skip_showdoc: true` frontmatter are skipped. Only top-level statements count, so `try: import foo` blocks and imports inside function definitions are fine. Cells with `#| export`, `#| exports`, `#| exporti`, `#| exec_doc`, or `#| eval: false` directives are exempt.

### `closing bracket on its own line` (`closing-bracket`)
Don't leave a bare closing `)`, `]`, or `}` on a line by itself.

```python
# Bad
items = [
    one,
    two,
]

# Good
items = [
    one,
    two]
```

### `continuation line indent` (`continuation-indent`)
Continuation lines should be indented exactly 4 spaces beyond the line that opened the block.

```python
# Bad
result = call(
        first_arg,
        second_arg)

# Good
result = call(
    first_arg,
    second_arg)
```

### `line >160 chars` (`line-too-long`)
Wrap at a natural boundary: argument lists, binary operators, or strings. 160 is the hard limit, but aim for ~140 (or ~120 when practical). Long lines are only exempt when the extra width mainly comes from string literal content.

### `semicolon statement separator` (`semicolon`)
Don't use `;` to combine statements. Use separate lines. In notebook cells, a two-statement line ending in a non-call display expression (such as `im = load(); im`) is exempt.

### `inefficient multiline expression` (`inefficient-multiline-expression`)
If the content would fit in fewer lines, condense it. Column-aligned lookup tables (`3+` rows) and formatted multiline builder calls or component sequences are exempt. The same check applies to `def`/`class` headers (`inefficient-multiline-signature`) and to type annotations (`inefficient-multiline-annotation`, where extracting a named alias also helps).

```python
# Bad
result = call(
    a,
    b,
    c,
)

# Good
result = call(a, b, c)
```

### `nested builder call >100 chars on one line` (`nested-builder-call`)
Break long single-line `PascalCase` container calls (with two or more `PascalCase` positional children or a nested builder child, including chained attribute-first calls such as `Form(hx_post=save)(...)`) onto multiple lines: keep calls within 100 characters on one line, keep a short constant first positional argument on the opener line, indent remaining positional children 4 spaces, group trailing keyword attributes on the final line (wrapping only if they exceed 100 characters), and attach closing parentheses directly to the last line. Formatted multiline builder calls and one-item-per-line lists or tuples of builder calls over 100 characters are exempt from `inefficient-multiline-expression`.

```python
# Bad
page = Card(Stack(H2('Profile'), Field('Name', Input(name='name', id='profile-name')), Cluster(Btn('Save'), Btn('Cancel', variant='secondary'))))

# Good
page = Card(
    Stack(
        H2('Profile'),
        Field('Name', Input(name='name', id='profile-name')),
        Cluster(Btn('Save'), Btn('Cancel', variant='secondary'))))
```

### `split string literal` (`split-string-literal`)
Don't split a string across lines with implicit concatenation. Join single-line text into one string literal (string content is exempt from the line-length limit), and use a triple-quoted string when the value spans multiple lines. Commented segments such as annotated regular expressions are left alone. This rule is check-only.

```python
# Bad
msg = (
    "Large code write in clikernel exec. "
    "Check for bloat and duplication."
)

# Good
msg = "Large code write in clikernel exec. Check for bloat and duplication."
```

### `Python 3.12+ string syntax` (`py312-string`)
Avoid Python 3.12+ PEP 701 f-string expressions (reusing the outer quote delimiter, backslashes, comments, or newlines inside a single-quoted f-string expression) and Python 3.14+ t-strings in projects supporting Python <3.12. This rule is check-only and is automatically skipped when `[project].requires-python` in `pyproject.toml` is `>=3.12`.

```python
# Bad
msg = f"{d["a"]}"
joined = f"{'\n'.join(items)}"

# Good
msg = f"{d['a']}"
nl = "\n"
joined = f"{nl.join(items)}"
```

### `lhs assignment annotation` (`lhs-assignment-annotation`)
Avoid `x: int = 1` and bare `x: int` annotations in normal code. Put type hints on function parameters and return values instead. Dataclass and BaseModel fields are exempt, since their annotations are part of the class contract. Auto-fixing only rewrites value-bearing assignments like `x: int = 1`.

```python
# Bad
x: int = 1
name: str = "hello"

# Good (in a function signature)
def process(x: int, name: str) -> Result: ...
```

### `nested generics depth >= 2` (`nested-generics`)
Keep parameter and return annotations simple. For an outer `Annotated[T, ...]`, only `T` counts toward nesting depth. For example, `Annotated[list[int], "rows"]` passes; the fixer changes `Annotated[list[list[int]], "rows"]` to `Annotated[list[list], "rows"]`.

```python
# Bad
def process(items: list[dict[str, list[int]]]): ...

# Good
Payload = dict[str, list[int]]
def process(items: list[Payload]): ...
```

### `for/while loop body has N lines (limit 20)` (`long-loop`)
A loop body longer than 20 non-blank, non-comment code lines usually mixes iteration with per-item logic. Factor the per-item work into a helper function.

```python
# Bad: 25-line loop body doing parsing, formatting, and layout inline
for item in items:
    ...

# Good: extract the per-item step
for item in items:
    out.append(format_item(item))
```

### `cognitive-complexity`
Reports functions scoring above 25 with [cognitive-complexity](https://pypi.org/project/cognitive-complexity/). Nested branches cost more than sequential guards. Nested functions get their own scores and can also contribute to the enclosing function's score. This rule has no auto-fix. Use `--ignore cognitive-complexity` to omit it.

### Notebook narrative rules

These rules run on notebooks with a `#| default_exp` cell and on `index.ipynb`. Set `nb-narrative = false` in `[tool.chkstyle]` to turn them all off, or ignore individual rule IDs. Only published Markdown separates examples. A hidden heading such as `## Export -` does not. The checker counts exported code as implementation, even when the rendered page omits it. Hidden code and cells with `#| chkstyle: skip` are exempt. Directives can appear in source or cell metadata.

| Rule id | Fires when |
|---|---|
| `too-many-defs` | a cell has more than 3 top-level defs or classes (private one-line defs count as 0.5) |
| `long-exported-cell` | an exported cell has more than 50 logical code lines (a multiline string is one line) |
| `long-example-cell` | a non-exported cell has more than 10 logical code lines |
| `long-implementation-run` | the exported statement score exceeds 24 without a markdown/non-exported-code pair |
| `comment-in-example` | a non-exported cell contains a comment (docments excluded): the comment usually belongs in a markdown cell |
| `example-run` | more than 3 non-exported cells in a row with no markdown or `show_doc(...)` cell between (import and `#| exportd` cells don't count) |

`long-implementation-run` scores statements across cell boundaries, including statements inside functions and classes. Each `def`, `async def`, and `class` scores 3. Other statements score 1. A function with one simple body statement scores 1 total, including property getters and other tiny methods. This is a structural check: line wrapping does not change the score, and a body containing control flow or another definition is not simple. Imports, docstrings, and directives do not count. A markdown cell followed by substantive non-exported code resets the score. Markdown alone and example code alone do not reset it. An intervening exported statement breaks the pair. Import-only and directive-only cells do not break the pair or complete it. Cells that cannot be parsed use their code-line count instead.

The rule reports each stretch once when it ends (at the next markdown/example pair or the end of the notebook), anchored on its first exported cell with the total score, definition count, and cell span. Splitting or merging exported cells does not change their score. A small private helper does not need its own lesson. Review the amount of implementation between lessons and whether restructuring would help. The checker does not assess what a lesson teaches or tests. This rule replaces `undocumented-export` and `exported-run`.

## Opting Out

To skip a whole notebook cell, put `#| chkstyle: skip` in its leading directives or set `metadata.nbdev.chkstyle` to `"skip"`. Use Python comments for individual lines, nodes and regions in both notebooks and `.py` files:

```python
# Ignore a single line
x: int = 1  # chkstyle: ignore

# Ignore the next line
# chkstyle: ignore
y: int = 2

# Ignore every violation in the node starting here, e.g. a whole
# carefully-formatted statement (a comment-only pragma marks the next line)
registry = {  # chkstyle: ignore-node
    'text/plain': str,
    'text/html': repr,
}

# Disable for a block
# chkstyle: off
carefully_formatted = {
    "alignment": "matters",
    "here":      "for readability",
}
# chkstyle: on

# Skip a Python file, even if it doesn't parse (first five lines)
# chkstyle: skip
```

## Running Tests

```bash
pytest
```

There are currently no tests marked `slow`; running `pytest -m slow` selects 0 tests.

## Development

Create or merge a PR and release with `fastship`:
```bash
ship-pr
ship-release
```

## Philosophy

This tool exists to catch mechanical issues, not to enforce taste. The violations it reports are almost always things you'd want to fix—extra vertical space that doesn't help, type annotations that clutter rather than clarify, formatting that makes diffs noisier than necessary.

The goal is code that's pleasant to read and easy to maintain. Dense, but not cramped. Clear, but not verbose. When in doubt, look at the surrounding code and match its style.

For the full style guide, see:
- [fast.ai Style Guide](https://docs.fast.ai/dev/style.html)
- [style.md](style.md) in this repo

## License

Apache 2.0
