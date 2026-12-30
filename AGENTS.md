# Mission Control

## 1. Rules

### Code

- Python 3.12 or later. PyYAML is the only runtime dependency. `git`, `uv`,
  `ssh`, `tar` and `nvidia-smi` are called as programs, not through libraries.
- Data is frozen dataclasses, and behaviour is functions. No inheritance, no
  methods, no manager objects. There are three exceptions: the exception
  `Refused`; a YAML loader subclass, because PyYAML offers no other way to change
  how numbers are read; and `Cfg`, the object that `train.py` gets, because dot
  access and `**` need one.
- Rules are pure functions of the form `State -> State`. They don't read files,
  the clock or random numbers; the caller passes in what they need, such as
  `now`.
- Side effects stay at the edge, in small functions that say what they do:
  `take_snapshot`, `launch`, `transact`.
- Frozen dataclasses may contain dicts. Never change one in place. Build a new
  one: `{**state.runs, **ended}`.
- Prefer a comprehension or a `match` to a loop that changes variables, unless
  the loop is easier to read. The hub loop is one such case.
- Short names from the domain: `run`, `trial`, `hub`, `claim`. The module gives
  the context, so write `store.read`, not `store.read_state_from_disk`.
- A docstring is needed only when the name and types leave out something that a
  caller must know. Comments explain why, never what.
- No abstraction before its second use, and no options "for later".

### Commits

- One idea per commit. Aim for 80 to 220 changed lines and never exceed 300,
  not counting `uv.lock` and documentation. If a commit grows past that, split
  it at a function boundary.
- The line counts in this plan are estimates. Commits 03, 04, 07 and 11 are based
  on a working prototype, and the others are guesses.
- Use Conventional Commits: `feat:` selects MINOR and `fix:` selects PATCH.
  `!` or a `BREAKING CHANGE` footer selects MINOR during 0.x and MAJOR after
  1.0. Other types do not cause a release.
- The subject says what the program can do now: `feat: stage experiments`, not
  `feat: add stage.py`. The body says why, and mentions rejected alternatives.
- Each commit passes `uvx ruff check`, `uvx ruff format --check` and
  `uvx pyright`. These tools run through `uvx` and are not dependencies.

### Releases

Start on `main` with no staged or tracked changes in either worktree. Fetch
both remotes; `main` and `dev` must match their upstreams. Never discard user
changes. Stop on any failed gate before tagging or publishing.

From `mco`, merge and test the exact candidate, then record the tested `dev`:

```bash
git fetch github
git -C ../mco-dev fetch codeberg
git -C ../mco-dev merge main
(cd ../mco-dev && uv run --project ../mco --with pytest pytest -q tests)
git -C ../mco-dev push codeberg dev
```

Never mirror or fetch the private tests into release CI. Review the bump, then
publish both refs with the maintainer's credentials:

```bash
uvx --from commitizen==4.21.3 cz bump --yes --annotated-tag
VERSION=$(uvx --from commitizen==4.21.3 cz version -p)
git push --atomic github main "v$VERSION"
```

`cz bump` reads commits since the last tag, updates `pyproject.toml`, `uv.lock`
and `src/mco/__init__.py`, writes `CHANGELOG.md`, and creates the release commit
and tag. If there is nothing to release, stop instead of pushing the old tag.

A tag push starts, rather than completes, a release: wait for the Release
workflow and verify that the GitHub Release contains the wheel and sdist. Then
merge `main` into `dev` and push `dev` to Codeberg. Never delete, move or
force-push a published tag; fix failures on `main` and release the next version
through the same gate.

For the initial release only, after the release tooling is committed and the
suite passes, establish the baseline before the first `cz bump`:

```bash
git tag -a v0.1.0 -m "v0.1.0"
git push --atomic github main v0.1.0
```

### Branches

`main` contains the program. `dev` contains the program and the tests. Changes
flow in one direction only: `main` is merged into `dev`, and `dev` is never
merged into `main`.

Two worktrees make this practical. The tests in `dev` run against the code in
the `main` worktree, so a change is tested before it is committed:

```bash
git worktree add -b dev ../mco-dev            # once

# in ../mco-dev, while editing in ../mco
uv run --project ../mco --with pytest pytest -q tests
```

For each unit of work:

1. Edit in `mco/` (`main`). Write or update the tests in `mco-dev/` (`dev`).
2. Run the tests with the command above.
3. Commit the program on `main`.
4. In `mco-dev/`, run `git merge main`, then commit the tests.

`pytest` is supplied by `--with`, so `main` has no trace of the tests. A
`pre-commit` hook, added in commit 01, rejects any file under `tests/` on
`main`.

### Tests

Write a test only if it would catch a bug that is likely, costly, or invisible
in normal use. Section 6 lists all of them, with the bug that each one is for.
Don't test dataclasses, argument parsing, text layout, or that a mock was
called. No coverage target. If a test breaks twice without having found a bug,
delete it.
