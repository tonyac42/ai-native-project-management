# Contributing

1. Install: `pip install -e '.[test]'`
2. Run `make check` before you commit. It runs the tests and `scripts/check-no-private.sh`.
3. Keep the core free of discipline words (software, learning, writing and so on); put vocabulary in `modules/`. `tests/test_core.py` enforces it.
4. Every UI action keeps a CLI and API twin. A change that weakens a human gate needs a test and explicit approval.
5. Follow the style system in `src/pm/web/static/style.css`: tokens only, no pure black or white, no gradients, no CDN, no emoji, no exclamation marks in copy.
6. Fixtures are synthetic: fictional projects and reserved domains (`example.com`, `example.invalid`, `192.0.2.0/24`).
7. Optional: `pre-commit install`, and a local `.private-denylist` (gitignored, one string per line) for your own hostnames and names.
