# Agent interface

Every command takes `--json` and prints one JSON document on stdout; human text goes to stderr. No server is needed: the CLI works on the data directory.

## Actors

`PM_ACTOR` (or `--actor`) names the caller. `PM_ACTOR_CLASS` is `agent` by default. Class `human` comes from a web session, a human-role token, or the CLI with `--as-human` on an interactive terminal after a typed confirmation.

Refused for agents with exit code 4 and error code `GATE_HUMAN_ONLY`: setting `ready: true`, moving an item to `done`, approving or rejecting a gate, `pm import --apply`, answering a question as a human, and any purge.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | ok |
| 1 | unexpected error |
| 2 | usage |
| 3 | validation failed |
| 4 | refused by a human gate |
| 5 | not found |
| 6 | conflict |
| 7 | storage guard failed |

## JSON envelope

```json
{ "ok": true, "data": {}, "warnings": [], "events": [] }
```

```json
{ "ok": false, "error": { "code": "GATE_HUMAN_ONLY", "message": "...", "hint": "..." } }
```

## Self-description

`pm help --json` lists commands, flags and exit codes. `pm schema list` and `pm schema print <type>` print the JSON Schemas. `pm example <type>` prints a valid record.

## Paste into any repository's agent instructions

```
## Using the PM app
- Record work with the `pm` CLI. Run `pm help --json` and `pm schema list` if unsure.
- Create items with `pm item add`; they are always ready:false. Never set ready:true, never move an item to done, never approve gates, never run `pm import --apply`. Move finished work to `review` and write a log line with what changed and how to verify.
- Ask a question with `pm question ask`; do not guess missing facts, and do not put secrets in any record.
- Before bulk importing, run `pm import <bundle> --dry-run --json` and fix every validation error.
- Set PM_ACTOR to your name so your work is attributed.
```
