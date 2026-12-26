# Rules for agents working on this repository

- Keep the core free of discipline words (software, learning, writing and so on). `tests/test_core.py` enforces it. Put vocabulary in `modules/`.
- No secrets, private hostnames, private addresses or server paths in any tracked file. Run `sh scripts/check-no-private.sh` before committing.
- Every UI action keeps a CLI and API twin, and agents stay refused at human gates. A change that weakens a gate needs a test and explicit approval.
- Follow the style system in `src/pm/web/static/style.css`: tokens only, no pure black or white, no gradients, no CDN, no emoji, no exclamation marks in copy.
- Comments describe what a function does and the programming concept it uses.

## Using the PM app from another repository

Paste this block into the agent instructions of any repository that records work in the PM app. The same text is in `docs/spec/agent-interface.md`.

```
## Using the PM app
- Record work with the `pm` CLI. Run `pm help --json` and `pm schema list` if unsure.
- Create items with `pm item add`; they are always ready:false. Never set ready:true, never move an item to done, never approve gates, never run `pm import --apply`. Move finished work to `review` and write a log line with what changed and how to verify.
- Ask a question with `pm question ask`; do not guess missing facts, and do not put secrets in any record.
- Before bulk importing, run `pm import <bundle> --dry-run --json` and fix every validation error.
- Set PM_ACTOR to your name so your work is attributed.
```

The HTTP twin of every command is under `/api/v1` (send `X-PM-Actor`). `pm help --json` lists every command.
