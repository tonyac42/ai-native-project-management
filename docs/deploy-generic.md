# Deploying generically

The app is one container with one data volume mounted at `/data`. It has no login of its own, so run it behind
whatever private gate your infrastructure provides (VPN, an authenticating reverse proxy) and never publish its port on a public interface.

1. Choose a data directory on durable storage and verify it is the real mount before starting.
2. Copy `.env.example` to `.env`, set `PM_HOST_DATA_DIR`, `PM_DOCKER_NETWORK` and the loopback port.
3. `docker compose up -d --build`, then once: `docker compose run --rm --no-deps pm-app pm init --confirm-storage`.
4. Check `GET /healthz`. The app refuses to start when the sentinel is missing or the data directory shares the container's filesystem, so an unmounted drive cannot be filled silently.
5. Put the reverse-proxy and access-control configuration in your own infrastructure repository, not here.
6. Behind a reverse proxy, read `docs/web-hardening.md`: the app checks the request origin itself, and the file gives the steps for the optional proxy-side options.
