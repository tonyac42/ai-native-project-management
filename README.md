# PM app (v0.2 in progress)

A domain-agnostic, AI-drivable project manager. The core knows projects, items, phases, human-review gates,
events and an interchange format. Everything discipline-specific lives in **modules** (data files), so the same core
serves software, learning, writing and anything else.

- **Files are the source of truth** (Markdown with YAML front matter). A SQLite index is a cache and can be rebuilt with `pm reindex`.
- **Three front ends over one core library:** the `pm` CLI, a JSON HTTP API under `/api/v1`, and a server-rendered web UI.
- **Human gates are real.** Agents can create work, but cannot set `ready`, mark `done`, approve a gate or apply an import. Those return exit code 4 or HTTP 403.
- **Project lifecycle:** create, edit, hide, archive, trash, restore and merge projects from the web, the CLI or the API, with undo and an event for each. See `docs/lifecycle.md`.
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
scripts/populate-from-folder.sh /path/to/tickets config/project-map.yaml
```

The v0.1 importer overwrites local project fields and ignores the import rules written by trash and merge. Use it on a fresh store only until ticket 0049 lands.

The folder is mounted read-only into a one-off container. Imported items are never ready; re-running changes nothing.

## Layout

```
src/pm/        core library, CLI, API, UI (no discipline words; a test enforces it)
src/pm/adapters/   foreign-system adapters (ticket folder)
src/pm/schemas/    JSON Schemas for the interchange format
modules/       software, learning, writing (manifests only)
fixtures/      synthetic sample data
scripts/       populate, host wrapper, private-string check
tests/
```

## Status

v0.2 is in progress: no login of its own (put it behind a private gate), no API tokens, no prompts, runs or backups yet. Project lifecycle is built; import field ownership and rules (ticket 0049) are not, so do not re-run an import over a store you have cleaned up.
The licence is not chosen yet.
