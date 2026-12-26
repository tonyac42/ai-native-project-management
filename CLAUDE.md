# Instructions for Claude Code on this repository

Read `AGENTS.md`: it holds the rules for this repository and applies in full.

- Run `make check` before finishing. Tests live in `tests/`; the scan is `sh scripts/check-no-private.sh` (add `--history` to scan every commit).
- Build tests for the private-value scan from strings assembled at run time, so no private-looking literal is ever tracked.
- One commit per ticket, message starting with the ticket id. Never push; never rewrite history.

## Using the PM app from another repository

```
## Using the PM app
- Record work with the `pm` CLI. Run `pm help --json` and `pm schema list` if unsure.
- Create items with `pm item add`; they are always ready:false. Never set ready:true, never move an item to done, never approve gates, never run `pm import --apply`. Move finished work to `review` and write a log line with what changed and how to verify.
- Ask a question with `pm question ask`; do not guess missing facts, and do not put secrets in any record.
- Before bulk importing, run `pm import <bundle> --dry-run --json` and fix every validation error.
- Set PM_ACTOR to your name so your work is attributed.
```
