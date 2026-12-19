# Project lifecycle (v0.2)

A project has two independent controls and one location.

| Control | Values | Who may set it |
|---|---|---|
| `status` | `active`, `paused`, `done`, `archived` | A human. An agent may set `paused`, and may archive or restore unless the project's autonomy is `advise`. `done` is human-only. |
| `hidden` | true, false | A human, or an agent unless autonomy is `advise`. Cosmetic only. |
| trashed | folder moved to `trash/projects/<slug>--<time>/` | A human. |

Hidden, archived, finished and system projects are not counted in the header or listed on the Bridge. Pending gates and
human-attention items in hidden or archived projects are never lost: the Bridge carries one quiet line that counts them and links
to the filtered list.

## Commands and routes

Every web action has a command and an API route. Every operation writes an event.

| Operation | CLI | API | Event |
|---|---|---|---|
| Create | `pm project new <slug> --title ... [--module --type --method --autonomy --group --body --outline]` | `POST /api/v1/projects` | `project.create` |
| Edit | `pm project set <slug> field=value ... [--dry-run]` | `PATCH /api/v1/projects/{slug}[?dry_run=true]` | `project.update` |
| Hide, unhide | `pm project hide <slug>`, `pm project unhide <slug>` | `POST /projects/{slug}/hide`, `/unhide` | `project.hide`, `project.unhide` |
| Archive, restore | `pm project archive <slug> [--dry-run]`, `pm project restore <slug>` | `POST /projects/{slug}/archive`, `/restore` | `project.archive`, `project.restore` |
| Trash | `pm project trash <slug> [--confirm <slug>] [--dry-run]` | `POST /projects/{slug}/trash` | `project.trash` |
| Merge | `pm project merge <from> <into> [--dry-run]` | `POST /projects/{slug}/merge` | `project.merge`, one `item.move` per record |
| Undo a merge | `pm project merge --undo <merge-id> [--force]` | `POST /merges/{id}/undo` | `project.unmerge` |
| Restore from trash | `pm trash restore <id-or-slug>` | `POST /trash/{id}/restore` | `project.untrash` |
| List trash | `pm trash list` | `GET /trash` | none |
| Purge | `pm trash purge <id> --as-human --yes --confirm <slug>` | none: not exposed over HTTP | `trash.purge` |
| Project note | `pm project log <slug> "text"` | `POST /projects/{slug}/log` | `project.log` |
| Move an item | `pm item set <ref> project=<slug>` | `PATCH /items/{ref}` | `item.move` |

Trash, merge, restore and purge are human-only. API callers are agents, so they get HTTP 403 when applying them; the previews
(`--dry-run`, `"dry_run": true`) are open to everyone because they change nothing.

## Rules

- **Slugs**: lowercase letters, digits and hyphens, 2 to 40 characters, starting with a letter or digit. Reserved:
  `unsorted`, `new`, `cleanup`, `trash`, `api`, `static`, `export`. A slug held by a trashed project stays reserved until the
  entry is purged. A slug never changes; a new name means a merge into a new project.
- **Trash** needs the typed slug when the project holds items that exist only in this app (`pm`-owned). Items mirrored from a
  source need a single confirmation. Trash writes a tombstone to the import rules; restore removes it.
- **Merge** moves every record of the source into the target, pins mirrored items there (`x-pm.project_pinned`), writes an alias
  and a tombstone to the import rules, and trashes the emptied project. A manifest in `trash/merges/` records every moved
  record with a hash. Undo refuses when a moved record changed since, unless `--force`, which restores the unchanged ones and
  reports the rest.
- **Edit**: fields a person changes are listed in `x-pm.local_fields` so an importer can leave them alone. Changing the module
  or type shows a preview of the phase mapping first: the current phase is kept when the new type has it, otherwise the first
  phase is used. Pending gates stay pending.
- **The unsorted project** (`system: true`) is created the first time something is moved into it. It cannot be trashed,
  archived or merged away.
- **Source folders are never touched.** Only the app's own copy changes.

## Import rules file

`<data directory>/config/import-rules.yaml` holds aliases and tombstones, written by trash, merge, restore and undo:

```yaml
rules_format: 1
sources:
  brain:
    aliases:            # normalised raw project string -> slug
      "kitchen-timer": other
projects: {}
tombstones:             # slugs removed on purpose
  - {slug: kitchen-timer, reason: merged, at: "2026-01-01T10:00:00Z", merged_into: other}
```

The file is replaced atomically. An unreadable file is never overwritten: the operation stops with a message and nothing moves.
The importer that reads these rules, honours tombstones and keeps locally edited fields is a separate step (ticket 0049).
Until it exists, do not re-run an import over a store you have cleaned up: the v0.1 importer ignores these rules.
