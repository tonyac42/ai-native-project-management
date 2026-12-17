# Rules for agents working on this repository

- Keep the core free of discipline words (software, learning, writing and so on). `tests/test_core.py` enforces it. Put vocabulary in `modules/`.
- No secrets, private hostnames, private addresses or server paths in any tracked file. Run `sh scripts/check-no-private.sh` before committing.
- Every UI action keeps a CLI and API twin, and agents stay refused at human gates. A change that weakens a gate needs a test and explicit approval.
- Follow the style system in `src/pm/web/static/style.css`: tokens only, no pure black or white, no gradients, no CDN, no emoji, no exclamation marks in copy.
- Comments describe what a function does and the programming concept it uses.

## Using the PM app from another repository

- Record work with the `pm` CLI or POST to `/api/v1`. Items are always created `ready:false`.
- Never set `ready:true`, move an item to `done`, approve a gate or apply an import. Move finished work to `review` and log what changed and how to verify it.
- Set `PM_ACTOR` (or the `X-PM-Actor` header). Do dry runs first. Never put secrets in a record.
