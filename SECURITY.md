# Security

## Reporting

Report a vulnerability privately through the repository's security advisory page. Do not open a public issue with exploit details.

## Model

- The app has no login of its own. Run it behind a private access gate; see `docs/deploy-generic.md`.
- Human gates (ready, done, approvals, import apply, purge) are refused for agent actors. The CLI `--as-human` path is a soft control: another process running as the same operating system user could use it. Attribution and the unattested marker are the defence.
- Web state changes check the request origin; see `docs/web-hardening.md`.

## What never belongs in this repository

Secrets and tokens, private hostnames or addresses, tailnet names, server paths, real personal data. `scripts/check-no-private.sh` and a secret scanner run before commit and in CI. If a secret is ever committed, rotate it first, then rewrite history.
