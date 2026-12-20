# Import rules, field ownership and messy names (v0.2)

An import never undoes a local edit, never turns a punctuation-filled name into a project without a decision, and
remembers every cleanup decision. Nothing here changes a source folder: the importer only reads it.

## Who owns which field

| Record | The source owns (an import may update) | Local (an import never touches) |
|---|---|---|
| Mirrored item | `title`, `status`, `priority`, `assignee`, `depends_on`, `estimate`, `human-required`, `blocked`, `body`, `x-<source>`, `external_ids` | `ready`, `project` when pinned, `tags`, `space`, `task_type`, `effectivity`, `stage`, `due`, anything in `x-pm.local_fields`, notes made here (`x-pm.log`) |
| Project made by an import | `x-<source>` and `external_ids` only | everything else, from the moment it exists |
| Record made in this app | nothing | everything |

- A project from an adapter is **create once**. Archive it, rename it, hide it: a re-import changes none of that.
- A mirrored item's source-owned fields cannot be edited in the app while the source is read-only. The web, the API and the CLI
  answer 403 (exit code 8) with "This ticket belongs to the brain. Change it with bin/tickets; the next sync brings the change here."
- Moving a mirrored item to another project pins it (`x-pm.project_pinned`). An item that is not pinned follows its source only
  when the source's own project string changed; a change in the import rules alone never moves a ticket that is already filed.
- The dry run lists which fields changed and which were kept: "kept 2 local fields".
- The source's own `ready` flag is kept as `x-<source>.ready`, shown as "ready in the brain". It never sets the app's `ready`.

## The rules file

`<data directory>/config/import-rules.yaml`. It is written only by the app (`pm rules`, Settings, trash, merge) and validated on
every read. An invalid file is reported, the app keeps running, imports fall back to no rules and become dry-run only.

```yaml
rules_format: 1
sources:
  brain:
    placeholders: ["unknown", "unassigned", "none", "tbd", "n/a", "-", ""]
    group_separator: " / "
    skip_files: ["TEMPLATE*", "*.example.md", "README.md"]
    aliases: {"new repo (my-app)": my-app}      # normalised raw string -> slug (matched ignoring case)
    ignore: []                                  # raw strings whose tickets are not imported
projects:                                       # defaults for a project when it is first created
  my-app: {title: "My app", module: <module>, project_type: <type>}
tombstones:                                     # slugs removed on purpose; written by trash and merge
  - {slug: old-thing, reason: trashed, at: "2026-01-01T10:00:00Z"}
```

| Command | What it does |
|---|---|
| `pm rules show [--json]` | the effective rules for a source |
| `pm rules explain "<raw>"` | what an import would do with that string, and why |
| `pm rules alias "<raw>" <slug> --as-human --yes` | map a raw string to a project |
| `pm rules ignore-project "<raw>" --as-human --yes` | stop importing tickets with that string |
| `pm rules remove alias\|ignore\|tombstone <value> --as-human --yes` | remove one rule (a removed tombstone lets the project return as new) |
| `pm rules import-map <file> --as-human --yes` | convert a draft `project-map.yaml` once; running it twice changes nothing |

API: `GET /api/v1/rules`, `GET /api/v1/rules/explain?raw=...`, `POST /api/v1/rules` (human only).

## Raw project strings

Each is normalised (trim, strip quotes, Unicode NFKC, collapse whitespace) and gets one status:

| Status | Meaning | What happens |
|---|---|---|
| `existing` | a plain name and a project with that slug exists | tickets go there |
| `alias` | a rule or a review choice maps it | tickets go to that slug |
| `new` | a plain name, no project yet | created in the review page; unattended imports create it only with `--allow-new-projects`, else Unsorted |
| `messy` | contains `/ ( ) : ,` or other punctuation | unattended: Unsorted with a warning; interactive: candidates are proposed and a choice is required |
| `placeholder` | empty, in the placeholder list, or still holds `{{ }}` | Unsorted |
| `ignored` | an ignore rule or choice | not imported |
| `tombstoned` | the project was trashed or merged away on purpose | not imported; the dry run says "removed on purpose, rule <slug>" |

Two different raw strings that would both default to the same slug are a **collision**. It blocks apply until a choice is made.
The system project `unsorted` is created the first time a plan needs it and never created empty.

## Files that are not tickets

A file is skipped, with its reason listed in the dry run, when its name matches a skip pattern, it is not directly inside a status
folder (`backlog`, `needs-input`, `in-progress`, `review`, `done`), its front matter has no `id` or `title`, the id is not 1 to 6
digits, or `id`, `title` or `project` still holds `{{ }}`. The folder name beats a disagreeing front matter `status`, with a warning.

## Checking, staging and applying

```
pm import <folder> --profile brain                      # dry run, unattended; header names folder, branch and commit
pm import <folder> --profile brain --stage              # interactive; saves the plan and prints /import/plans/<id>
pm import --plan <id> [--apply --as-human --yes]        # show or apply a staged plan
pm import --plans                                       # applied imports
```

Staged plans live in `workspace/inbox/plans/` and expire after 7 days. Applying saves the review choices as rules.

## Stores that already hold records from older imports

The app starts and serves such a store as it is. There is no startup migration and no rule rewrites a record. A project that an
older import made from a placeholder (for example one called `unknown`) stays until a person acts. The dry run lists these under
"note: project ... looks like a placeholder". To move them:

```
pm project merge unknown unsorted --dry-run             # preview, then run it with --as-human --yes
pm item set <ref> project=<slug> --as-human --yes       # or move one ticket
```

Both are reversible (`pm project merge --undo <id>`). Items filed by an older import carry no stored raw project string, so a
re-import holds them where they are.

## Sample data

Never loaded by an import or by `scripts/populate-from-folder.sh`. `pm sample status|load|remove` (load and remove are human only)
or Settings. Sample records carry `origin: {kind: sample}`; removing them moves the project to the trash and writes no tombstone.
