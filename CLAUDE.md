# Instructions for Claude Code on this repository

Read `AGENTS.md`: it holds the rules for this repository and applies in full.

- Run `make check` before finishing. Tests live in `tests/`; the scan is `sh scripts/check-no-private.sh` (add `--history` to scan every commit).
- Build tests for the private-value scan from strings assembled at run time, so no private-looking literal is ever tracked.
- One commit per ticket, message starting with the ticket id. Never push; never rewrite history.
