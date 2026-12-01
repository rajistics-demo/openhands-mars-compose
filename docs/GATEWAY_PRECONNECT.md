# Gateway preconnect (optional, default off)

When the app claims a warm-pool VM, it can ask the runtime gateway to open
that sandbox's provider WebSocket early, while Agent Server init runs. The
first authenticated `GET /{sandbox_id}/8000/alive` handled by the same gateway
process then reuses that socket instead of dialing. Everything else is the
normal transport, unchanged.

Off by default. Nothing is read, listened on or mounted while off.

## Upgrade from main

Build a new Enterprise image from this repository's `main` branch. The
published `v1.88.0-mars2` ZIP predates gateway preconnect.

- **Docker Compose.** Use the [Enterprise image build instructions](INSTALL_MANUAL.md#5-build-the-images).
  Set `MARS_APP_IMAGE` to the new image tag, keep your existing Compose files
  and settings, and follow [Enable with Compose](#enable-with-compose-single-gateway).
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

`DO_MARS_GATEWAY_PRECONNECT` accepts only `true` or `false`. When it is
`true`, the app requires a plain `http(s)` origin for the private prepare
listener. Both sides require a token of at least 32 characters that differs
from the configured MARS credentials.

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

1. Create the dedicated Secret with the single key `prepare_token`, in the
   install namespace. It must differ from `secrets.existingSecret`:

   ```bash
   kubectl -n <namespace> create secret generic mars-gateway-prepare \
     --from-file=prepare_token=./gateway_prepare_token
   ```

2. Gateway (`doks/helm/charts/mars-doks`):

   ```yaml
   replicaCount:
     gateway: 1
   gatewayPreconnect:
     enabled: true
     port: 8101
     existingSecret: mars-gateway-prepare
   ```

   This switches the gateway command to the launcher, adds the env above,
   mounts only `prepare_token` at `/run/mars-gateway-prepare/`, and adds a
   `prepare` port to the gateway ClusterIP Service. The Ingress still routes
   only port 8100. Rendering fails if the replica count is not 1 or the
   Secret is missing or reused.

3. App (official chart, through the post-renderer): run the post-renderer
   with `MARS_GATEWAY_PREPARE_SECRET=mars-gateway-prepare` next to
   `MARS_SECRET_NAME`. It mounts only `prepare_token` at
   `/run/mars-gateway-prepare/` in exactly the containers it already gives
   MARS credentials to. Then add to the same `env` block of
   `doks/helm/values/openhands-mars.values.yaml`:

   ```yaml
   DO_MARS_GATEWAY_PRECONNECT: "true"
   DO_MARS_GATEWAY_PREPARE_URL: "http://mars-doks-mars-gateway.<namespace>.svc.cluster.local:8101"
   DO_MARS_GATEWAY_PREPARE_TOKEN_FILE: /run/mars-gateway-prepare/prepare_token
   ```

   Set the app side only together with the gateway side. With app env but no
   gateway listener, prepares fail harmlessly (logged, no effect on claims).

## Enable with Compose (single gateway)

Write the token to `${MARS_SECRETS_DIR}/gateway_prepare_token`, then add the
override file to the existing Enterprise Compose command.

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

- Startup: with a bad flag, URL or token, the gateway and app exit with a
  `ValueError` naming the setting. Neither prints the token.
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

  A warm start that used a prepared socket logs `gateway.prepare` /
  `accepted` followed by `gateway.prepare_use` / `hit`. App-side prepare
  failures log the same message with `reason` (`transport_error`,
  `bad_status`) instead of an outcome.

## Disable or roll back

Set `gatewayPreconnect.enabled: false` and remove the three app env entries
and `MARS_GATEWAY_PREPARE_SECRET` (Helm), or drop the override file (Compose),
then redeploy. There is no schema or data change. Delete the prepare Secret
afterwards.
