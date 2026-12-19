# Interchange format 1.1 (1.0 as implemented in v0.1, plus the project fields below)

One record is one Markdown file with YAML front matter, or the same fields as a JSON object. A bundle is a directory
(`bundle.yaml` listing record files), a JSON-lines file whose first line is the bundle header, or a pasted fenced block.

Envelope (all records): `pm_format`, `type`, `id`, `source`, `created`, `updated`; optional `ref`, `title`, `external_ids`, `links`, `x-<namespace>`.
Types implemented with their own schema: `project`, `item`, `gate`. Other types validate against the envelope only.
`gate` is a proposed additive type (a human-review request) not in the original type list.

Added in 1.1 (all optional, additive): on `project`, `hidden` (boolean), `group` (string), `system` (boolean) and
`origin` (`{kind: manual|import|sample|merge, ref?}`); `x-pm.local_fields` (fields a person edited), `x-pm.project_pinned` and
`x-pm.status_before_archive`. A reader of 1.0 keeps them as unknown fields. See `docs/lifecycle.md`.

Rules enforced:

- Same major version is accepted; unknown fields are kept; an unknown major is rejected.
- Import is a dry run unless applied by a human. All records are validated before anything is written.
- Upsert key: `source` plus `external_ids[source]`, falling back to `ref`. Re-running a bundle changes nothing.
- `ready` is forced to `false` on create and never overwritten on update. Imported items are flagged `imported: true`.
- An import never deletes. Bundle directories reject paths that escape the directory.

Commands: `pm schema list`, `pm schema print item`, `pm example item`, `pm schema validate <file>`, `pm import <path>`, `pm export --project <slug>`.
Not yet implemented: export profiles other than native, `replace-project` mode, blob artifacts, the file-drop watcher, `pm adopt scan`.
