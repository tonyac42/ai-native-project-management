# Screens added in v0.2

Every action on these pages has a command line and API twin, shown at the foot of each page.

| Page | What it does | Twin |
|---|---|---|
| `/item/<ref>` | The whole item: fields, body (rendered safely, never as HTML), log form, history, move to another project, ready toggle. Items mirrored from a source show their source-owned fields read only. | `pm item show`, `pm item log`, `pm item set` |
| `/import` | Check a pasted or uploaded bundle (dry run). Shows the last ticket-folder sync and staged plans. It never applies. | `pm import <path> --stage` |
| `/import/plans/<id>` | Review a staged plan: projects found with a choice for each, skipped files, changes grouped by type, kept local fields. A human applies it. Plans expire after 7 days. | `pm import --plan <id> --apply --as-human --yes` |
| `/import/history` | One row per applied import. | `pm import --plans` |
| `/settings` | Appearance, sample data, import rules and tombstones, index rebuild with a list of unreadable records, storage, about. | `pm sample`, `pm rules`, `pm reindex`, `pm doctor` |
| `/inbox` | Questions waiting for a person. Any actor may ask; only a human answers. | `pm question add|list|answer`, `/api/v1/questions` |
| `/approvals` | Every pending gate with its evidence and what approving would do. A reason can be recorded. | `pm gate approve|reject --reason`, `/api/v1/gates/<id>/approve` |

## Acceptance walk-through

`scripts/walkthrough.py` runs thirteen steps on a temporary data directory. `tests/test_walkthrough.py` runs it with the test client.
`python scripts/walkthrough.py --http` starts a server on a free loopback port and drives it over HTTP with same-origin headers.
Step 13 hashes the source ticket folder before and after. The one manual step, looking at the pages in a browser, needs a person.
