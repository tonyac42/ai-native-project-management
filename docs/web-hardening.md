# Web hardening behind a reverse proxy

The app has no login of its own. Its web actions run as a human and approve gates, so the gate in front of it is the only
identity check. This page says what the app now checks by itself (H1), and gives the steps for the three hardening options
that change something outside the app (H2, H3, H4). Those three are decisions for whoever runs the proxy; the app does not do
them and nothing in this repository applies them. Replace every `example.com` and placeholder below with your own values.

Assumed layout: a TLS-terminating reverse proxy forwards to the app's port 8080 over plain HTTP, normally passing the original
`Host` header and adding `X-Forwarded-For`, `X-Forwarded-Proto` and `X-Forwarded-Host`. The same app may also be reached
directly on a loopback port for previews and health checks.

## H1. Checks inside the app (built in, no live-stack change)

1. **Same origin.** Every request that can change state (any method except GET, HEAD and OPTIONS) is refused with 403 and no state
   change when it is demonstrably cross-site: an `Origin` that is not ours (or `null`), or no `Origin` and
   `Sec-Fetch-Site: cross-site`. A request with neither header (curl, scripts, the `pm` command, test clients) is allowed, so
   the CLI and the API keep working. The accepted origins are the `Host` header, the first `X-Forwarded-Host` value, and the
   optional `PM_ALLOWED_ORIGINS` list. Only host and port are compared, because TLS ends at the proxy: `https://pm.example.com`
   matches a request the app saw as plain HTTP. Default ports 80 and 443 are normalised away.
2. **Local redirects.** After a form post the app redirects to a `next` path that must start with a single `/`. It never uses
   `Referer`.
3. **Who acted.** When the proxy sends a user name header (default `X-authentik-username`, change it with
   `PM_PROXY_USER_HEADER`), web actions record that name as the actor, class `human`, via `web`, after it is cut to
   `[A-Za-z0-9._@-]` and 40 characters. This is attribution only. In mode `off` it never grants or denies anything, and anyone
   who can reach the app directly can send any name, which is why H3 exists.
4. **Optional proxy identity** (`PM_PROXY_IDENTITY`, default `off`):

   | Mode | Web actions (a non-GET request outside `/api/`) |
   |---|---|
   | `off` | never refused for identity reasons |
   | `username` | refused unless the proxy sent a user name header |
   | `strict` | also refused unless the shared-secret header equals `PM_PROXY_KEY` (constant-time comparison) and, when `PM_REQUIRED_GROUP` is set, the groups header (`|` or `,` separated) lists that group. With no `PM_PROXY_KEY` set it refuses everything, so a half-made setup fails closed |

   Reads (GET), the health check and the JSON API are not gated by this mode. The API acts as an agent and cannot pass a human
   gate. An unknown value of `PM_PROXY_IDENTITY` also fails closed.

The settings are read on every request, so a change to the environment needs a restart of the process, not a rebuild.

## H2. A second gate in the identity provider (browser, owner's decision)

Aim: be sure only the intended group reaches the app, and optionally require a second factor for it.

1. In the identity provider, open the application that fronts the app and check its **policy bindings**. With no binding, any
   signed-in user can open it. Add a binding to the one group that should have access.
2. Optional: add a stage that requires a second factor (one-time code or hardware key) for this application only.
3. Check the session cookie settings of the provider: `SameSite=Lax` or stricter, and a lifetime you accept.
4. Verify as in the section "Verification" below, including the non-member test. That test is the only one that proves the
   binding.

## H3. A shared-secret header from the proxy (proxy edit, owner's decision)

Aim: make the app refuse web actions that did not come through the proxy, for example from another container on the same
network.

1. Generate a long random secret on the host and store it in the proxy's own environment file, not in this repository:
   `openssl rand -hex 32`.
2. In the proxy configuration for the app's site, add the secret to the request sent upstream, and make sure the proxy
   overwrites any copy a client sent. For Caddy:

   ```
   pm.example.com {
       # your sign-in handling here
       reverse_proxy pm-app:8080 {
           header_up X-PM-Proxy-Key {$PM_PROXY_KEY}
       }
   }
   ```

   Check that the proxy also forwards the user name and group headers of your sign-in layer. A config file that is bind-mounted
   into a container needs the container to re-read it after the edit; check how your container sees the file.
3. Give the app the same secret and switch the mode on, in the app's `.env` (not committed):

   ```
   PM_PROXY_IDENTITY=strict
   PM_PROXY_KEY=<the same secret>
   PM_REQUIRED_GROUP=<your group name>
   ```

   `docker-compose.yml` does not list these variables. To pass them, add them under `environment:` yourself as optional values,
   for example `PM_PROXY_IDENTITY: ${PM_PROXY_IDENTITY:-off}`, then restart the app container.
4. Verify (below). Web actions without the header, called directly on the container network, must now answer 403:

   ```
   curl -s -o /dev/null -w "%{http_code}\n" -X POST http://<app-container>:8080/project/<slug>/log -d "text=probe"
   ```

## H4. An edge access policy in front of the proxy (owner's decision)

Aim: a second identity check at the edge, before traffic reaches your network.

1. In the edge provider's access product, create an application for the public hostname and add a policy that allows only the
   identities you choose. Keep the session duration short.
2. Make the origin accept traffic only from the edge (for example by tunnelling, so no port is published to the internet).
3. Decide whether the edge or the identity provider is the one that sends the user name header, and set
   `PM_PROXY_USER_HEADER` to match.
4. Verify (below): a request with no edge session must be redirected to the edge sign-in before it reaches the proxy.

## Verification

Run these from a machine that can reach the public name, and in a private browser window. Replace the host.

```
curl -s -o /dev/null -w "%{http_code}\n" https://pm.example.com/
curl -s -o /dev/null -w "%{http_code}\n" https://pm.example.com/api/v1/status
```

Both must print **302** (a redirect to sign in). A 200 means the gate is not engaging.

Browser tests:

1. A member of the allowed group signs in and reaches the app.
2. A signed-in user who is **not** in the group sees the provider's **Permission denied** page. This proves the binding.
3. From any page on another site, submit a form to `https://pm.example.com/project/<slug>/log`. The app must answer 403
   ("did not come from this site"). From the app's own pages the same action works.
4. With H3 on, open the app normally and approve nothing; then check the event log: `pm events --limit 5` shows your user name
   as the actor of the action you took.

App-side checks that need no proxy:

```
curl -s -o /dev/null -w "%{http_code}\n" -X POST http://127.0.0.1:8095/project/<slug>/log -H "Origin: https://evil.example" -d "text=x"   # 403
curl -s -o /dev/null -w "%{http_code}\n" -X POST http://127.0.0.1:8095/project/<slug>/log -H "Origin: http://127.0.0.1:8095" -d "text=x"  # 303
```

## Remaining limits

- With mode `off`, a process that can reach the app directly can act as a human. H3 closes that path; until then, treat the
  network the app sits on as part of the gate.
- A DNS-rebinding page can pass the same-origin check on a loopback preview because the check trusts the `Host` header. Do not
  expose a preview port beyond loopback.
- The check does not replace a login. If the sign-in layer fails open, the app is open.
