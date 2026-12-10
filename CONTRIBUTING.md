# Contributing

Thanks for taking an interest in Svitlo. Bug reports, data-source fixes and small, focused
improvements are very welcome.

## Before you start

- For anything bigger than a bug fix, open an issue first so we can agree on the approach.
- Contributions are accepted under the project's [license](LICENSE.md). By opening a pull request
  you confirm that you have the right to submit the code and agree to it being distributed under
  those terms.

## Setup

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q
```

Most of the bot can be exercised without Telegram:

```bash
python -m bot.demo --address "Хрещатик 22"
```

## Guidelines

- Keep pull requests small and focused on one change.
- Add or update tests in `tests/` for behaviour changes. The flow tests in `tests/test_flow.py`
  run the real dispatcher against a fake Telegram session; use them for anything user-facing.
- User-facing text is Ukrainian; code, comments and commit messages are English.
- Be gentle with upstream services: respect rate limits, cache responses and never work around
  bot protection on third-party sites.
- Run `pytest -q` and `ruff check .` before pushing.

## Reporting schedule mismatches

If the bot shows a schedule that differs from the official one, please include the region, queue,
date and a link or screenshot of the official schedule. That makes it possible to tell a source
problem from a merge bug.
