# Interchange format 1.1 (1.0 as implemented in v0.1, plus the project fields below)

One record is one Markdown file with YAML front matter, or the same fields as a JSON object. A bundle is a directory
(`bundle.yaml` listing record files), a JSON-lines file whose first line is the bundle header, or a pasted fenced block.

Envelope (all records): `pm_format`, `type`, `id`, `source`, `created`, `updated`; optional `ref`, `title`, `external_ids`, `links`, `x-<namespace>`.
Every type has its own schema in `src/pm/schemas/`: `project`, `item`, `gate`, `question`, `decision`, `note`, `artifact`, `prompt`, `dialogue`, `run` and the `bundle` header. The envelope checks `id` (letters, digits, `.`, `_`, `-`, at most 128 characters, so an id can never be a path), dates (ISO date or datetime) and the 1.1 extension keys.
`gate` is a proposed additive type (a human-review request) not in the original type list.

Added in 1.1 (all optional, additive): on `project`, `hidden` (boolean), `group` (string), `system` (boolean) and
`origin` (`{kind: manual|import|sample|merge, ref?}`); `x-pm.local_fields` (fields a person edited), `x-pm.project_pinned` and
`x-pm.status_before_archive`. A reader of 1.0 keeps them as unknown fields. See `docs/lifecycle.md`.

Rules enforced:

- Same major version is accepted; unknown fields are kept; an unknown major is rejected.
- Import is a dry run unless applied by a human. All records are validated before anything is written.
- Upsert key: `source` plus `external_ids[source]`, falling back to `ref`. Re-running a bundle changes nothing.
- `ready` is forced to `false` on create and never overwritten on update. Imported items are flagged `imported: true`.
- Field ownership: a project from an adapter is create-once, and an item update never touches local fields or `x-pm.local_fields`. See `docs/import-rules.md`.
- Item `project` values that are not slugs (or are placeholders) are raw names and go through the import rules; the source's own string is kept in `x-<source>.project_raw` and its ready flag in `x-<source>.ready`.
- `pm import ... --stage` saves the dry-run plan under `workspace/inbox/plans/` (7 days) for review.
- An import never deletes. Bundle directories reject paths that escape the directory, symbolic links, record files over 5 MB and blobs whose hash is wrong. A body is at most 1,000,000 characters, a bundle at most 50 MB and 10,000 records. YAML aliases are refused in front matter.
- Apply is all or nothing. The checks run first; the writes then run under one lock hold with every touched file remembered, and a failure part way puts every file back (an `import.rollback` event is written) and rebuilds the index.
- Conflicts: an incoming record that differs from the stored one and has an `updated` strictly earlier than the stored record is a conflict. By default the plan lists it, `pm import` exits 6 and nothing is applied. `--on-conflict skip` or `--on-conflict newer` keeps the stored record and still lists the conflict (with both, the stored record is the later one, so they agree here). A tie on `updated` is not a conflict: the incoming record is taken. Adapter imports (ticket folders) are not checked: the source owns its fields.
- Unknown major version: the record (or the whole bundle, if the header has the unknown major) is kept in `workspace/inbox/rejected/` beside `<name>.why.txt` and is not imported. The import reports it and exits 3. The rejected folder is never indexed.
- File drop: `pm inbox scan` (and `POST /api/v1/inbox/scan`) checks what is in `workspace/inbox/`. A file or folder that cannot be read, is not a valid record or bundle, is a symbolic link or has an unknown major goes to rejected with a note; valid ones stay. It applies nothing.
- Export writes every record type. `pm export --project <slug>` takes the project and every record that names it; `--all` takes everything. `--format dir` writes `bundle.yaml`, one file per record and `blobs/<sha256>` for artifacts; `--format jsonl` writes one file. Importing a directory with blobs stores each blob whose hash matches.
- Round trip: the worked examples in `fixtures/examples/` (item, question, decision, run, paste bundle, note and artifact, bundle directory, ticket folder) import and export without loss, apart from what an import adds on purpose (`x-pm` provenance, `imported: true`) and `ready`, which is forced to false. `dropped` is a native status and survives; it is lossy only toward a brain-style folder, which has no such status (export to that profile is not built).
- Conformance fixtures: `fixtures/conformance/valid` and `invalid` hold one JSON file per case (`schema`, `record`, and for invalid ones `why`). Any adapter can reuse them; `tests/test_schemas.py` runs them.

Commands: `pm schema list`, `pm schema print item`, `pm example item` (or `bundle`), `pm schema validate <file>`, `pm import <path> [--dry-run] [--apply] [--on-conflict skip|newer]`, `pm export --project <slug>|--all [--format dir|jsonl] [--out <path>]`, `pm inbox scan`.
Not yet implemented: export profiles other than native, `replace-project` mode (the bundle schema rejects it), `body_base64` artifacts, `pm adopt scan`. The app keeps a bundle record's own `id` (for example `import-0002`) and namespaces it by `source`, rather than allocating a new id.
