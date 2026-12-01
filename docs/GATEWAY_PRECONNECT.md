# Gateway preconnect (on by default for eligible installs)

When the app claims a warm-pool VM, it can ask the runtime gateway to open
that sandbox's provider WebSocket early, while Agent Server init runs. The
first authenticated `GET /{sandbox_id}/8000/alive` handled by the same gateway
process then reuses that socket instead of dialing. Everything else is the
normal transport, unchanged.

The installer and the Helm chart turn it on automatically (`auto`) only when
all of these hold: the MARS warm pool is explicitly enabled, the gateway runs
one replica, and a dedicated private prepare credential is configured.
Otherwise it stays off, and nothing is read, listened on or mounted. Warm-pool
provisioning, sizing and cost stay operator-controlled; preconnect never
enables or resizes the pool.

The mode is `DO_MARS_GATEWAY_PRECONNECT_MODE` when it is set, otherwise the
existing boolean `DO_MARS_GATEWAY_PRECONNECT` (unset means off). Generated
Compose and Helm settings keep `DO_MARS_GATEWAY_PRECONNECT` to `true`,
`false` or unset, which the previous preconnect-capable image parses as a
boolean, and signal default activation only with
`DO_MARS_GATEWAY_PRECONNECT_MODE=auto`, which that image ignores: it runs the
public listener only.

| Mode | Meaning |
|---|---|
| off (`_MODE=false`, or `DO_MARS_GATEWAY_PRECONNECT=false` without `_MODE`, or both unset) | Off. An explicit `false` always wins over default activation. |
| `auto` (`_MODE=auto`) | Default activation. Optional: an absent, malformed or unreadable token, a missing prepare address (app), or a prepare listener that cannot start only leaves preconnect off. The public gateway keeps serving port 8100 and claims are never affected. One bounded log record, `gateway.prepare_setup` / `unavailable`, names the error class only. |
| `true` (`DO_MARS_GATEWAY_PRECONNECT=true`) | Explicit opt-in, unchanged: a bad setting stops startup with a `ValueError`. |

Both sides resolve the mode, token and prepare address once at process
startup. A claim never reads configuration files, so configuration changes
take effect at the next rollout; until then a stale app setting at most
sends best-effort prepares that fail harmlessly and never affect a claim.

## Upgrade from main

Build a new Enterprise image from this repository's `main` branch (package
`1.88.0-mars3`). The published `v1.88.0-mars2` ZIP predates gateway
preconnect.

- **Existing installer-managed `mars2` site.** The installer is pinned to its
  own package version: the `mars3` `installer/mars_setup.py` refuses
  `init`, `check`, `status` and every other command against an install
  directory created by `mars2`, and the `mars2` installer likewise refuses a
  `mars3` directory. Do not copy or edit install directories to get around
  this; nothing migrates installer state, volumes or data. Choose one:
  - keep the existing site and upgrade it through the manual Compose path
    below (your existing Compose files and settings, the new image, and the
    matching `compose/docker-compose.mars-preconnect.yml` from the same
    `mars3` checkout); or
  - install `mars3` fresh in a separate install directory and Compose
    project, following [INSTALL.md](INSTALL.md).
- **Docker Compose (manual).** Build with the [Enterprise image build
  instructions](INSTALL_MANUAL.md#5-build-the-images), using a `1.88.0-mars3`
  tag for this candidate. Set `MARS_APP_IMAGE` to that tag, keep your existing
  Compose files and settings, and follow
  [Enable with Compose](#enable-with-compose-single-gateway) with the override
  file from the same checkout as the image.
- **Helm.** Use the [Helm image build and upgrade instructions](../doks/docs/HELM.md).
  Set both the OpenHands and MARS companion releases to the new Enterprise image
  tag. Keep your existing namespace, release names, and site values, and follow
  [Enable with Helm](#enable-with-helm-single-gateway-replica).

Keep the warm pool enabled and wait for a healthy pooled VM before testing.
Use the [verification steps](#verify) to confirm that authenticated `/alive`
reuses the prepared socket.

## Scope

- Only warm-pool claims (`_start_sandbox_from_pool`) send a prepare request.
  Cold creates, resumes and all runtime traffic are unchanged.
- A prepared socket serves exactly one request: an authorized, body-less,
  query-less `GET .../8000/alive` with no `Upgrade` header. Every other
  request, including the atypical ones above, uses the normal transport and
  never consumes a slot.
- Never waits: a slot still handshaking, expired (15 s), failed or bound to a
  different provider VM or session key is a miss, and the request dials
  normally.
- A prepared attempt gets at most 0.5 s to return response headers, and its
  socket's close handshake is bounded. If it fails before any response, the
  gateway authorizes the request again against the current row (a pause or
  key rotation in between fails closed with no dial) and makes exactly one
  fresh attempt. Nothing else is ever retried.
- Prepare requests are best effort: they never delay, fail or retry a claim.

## Configuration

| Process | Variable | Value |
|---|---|---|
| gateway | `DO_MARS_GATEWAY_PRECONNECT` | `true` |
| gateway | `DO_MARS_GATEWAY_PREPARE_TOKEN_FILE` | path to the prepare token |
| gateway | command | `python -m openhands.app_server.sandbox.do_mars_gateway_server --port 8100 --prepare-port 8101` |
| app (every process with `DO_MARS_TEAM_TOKEN_FILE`) | `DO_MARS_GATEWAY_PRECONNECT` | `true` |
| app | `DO_MARS_GATEWAY_PREPARE_URL` | internal origin of the prepare listener, e.g. `http://mars-gateway:8101` |
| app | `DO_MARS_GATEWAY_PREPARE_TOKEN_FILE` | path to the same prepare token |

`DO_MARS_GATEWAY_PRECONNECT_MODE` accepts `auto`, `true` or `false`;
`DO_MARS_GATEWAY_PRECONNECT` is the boolean (it also accepts `auto` for
manual use, which the previous image rejects). The app
requires a plain `http(s)` origin for the private prepare listener. In
`auto` the destination is only the deployment-controlled
`DO_MARS_GATEWAY_PREPARE_URL` environment value (`_FILE` is ignored). Helm
`auto` also sets `DO_MARS_GATEWAY_PREPARE_AVAILABLE_FILE` to a marker
published by the gateway release: only its presence is checked, so a changed
marker can switch prepares off but never redirect the token or session key. Both sides require a token of at least 32 characters
that differs from the configured MARS credentials. Authenticated `/alive`,
the fresh-socket fallback, Agent Server and quotas are unchanged.

### Prepare token

A dedicated credential that only authorizes prepare requests between the app
and the gateway. Generate a fresh value, store it in its own secret (never as
a copy of any MARS credential), and give it only to the gateway and app
processes:

```bash
(umask 077 && python3 -c 'import secrets; print(secrets.token_urlsafe(48))' > gateway_prepare_token)
```

Both sides read it once at startup: to rotate, update the secret and restart
the gateway and app processes.

### Prepare listener

The prepare listener (`--prepare-port`, default 8101) serves only
`POST /prepare/{sandbox_id}`. It needs the prepare token
(`X-Mars-Gateway-Prepare-Token`) and the sandbox's own session key
(`X-Session-API-Key`), checked like any gateway request (scoped key, current
row, `RUNNING`). Expose it on cluster-internal networking only; never route it
from an Ingress, load balancer or public port. The public listener has no
prepare route.

## Routing requirement

Prepared sockets live in one gateway process. The prepare request and the
later `/alive` must reach the same process, or the prepare is wasted (a miss
is safe: it dials normally, but saves nothing).

- Supported: a single gateway process (one replica). The Helm chart enforces
  this: enabling preconnect with `replicaCount.gateway` other than 1 fails to
  render.
- Not provided (separate gap): multi-replica routing. It needs one
  deterministic sandbox-ID-to-owner mapping applied to both the public and
  the prepare listener. Two independent consistent-hash pools, one per
  Service port, can build different rings and send the two requests to
  different pods. Use one ring over the same pod set, keyed on the sandbox
  ID, for both ports, or an existing router that guarantees this.

## Enable with Helm (single gateway replica)

The two releases are configured and upgraded independently; either order is
safe.

1. Create the dedicated Secret with the single key `prepare_token`, in the
   install namespace. It must differ from `secrets.existingSecret`:

   ```bash
   kubectl -n <namespace> create secret generic mars-gateway-prepare \
     --from-file=prepare_token=./gateway_prepare_token
   ```

2. Gateway (`doks/helm/charts/mars-doks`). With the warm pool enabled
   (`doMars.pool.enabled: true`) and one replica, naming the Secret is
   enough; `gatewayPreconnect.enabled` defaults to `auto`:

   ```yaml
   gatewayPreconnect:
     existingSecret: mars-gateway-prepare
   ```

   The gateway then runs the launcher with `DO_MARS_GATEWAY_PRECONNECT_MODE=auto`
   (the boolean stays unset),
   mounts only `prepare_token` at `/run/mars-gateway-prepare/` with
   `optional: true` (a missing Secret never blocks the pod), adds a `prepare`
   port to the ClusterIP Service, and publishes the availability marker
   ConfigMap `mars-gateway-prepare-endpoint` (`<existingSecret>-endpoint`).
   Its `prepare_url` value is informational only; the app never sends to it.
   The Ingress still routes only port 8100. If the pool is off, the replica
   count is not 1 or the Secret is not named, nothing changes. Rendering fails
   if the Secret is `secrets.existingSecret`. `enabled: true` keeps the strict
   opt-in (rendering fails without its requirements); `enabled: false` always
   keeps it off.

3. App (official chart, through the post-renderer). Record the binding in the
   OpenHands site values `env`, so every later upgrade keeps it even when
   nothing is exported in the shell:

   ```yaml
   env:
     DO_MARS_POOL_ENABLED: "true"   # already set when the warm pool is on
     MARS_GATEWAY_PREPARE_SECRET: mars-gateway-prepare
     # Pinned destination: the gateway Service's internal prepare origin.
     DO_MARS_GATEWAY_PREPARE_URL: "http://mars-doks-mars-gateway.<namespace>.svc.cluster.local:8101"
   ```

   With the pool enabled, that binding and the pinned URL, the post-renderer
   sets `DO_MARS_GATEWAY_PRECONNECT_MODE=auto` and mounts, optionally, the token
   and the gateway's availability marker at `/run/mars-gateway-prepare/` in
   exactly the containers it already gives MARS credentials to. Without the
   pinned URL nothing changes. Prepares go only to the pinned URL, and only
   while the marker was present when the app started. After changing the
   gateway release's preconnect setting, restart the app deployment
   (`kubectl -n <namespace> rollout restart deployment/openhands`) so it
   picks up the marker; until then a stale app at most sends prepares that
   fail harmlessly. Default activation needs the binding in the values `env`:
   a shell-only `MARS_GATEWAY_PREPARE_SECRET` fails the render with a message
   saying so. When both are set they must match. Set
   `DO_MARS_GATEWAY_PRECONNECT_MODE: "false"` (or
   `DO_MARS_GATEWAY_PRECONNECT: "false"`) in the values `env` to opt the app
   out.

   Existing explicit opt-in (`DO_MARS_GATEWAY_PRECONNECT: "true"` with
   `DO_MARS_GATEWAY_PREPARE_URL` and `DO_MARS_GATEWAY_PREPARE_TOKEN_FILE`)
   renders exactly as before with a shell or values binding. Without a
   binding, a setup that delivers its token itself (its own volume mount
   covering the token file, or `DO_MARS_GATEWAY_PREPARE_TOKEN` via
   `valueFrom`) is left unchanged; otherwise rendering fails instead of
   starting an app that cannot read its token.

## Enable with Compose (single gateway)

**Installer (`installer/mars_setup.py`).** A fresh `init` generates
`secrets/gateway_prepare_token` and copies the override. `check`/`up --mars`
add it automatically, with `DO_MARS_GATEWAY_PRECONNECT_MODE=auto` and the
boolean `DO_MARS_GATEWAY_PRECONNECT=false` (for earlier images), when
`DO_MARS_POOL_ENABLED=true` and the token is readable by the gateway (uid/gid
42420) without being world-accessible. Give it the same permissions as the
other gateway secrets ([INSTALL.md](INSTALL.md#4-configure-your-mars-environment-and-secrets)):

```bash
sudo chown root:42420 "$MARS_INSTALL_DIR/secrets/gateway_prepare_token"
sudo chmod 0640 "$MARS_INSTALL_DIR/secrets/gateway_prepare_token"
```

`check` reports `gateway preconnect on (auto)`, or why it stays off (a
warning, never a failure, in `auto`). Compose runs exactly one
`mars-gateway`. Set `DO_MARS_GATEWAY_PRECONNECT=false` in `site.env` to keep
it off, or `true` to make every token problem a `check` failure.

**Manual Compose.** Write the token to
`${MARS_SECRETS_DIR}/gateway_prepare_token` (mode 0640, group 42420), then
add the override file to the existing Enterprise Compose command. Without
`DO_MARS_GATEWAY_PRECONNECT` in your env file the override uses `true`.

```bash
docker compose -f "$ENTERPRISE_COMPOSE" -f compose/docker-compose.mars.yml \
  -f compose/docker-compose.mars-preconnect.yml \
  --env-file /etc/openhands-mars/mars.env up -d
```

It adds the env and the `mars_gateway_prepare_token` secret to `app`,
`worker` and `mars-gateway`, switches the gateway command to the launcher, and
exposes 8101 on the Compose network only. Port 8100 publishing is unchanged.

## Verify

Non-secret checks that show it is on and working:

- Startup: with `true` and a bad flag, URL or token, the gateway and app
  exit with a `ValueError` naming the setting. With `auto` they log
  `gateway.prepare_setup` / `unavailable` and carry on without preconnect.
  Neither prints the token.
- Public listener unchanged: `GET /alive` returns 200, and there is no
  prepare route on the public port.
- Prepare listener: from inside the cluster or Compose network, `POST
  /prepare/x` without the token returns 401.
- Logs: the gateway logs one bounded record per prepare or use outcome,
  message `do_mars.gateway_prepare`, with no sandbox IDs, URLs, keys or tokens:

  | `mars_operation` | `mars_outcome` |
  |---|---|
  | `gateway.prepare` | `accepted`, `duplicate`, `busy`, `open_failed`, `expired`, `cancelled` |
  | `gateway.prepare_use` | `hit`, `miss_pending`, `miss_expired`, `miss_failed`, `miss_mismatch`, `stale_fallback` |
  | `gateway.prepare_setup` | `unavailable` (`auto` only: token, prepare address or listener unusable; preconnect off) |

  A warm start that used a prepared socket logs `gateway.prepare` /
  `accepted` followed by `gateway.prepare_use` / `hit`. App-side prepare
  failures log the same message with `reason` (`transport_error`,
  `bad_status`) instead of an outcome.

## Disable or roll back

There is no schema or data change.

- **Compose installer:** set `DO_MARS_GATEWAY_PRECONNECT=false` in
  `site.env`, then `check --stage mars` and `up --mars`. Manual Compose: drop
  the override file and redeploy.
- **Helm:** set `DO_MARS_GATEWAY_PRECONNECT: "false"` in the OpenHands values
  `env` (or remove `MARS_GATEWAY_PREPARE_SECRET` and any explicit preconnect
  entries) and upgrade that release; then set `gatewayPreconnect.enabled:
  false` and upgrade the `mars-doks` release. Delete the prepare Secret
  afterwards.

**Rolling back images.** The previous preconnect-capable image (published
`main` before this change) ignores `DO_MARS_GATEWAY_PRECONNECT_MODE` and
starts in normal mode with this package's generated Compose and Helm
settings, so its image can be rolled back alone. Images from before gateway
preconnect (such as the published `v1.88.0-mars2` ZIP) have no
`do_mars_gateway_server` launcher: when crossing that boundary, roll back the
image and the packaging (Compose files or chart and post-renderer) together,
after disabling preconnect as above. See also [ROLLBACK.md](ROLLBACK.md).

## Related: shared warm-pool init tunnel (experimental, default off)

`DO_MARS_INIT_TUNNEL_REUSE=true` on the app processes (`true` or `false`;
default `false`) makes a warm-pool claim send its existing `GET /api/init`
and authenticated `POST /api/init` over one provider WebSocket and one
keep-alive loopback TCP connection, owned by that claim. It is meant for a
matched A/B with the same image; cold creates and the flag-off path are
unchanged, as are the init checks, POST authentication, gateway preconnect
and `/alive`. If the shared connection is gone before a request is written,
that request uses a fresh tunnel as before (`do_mars.init_tunnel_fresh`). A
POST that may have been sent is never replayed: it fails like any other
unconfirmed init and the claim is cleaned up. When both requests share the
transport the app logs one `do_mars.init_tunnel_shared` record, which
carries no IDs, URLs or keys. On Helm, set it in the OpenHands values `env`.
