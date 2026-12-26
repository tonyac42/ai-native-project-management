# Specification summary

Generic, sanitised summaries of how the app is designed. Nothing here depends on any particular deployment.

| Topic | Where |
|---|---|
| Interchange format (records, bundles, import rules) | `docs/interchange.md`, `docs/import-rules.md` |
| Project lifecycle (hide, archive, trash, merge) | `docs/lifecycle.md` |
| Web hardening | `docs/web-hardening.md` |
| Agent contract (CLI, exit codes, JSON envelope) | `docs/spec/agent-interface.md` |
| Deployment, generic | `docs/deploy-generic.md` |

## Principles

1. Files are the source of truth; the SQLite index is a cache that `pm reindex` rebuilds.
2. The core has no discipline vocabulary. Vocabulary lives in `modules/`.
3. Every UI action has a CLI and API twin, and the web UI is a client of the same library.
4. Agents can create work but are refused at human gates (ready, done, approvals, import apply, purge).
5. Imports are dry runs first, idempotent, all-or-nothing on apply, and never delete.

## Source verification status

Prompt-engineering claims gathered during planning were recalled from memory and have not been re-fetched against their sources. Treat them as unverified; no behaviour of the app depends on them.
