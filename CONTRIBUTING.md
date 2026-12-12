# Contributing to Magis Housing Bot

Contributions, bug reports, and parser fixes are welcome!

## Local Setup

```bash
git clone https://github.com/koraykarcan/magis-housing-bot.git
cd magis-housing-bot
python3 -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -e ".[dev,gui]"
```

## Running Checks

```bash
ruff check .
pytest
```

The default `pytest` run is completely offline and uses trimmed HTML fixtures under `tests/fixtures/`. To run the opt-in live smoke tests against `magisrealestate.com`:

```bash
pytest -m live
```

Please keep live checks sparing so we stay polite to the Magis website.

## Guidelines

- **Never commit real credentials** (Telegram tokens, real chat IDs, personal config files). Use obviously fake placeholders such as `123456789:replace-me` in tests and docs.
- **Keep it simple and focused.** Avoid speculative abstractions or unnecessary dependencies.
- **Preserve privacy and safety invariants:** keep TLS verification on, keep token redaction tested, HTML-escape remote values, and never auto-subscribe unknown `/start` senders.
- **Add tests** for parser changes (especially when Magis updates its HTML markup) and bug fixes.

## Release Builds

Release builds install only the exact, hash-checked versions in `requirements-release.txt`. Refresh that file after changing dependencies, or to pick up security updates:

```bash
echo "setuptools>=77" | uv pip compile pyproject.toml - --extra dev --extra gui --universal \
  --python-version 3.13 --generate-hashes --no-annotate \
  --custom-compile-command "uv pip compile, see CONTRIBUTING.md" -o requirements-release.txt
```
