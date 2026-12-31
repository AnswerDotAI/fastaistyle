# Release notes

<!-- do not remove -->

## 0.0.38

### New Features

- Strip stray trailing commas on collapsed calls, auto-fix notebook unused imports, and check `ship/` guide notebooks ([#56](https://github.com/AnswerDotAI/fastaistyle/pull/56)), thanks to [@jph00](https://github.com/jph00)


## 0.0.37

### Breaking Changes

- Replace separate file checkers and fixers with check_path ([#55](https://github.com/AnswerDotAI/fastaistyle/pull/55)), thanks to [@jph00](https://github.com/jph00)


## 0.0.36

### Bug Fixes

- Keep chkstyle from undoing its own nested builder fixes ([#54](https://github.com/AnswerDotAI/fastaistyle/pull/54)), thanks to [@jph00](https://github.com/jph00)


## 0.0.35

### Bug Fixes

- Report nested generic annotations without rewriting them ([#53](https://github.com/AnswerDotAI/fastaistyle/pull/53)), thanks to [@jph00](https://github.com/jph00)


## 0.0.34

### Bug Fixes

- Preserve comments when simplifying nested type annotations ([#52](https://github.com/AnswerDotAI/fastaistyle/pull/52)), thanks to [@jph00](https://github.com/jph00)


## 0.0.33

### Bug Fixes

- Keep overlapping ignore directives from hiding unrelated violations ([#51](https://github.com/AnswerDotAI/fastaistyle/pull/51)), thanks to [@jph00](https://github.com/jph00)


## 0.0.32

### New Features

- migration ([#50](https://github.com/AnswerDotAI/fastaistyle/issues/50))


## 0.0.27

### New Features

- Use ipycore.transform.`mask_lines` for IPython syntax masking ([#45](https://github.com/AnswerDotAI/fastaistyle/pull/45)), thanks to [@jph00](https://github.com/jph00)


## 0.0.26

### New Features

- Switch chkstyle cell syntax parsing from execnb to ipycore ([#44](https://github.com/AnswerDotAI/fastaistyle/pull/44)), thanks to [@jph00](https://github.com/jph00)
- Remove dangling-colon rule and refactor py312-string f-string tracking with dataclasses ([#43](https://github.com/AnswerDotAI/fastaistyle/issues/43))


## 0.0.25

### New Features

- Add cognitive-complexity and py312-string rules, nb-narrative-skip, and safer layout auto-fixes ([#42](https://github.com/AnswerDotAI/fastaistyle/pull/42)), thanks to [@jph00](https://github.com/jph00)


## 0.0.24

### New Features

- Skip non-Python notebooks, respect _all_ exports, fix generic/bracket/suite rules ([#41](https://github.com/AnswerDotAI/fastaistyle/issues/41))
- Add Issues API, --summary/--context CLI, safe vs risky fixers, dangling-colon rule, notebook rule refinements, and pyskills entrypoint ([#40](https://github.com/AnswerDotAI/fastaistyle/issues/40))


## 0.0.23

### New Features

- Add nested-builder-call rule and auto-fixer for PascalCase builders ([#39](https://github.com/AnswerDotAI/fastaistyle/pull/39)), thanks to [@jph00](https://github.com/jph00)


## 0.0.22

### New Features

- Skip ship_export() cells in notebook style checks ([#38](https://github.com/AnswerDotAI/fastaistyle/pull/38)), thanks to [@jph00](https://github.com/jph00)

### Bug Fixes

- Fix Python <3.12 f-string quoting in docstring unwrapper and migrate docs to fastship ([#37](https://github.com/AnswerDotAI/fastaistyle/pull/37)), thanks to [@jph00](https://github.com/jph00)


## 0.0.21

### New Features

- Add hard-wrapped-docstring (with auto-fix) and long-loop rules ([#36](https://github.com/AnswerDotAI/fastaistyle/issues/36))
- Replace custom unused-import analysis with pyflakes and simplify chkstyle ([#35](https://github.com/AnswerDotAI/fastaistyle/pull/35)), thanks to [@jph00](https://github.com/jph00)
- Use rgapi.fd for file traversal to respect gitignore and ignore files ([#33](https://github.com/AnswerDotAI/fastaistyle/issues/33))
- Add split-string-literal rule and autofix to join implicitly concatenated multiline strings ([#32](https://github.com/AnswerDotAI/fastaistyle/issues/32))
- Use IPython input transformers to mask notebook magics so Python around them is checked and fixed correctly ([#31](https://github.com/AnswerDotAI/fastaistyle/issues/31))
- Replace undocumented-export and exported-run with long-implementation-run, scoring exported statements between lessons ([#30](https://github.com/AnswerDotAI/fastaistyle/issues/30))

### Bugs Squashed

- Preserve raw strings and quotes when joining multiline expressions and split string literals ([#34](https://github.com/AnswerDotAI/fastaistyle/issues/34))


## 0.0.20

### Bugs Squashed

- Fix generated-file detection and skipped-cell import tracking ([#29](https://github.com/AnswerDotAI/fastaistyle/pull/29)), thanks to [@jph00](https://github.com/jph00)
- Fix single-statement-body autofix to strip trailing whitespace from the header line before joining the body ([#28](https://github.com/AnswerDotAI/fastaistyle/issues/28))


## 0.0.19

### New Features

- Read a user-level chkstyle config, and read source segments in linear time ([#27](https://github.com/AnswerDotAI/fastaistyle/pull/27)), thanks to [@jph00](https://github.com/jph00)


## 0.0.18

### New Features

- split over-long condensed dict/expression fixes across multiple lines instead of skipping them ([#24](https://github.com/AnswerDotAI/fastaistyle/issues/24))
- Use fastcore `mk_cell` directives for notebook export/mix-exempt detection, supporting nbdev directives in cell metadata ([#23](https://github.com/AnswerDotAI/fastaistyle/issues/23))
- Add `chkstyle: ignore-node` pragma to suppress violations across an entire AST node ([#21](https://github.com/AnswerDotAI/fastaistyle/issues/21))
- Add --show-rule flag, document rule IDs, and skip `nbdev_export`() cells via cell skip flag ([#20](https://github.com/AnswerDotAI/fastaistyle/issues/20))
- Add f-string tokens to line-length exemption set ([#19](https://github.com/AnswerDotAI/fastaistyle/issues/19))
- Add `cell mixes imports and other code` rule for notebooks ([#18](https://github.com/AnswerDotAI/fastaistyle/issues/18))

### Bugs Squashed

- Fix `--fix` corruption from comment-joined closers, non-ASCII spans, string re-indents and class field annotations, and skip nbdev-generated modules ([#26](https://github.com/AnswerDotAI/fastaistyle/pull/26)), thanks to [@jph00](https://github.com/jph00)
- Count logical lines in the notebook cell-length rules ([#25](https://github.com/AnswerDotAI/fastaistyle/pull/25)), thanks to [@jph00](https://github.com/jph00)
- Handle backslash continuations after IPython magics; make skip pragma work per notebook cell even on unparseable source ([#22](https://github.com/AnswerDotAI/fastaistyle/issues/22))


## 0.0.17

### New Features

- Refactor rule handling: store rule id on Issue/violation tuples and add `COMBINE_WIDTH` for fixes ([#17](https://github.com/AnswerDotAI/fastaistyle/issues/17))
- Exempt long comments from line-length check ([#16](https://github.com/AnswerDotAI/fastaistyle/issues/16))


## 0.0.16

### New Features

- Allow semicolon-separated field annotations in dataclasses ([#15](https://github.com/AnswerDotAI/fastaistyle/issues/15))
- Add --fix mode with per-rule auto-fixers and --ignore support ([#14](https://github.com/AnswerDotAI/fastaistyle/issues/14))
- suppress __all__ lines from style checks and resolve config root from nearest pyproject.toml ([#13](https://github.com/AnswerDotAI/fastaistyle/issues/13))
- Rename --skip-folder-re to --skip-path-re with support for matching normalized relative paths ([#12](https://github.com/AnswerDotAI/fastaistyle/issues/12))
- Add `disabled` option ([#11](https://github.com/AnswerDotAI/fastaistyle/issues/11))
- Add inefficient multi-line from-import check and corresponding test ([#10](https://github.com/AnswerDotAI/fastaistyle/issues/10))


## 0.0.15

### New Features

- Add unused import detection for Python files and notebooks with nbdev export-cell awareness ([#9](https://github.com/AnswerDotAI/fastaistyle/issues/9))


## 0.0.14

### New Features

- Add checks for consecutive short imports, standalone closers, and continuation line indents ([#8](https://github.com/AnswerDotAI/fastaistyle/issues/8))


## 0.0.13

### New Features

- Add skip-path support, fix hints, exempt string-heavy long lines ([#7](https://github.com/AnswerDotAI/fastaistyle/issues/7))


## 0.0.12

### New Features

- Reduce fussiness of line length ([#5](https://github.com/AnswerDotAI/fastaistyle/issues/5))


## 0.0.11

### Bugs Squashed

- Fix pragma detection in string literals ([#4](https://github.com/AnswerDotAI/fastaistyle/pull/4)), thanks to [@jph00](https://github.com/jph00)


## 0.0.10

### New Features

- Add Jupyter notebook (.ipynb) support ([#3](https://github.com/AnswerDotAI/fastaistyle/pull/3)), thanks to [@jph00](https://github.com/jph00)


## 0.0.9

### New Features

- allow docmented function signatures and restructure as package ([#2](https://github.com/AnswerDotAI/fastaistyle/pull/2)), thanks to [@jph00](https://github.com/jph00)
