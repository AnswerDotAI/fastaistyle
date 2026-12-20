r"""Inspect, triage, and auto-fix Python and fastship notebook style with `chkstyle` (CLI and `Issues` API).

notation: /why

### Triage and inspection

- CLI: `chkstyle --summary [paths...]` counts by category (`safe-fix`, `risky-fix`, `manual`, `narrative`), rule, and file/root (loads each root's `[tool.chkstyle]` stopping at `.git`: `disabled`, `skip_paths`, `ignore`, `nb-narrative`); `--show-rule` prints rule IDs; default output caps long multiline snippets (`--context N` shows full cells/lines + N neighbours once per cell)
- Python (`from chkstyle.skill import *`): `check_*`/`fix_*` accept `str` or `Path`; `check_*` returns `Issues` (`fastcore.L` of `Issue`); bare = previews + totals; `.summary()` matches `--summary`; `.view(context=, summary=True, lnhashs=True)` prints each cell once with all headers + cross-cell `context_ids`; `i.cell_id`, `i.category` (`manual` when `edit is None`)
- discovery: `iter_py_files` uses `rgapi.fd` (`.gitignore`/`.ignore`, `SKIP_DIRS`, `skip_paths`, `skip-path-re`; skips symlinks, non-Python kernels and generated exports). Check source notebooks; `check_nb`/`fix_nb` skip `ship_export()` and `nbdev_export()` cells.

### Smells

- `chkstyle --smells`: trace producer → function → callers. Question requirements. What work can disappear? What breaks?
- `data-munging` (split, regex, slice, replace): get structured inputs. E.g. parsing `f'{path}: {n} errors'` → return `(path,n)`, format at display. CLI → API or `--json`. Known format → reuse/extend existing reader.
- `accumulator-loop` (`[]; for; append`): name/test per-item work. E.g. many lines per customer → `[section(c) for c in customers]`. Filtering invalid records ≠ rejecting batch.
- Both: fix input first. E.g. parsing `ls -l` for sizes → `[p.stat().st_size for p in paths]`.
- Necessary work ≠ justified implementation. Check callers for repeated work, lost structure and missing APIs. E.g. config read per item → load once per batch.
- Eliminate transformations callers undo. E.g. `''.join(render(...))` everywhere → return `str`.
- Tool nearly fits? Prefer improving it upstream.
- Shared APIs: design from callers. Unify accidental differences before adding options. Keep policy local.
- Custom format? Consider replacing it with a standard one. Weigh hand editing, comment preservation and migration.
- Tests can encode accidents. What requirement does each protect?
- Check combined edits. E.g. removing trailing commas: `d[k,]` ≠ `d[k]`.

Simplify the system, not the warning count.

### Auto-fix

- workflow: try `chkstyle --fix --fix-rule all` first → inspect git or snapshot diff → fix `chkstyle` bugs/gaps at source before reverting hunks → revert only broken dynamic imports or intentional layouts    /dogfooding exposes tool gaps; even `SAFE_FIX_RULES` can alter manual layout or formatting test inputs
- bare `--fix`: `SAFE_FIX_RULES` (all fixers except `unused-import`), honoring `[tool.chkstyle].ignore` and `--ignore`; explicit CLI `--fix-rule <rule>` overrides config `ignore` (honors CLI `--ignore`)
- `RISKY_FIX_RULES` (`unused-import`): opt-in via `--fix-rule all`/`unused-import` or config `fix`; exempts `__init__.py`, import-only barrels, and import + `__all__` route-wiring modules    /breaks dynamic runtime contracts (string-referenced entrypoints, matplotlib backends, import smoke tests)
- `nested-generics`: auto-simplifies param and return annotations (`list[list[int]]` → `list[list]`); diff drops an important inner type → extract a named type alias manually    /annotations are for docs
- Python `fix_*`: pass `SAFE_FIX_RULES` (`{"all"}` includes `unused-import`); dry-run: `nb = read_nb(p); fix_nb(nb, SAFE_FIX_RULES, p); check_nb(nb, p)`; check-only: `split-string-literal`, `py312-string` (PEP 701 Python 3.12+ f-string expressions and Python 3.14 `t"..."`; skipped when `requires-python >= 3.12`)

### Pragmas

- Suppressions: NEVER add without explicit user agreement; propose with code and plain-English reason
- Whole notebook cell: leading `#| chkstyle: skip` or `metadata.nbdev.chkstyle = 'skip'`. Python file: `# chkstyle: skip` in first five lines. Lines, nodes and regions: Python comments.
- agreed `ignore`: directly above `def`/`class` (after decorators; cell top for narrative rules), NEVER inside or after parameters    /`docments` reads signature comments
- agreed `ignore-node` / `skip`: `ignore-node` on multi-line opener; `skip` only for unparseable syntax or test inputs altered by inline pragmas

### Recurring patterns and rules

- layout: 3+ row column-aligned tables and 1-per-line >100-char builder lists/tuples auto-exempt; unaligned 1-entry/line `dict`/`{}` tables or parallel boolean filter chains (dedent continuations to 4 spaces first) → hand-edit or propose `# chkstyle: ignore-node` on opener    /layout fixers flatten them
- multi-line docmented `def`: newline after `(`, 4-space params, `)->...:` at opener indent (`continuation-indent` aligns closer)
- nested builder/component trees: `nested-builder-call` splits ≥2 `PascalCase` children or nesting depth ≥2 (keeps leaf and inline-prose calls on one line); bind inner tree before wrapping call to avoid `continuation-indent`
- `semicolon`: two-statement notebook line ending in a non-call expression (`x = expr; x`) exempt. Inline suites (`if x: a(); b()`) manual; colons in strings don't prevent splitting.
- narrative: `long-implementation-run` flushes at stretch end (reset/EOF) with score, cell/def counts, span, `context_ids`; `example-run` skips `#| exportd`, resets on `show_doc(...)`; `too-many-defs` weights 1-line `_helper` at `0.5`; `comment-in-example` strict (useful → markdown, else omit)
- notebook lesson/narrative craft: `doc(aai_pyskills.nbreview)`
"""

from chkstyle.core import (Issue, Issues, SAFE_FIX_RULES, RISKY_FIX_RULES, SUPPORTED_FIX_RULES,
    check_source, check_file, check_nb, check_notebook, check_path,
    fix_source, fix_file, fix_nb, fix_notebook, fix_path, load_config, user_config, iter_py_files)

__all__ = [
    "Issue", "Issues", "SAFE_FIX_RULES", "RISKY_FIX_RULES", "SUPPORTED_FIX_RULES",
    "check_source", "check_file", "check_nb", "check_notebook", "check_path",
    "fix_source", "fix_file", "fix_nb", "fix_notebook", "fix_path", "load_config", "user_config", "iter_py_files"]
