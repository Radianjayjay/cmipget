# Contributing to cmipget

Start with the [architecture map](docs/development/architecture.md) and [user guide](docs/guides/user-guide.md). Use Python 3.10 or later in an isolated environment.

```bash
python -m pip install -e '.[dev,science]' build twine
ruff check src tests scripts
ruff format --check src tests scripts
pytest -m "not live"
python -m build
python -m twine check --strict dist/*
```

Run `pytest tests/unit` while editing individual functions. Integration tests use temporary job stores and local HTTP fixtures. End-to-end tests exercise the command line, MCP stdio and the dashboard server. Install the optional cloud and subset extras for their full test coverage.

Run `pytest -m live -s` separately when ESGF access is available. It performs real catalog searches and downloads the same small CMIP7 sample twice, checking the plan and checksum each time. For long-running tests, use a new directory and follow the [validation record](docs/validation/production-validation-0.1.3.md).

For website changes, install Playwright and Chromium and run `python scripts/maintenance/check_overview.py`. Check the dashboard from an installed wheel after changing packaged assets.

Keep local builds, logs, traces and screenshots in `.artifacts/`. Never commit local job state, credentials or downloaded datasets. Document changes to command options, output schemas or recovery semantics in both languages. Add regression coverage for each corrected behavior.
