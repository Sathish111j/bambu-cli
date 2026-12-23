# Contributing

Thanks for helping! Bug reports, profile quirks and printer test results are especially welcome.

## Setup
```bash
git clone https://github.com/Sathish111j/bambu-cli
cd bambu-cli
uv venv && uv pip install -e ".[dev]"
```
The slicing tests need Bambu Studio installed in `/Applications` (macOS); without it they are skipped.

## Before opening a pull request
```bash
uv run ruff check src tests && uv run ruff format --check src tests
uv run mypy src --ignore-missing-imports
uv run pytest -q -n auto
```

## Reporting a slicing problem
Run the failing command with `BAMBU_CLI_DEBUG=1`. It prints a folder containing the exact engine
command, the generated settings files and the engine log — attach those (they contain no personal data
beyond the model you sliced).

## Printer support
Printer commands follow Bambu Studio's source and the community-documented LAN protocol. They are tested
against a simulated printer (`tests/fake_printer.py`) but have not yet been verified on real ones. If you test them, please open an issue saying which printer and firmware, and what worked.
