# AI Native Project Management

Repository slug: `ai-native-project-management`. Licence: MIT (see `LICENSE`).

A domain-agnostic, AI-drivable project manager. The core knows projects, items, phases, human-review gates,
events and an interchange format. Everything discipline-specific lives in **modules** (data files), so the same core
serves software, learning, writing and anything else.

- **Files are the source of truth** (Markdown with YAML front matter). A SQLite index is a cache and can be rebuilt with `pm reindex`.
- **Three front ends over one core library:** the `pm` CLI, a JSON HTTP API under `/api/v1`, and a server-rendered web UI.
- **Human gates are real.** Agents can create work, but cannot set `ready`, mark `done`, approve a gate or apply an import. Those return exit code 4 or HTTP 403.
- **Project lifecycle:** create, edit, hide, archive, trash, restore and merge projects from the web, the CLI or the API, with undo and an event for each. See `docs/lifecycle.md`.
- **Web hardening:** state-changing web requests must come from the app's own pages (origin check), redirects are validated, and the proxy's user name is the actor when present. Optional proxy-identity mode. See `docs/web-hardening.md`.
- **Interchange format 1.1:** one record per file or JSON object, imported as a dry run first. See `docs/interchange.md`.
- **Seven-house style system** with a toggle on every screen: Console, Cartotheca, Apothecary, Scriptorium, Regatta, Belvedere, Fitzgerald.

## Quick start

```
docker compose build
```

```
cp .env.example .env   # then edit the placeholders
```

```
docker compose up -d
```

First run only: create the storage sentinel after checking that your data directory is the real drive.

```
docker compose run --rm --no-deps pm-app pm init --confirm-storage
```

Open `http://127.0.0.1:8095/` (or the port you set). Without Docker: `pip install -e '.[test]'`, then `make dev`.

## Using it as an agent

```
pm --help        # and: pm <group> --help
pm project list --json
pm item add --project demo --title "Write tests" --json
pm item move 0001 review --json
pm import ./bundle --json          # dry run; applying is human-only
pm project hide demo               # declutter; pm project archive|trash|merge have --dry-run previews
pm trash list                      # trashed projects; restore and purge are human-only
```

Set `PM_ACTOR` so changes are attributed. The web page "Interface reference" lists every command and API route, generated from the running program.

## Populate from existing tickets

```
scripts/populate-from-folder.sh /path/to/tickets                        # dry run: prints what would change
scripts/populate-from-folder.sh /path/to/tickets --stage                # save the plan for review in the web UI
scripts/populate-from-folder.sh /path/to/tickets --apply [--allow-new-projects]
```

Re-running is safe: a re-import changes only what the source owns, never a local edit, and honours the aliases, ignores and
tombstones in the data directory (`pm rules show`). Names that are not plain project names go to Unsorted or to a review
page, never straight into a new project. The folder is mounted read-only into a one-off container. Sample data is never loaded
by an import; use `pm sample load --as-human --yes`. See `docs/import-rules.md`, including how to move projects that an older
import made from placeholder names.

## Layout

```
src/pm/        core library, CLI, API, UI (no discipline words; a test enforces it)
src/pm/adapters/   foreign-system adapters (ticket folder)
src/pm/schemas/    JSON Schemas for every record type and the bundle header
fixtures/      synthetic conformance fixtures and the worked examples (reserved names only)
docs/spec/     generic specification summary and the agent contract
modules/       software, learning, writing (manifests only)
src/pm/samples/    the bundled sample project
scripts/       populate, host wrapper, private-string check
tests/
```

## Checks

```
make check        # tests, then the private-value scan over the tree and the whole git history
```

See `CONTRIBUTING.md`, `SECURITY.md` and `docs/spec/`.

## Status

v0.2 is built: project lifecycle, import field ownership and rules, web hardening, the item page, Import review, Settings, Inbox and Approvals. Milestone M1 adds the full record set, the self-describing `pm` CLI (`pm help --json`), schemas with conformance fixtures, and hardened import and export. There is no login of its own (put it behind a private gate), and there are no API tokens, prompts, runs or backups yet. See docs/screens.md for the pages and `scripts/walkthrough.py` for the acceptance walk-through.
