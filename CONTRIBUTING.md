# Contributing

Bug reports, corrections of venue data and review forms, and small pull requests are welcome. For a larger change, open
an issue first so that nobody works for nothing.

## One rule comes first: only invented papers and reviews

This repository is public, and reviews are confidential. Nothing from a real review, submission or account may appear in
code, tests, fixtures, screenshots, issues, commit messages or pull requests: no text, no reviewer id, no paper title,
no OpenReview id, no token, no name of a server. That is also true for your own papers and for reviews that are public,
because their authors did not agree to be test data.

Use the invented papers that are there already (Lantern, Tidepool, Mosaic) and reviewers such as `R1` and `aB3d`. If an
import fails on a real page, build a small page with the same structure and invented text, and use that as the fixture.

If real text slipped into a commit, say so at once. Deleting it in a later commit is not enough.

## Set up

You need [uv](https://docs.astral.sh/uv/) and git.

```
git clone https://github.com/lekhang4497/paperdesk
cd paperdesk
uv sync --extra dev
uv run pytest -q
uv run ruff check .
```

To try a change by hand without touching your own data:

```
uv run paperdesk demo
```

## Tests

- Every rule has a test. A fix starts with a test that fails.
- Tests use no network, no real home folder and no real config folder. `tests/conftest.py` makes sure of it; its first
  lines list the fixtures.
- They run in parallel. `uv run pytest -n 0 tests/test_store.py` runs one file in one process, for a debugger. The whole
  suite should stay under a minute.
- `uv run python .github/check_docs.py` checks the links, commands and examples in the documentation, and `uv run python
  .github/check_package.py dist/*.whl` checks a built wheel. The CI runs both.
- `uv run python scripts/check_venues.py` compares the venue lists in `paperdesk/config.py` with the live catalogue. It
  needs the network, so the CI does not run it.

## How the code is organised

`paperdesk/__init__.py` lists the modules, and each module starts with a description of what it does and what others may
rely on. The most important ones to read first are `workspace.py` (the data folder), `store.py` (paper records) and
`web/__init__.py` (rules for pages).

- A paper is changed with `with store.edit(ws, slug) as paper:` and nowhere else.
- Nothing holds the lock of the data folder during a network request.
- A problem the user can solve is an `ActionError`. Its text says what happened and what to do.
- Pages are server-rendered Jinja templates with plain JavaScript files. There is no build step, no inline script and
  nothing loaded from another site.
- Words in the interface are short and plain. Spelling is British.

## Dependencies

There are few on purpose. A new one needs a good reason and a licence that fits MIT. PyMuPDF and other AGPL packages
cannot be used, not even as an option.

## Licence

By contributing you agree that your contribution is published under the [MIT licence](LICENSE).
