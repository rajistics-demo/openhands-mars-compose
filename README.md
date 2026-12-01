# OpenHands Enterprise on DigitalOcean MARS

Run interactive OpenHands conversations and native Automation jobs in DigitalOcean MARS microVMs while keeping the Enterprise control plane on your own Docker Compose host or Kubernetes cluster. A standard native automation run gets one MARS VM; independent runs provide concurrency.

This repository supplies the MARS sandbox provider, authenticated runtime gateway, version-checked image patches and installation tools. Use the official OpenHands Compose stack or the official OpenHands Helm chart with this add-on. The control plane can run on DigitalOcean, AWS or another provider.

The evaluated integration passed **1, 5 and 10 concurrent native jobs**, including persisted completion outcomes and automatic VM cleanup. See [results and screenshots](docs/VALIDATION.md). This is a version-pinned customer evaluation package; a real Gemini conversation and a post-reload follow-up also passed on one MARS VM. Broader LLM workloads, fresh customer onboarding and Kubernetes capacity remain qualification work.

## Helm quick start for optimized warm starts

Use GitHub `main`, OpenHands Enterprise **1.97.1**, Helm chart **0.119.0**,
the `mars-doks` companion chart **0.2.0**, and Agent Server **1.58.2**.
The optimized preset is opt-in. For a fresh site, install both releases with
the pool disabled and verify the baseline first. Use the
[Helm install guide](doks/docs/HELM.md) for the MARS environment, site values,
and Secret setup. For an existing site, keep its release names, namespace,
and site values.

1. From the repository root, set `ENTERPRISE_IMAGE` to a new registry tag
   your cluster can pull. Build and push the image.

   ```sh
   docker build -f doks/docker/enterprise.Dockerfile -t "$ENTERPRISE_IMAGE" .
   docker push "$ENTERPRISE_IMAGE"
   ```

2. Set that image in both Helm releases. Enable the same warm pool in both
   releases using the same MARS config ID and Sandbox Spec. The benchmark
   used one gateway replica, four hot slots, zero paused reserve, and a pool
   maximum of four. The benchmark allowed at least eight sandboxes per
   user. Configure the dedicated gateway prepare Secret and the app's
   internal prepare URL for
   [gateway preconnect](docs/GATEWAY_PRECONNECT.md#enable-with-helm-single-gateway-replica).
   Roll the companion release first, then the OpenHands release so the app
   can see the gateway's preconnect availability marker when it starts.

3. Add [`optimized.values.yaml`](doks/helm/values/optimized.values.yaml)
   as the last values file on the **OpenHands** release. This single file
   selects the settings used in the benchmark. Keep the MARS post-renderer
   on the install or upgrade. These commands assume your namespace, base
   values, and site values are already set. Export `MARS_SECRET_NAME` with
   the name of the existing Kubernetes MARS provider Secret.

   ```sh
   helm upgrade --install "$MARS_RELEASE" ./doks/helm/charts/mars-doks \
     -n "$NAMESPACE" --wait -f "$MARS_SITE_VALUES"

   helm upgrade --install "$OPENHANDS_RELEASE" oci://ghcr.io/openhands/helm-charts/openhands \
     -n "$NAMESPACE" --version 0.119.0 --wait \
     -f "$OPENHANDS_BASE_VALUES" \
     -f doks/helm/values/openhands-mars.values.yaml \
     -f "$OPENHANDS_SITE_VALUES" \
     -f doks/helm/values/optimized.values.yaml \
     --post-renderer doks/helm/postrender/mount_mars_secrets.py
   ```

### Rerun the warm-start benchmark

Use the same image, gateway and warm pool in both runs. For the baseline,
substitute [`warm-eval.values.example.yaml`](doks/helm/values/warm-eval.values.example.yaml)
for the last values file. Wait for four healthy pooled VMs before each
four-request burst and confirm each measured request claimed a pooled VM.
Report the initial warm-up burst separately. Gateway preconnect timed out
during the first burst of our fresh-install smoke test.

Start timing when you send `POST /api/v1/sandboxes`. **Claim** ends when the
create call returns. **Ready** ends at the first successful authenticated
`/alive`. Then run one test command and report its round-trip as **Exec**.

| Fresh EKS Helm median | Claim | Ready | Exec |
|---|---:|---:|---:|
| Baseline, 12 verified warm starts | 2.41 s | 2.55 s | 0.74 s |
| Optimized preset, 8 verified warm starts | **1.45 s** | **1.59 s** | 0.73 s |

The benchmark time covers sandbox startup. Conversation startup includes
additional application and model work.

## What the integration does

- Enterprise creates, identifies, pauses, resumes and deletes MARS sandboxes through its existing Sandbox V1 interfaces.
- The opt-in [warm pool](docs/INSTALL.md#warm-pool) keeps a bounded inventory of hot and paused MARS VMs for one Sandbox Spec.
- The opt-in [Canvas pilot](docs/CANVAS.md) adds Pause to eligible MARS conversations and supports an authenticated live preview when users reopen the same conversation.
- The runtime gateway carries HTTP and WebSocket traffic to Agent Server inside the VM through DO's authenticated port-forward. The VM has no public inbound service URL.
- [Gateway preconnect](docs/GATEWAY_PRECONNECT.md) lets a single gateway replica prepare the authenticated health-check tunnel during warm startup. It turns on automatically only when the warm pool is explicitly enabled, the gateway runs one replica and a dedicated prepare credential is configured, and it is available for Docker Compose and [Helm](doks/docs/HELM.md).
- The VM calls back to Enterprise over HTTPS. Automation keeps run status and completion outcomes in its database, so the native history survives VM cleanup.
- Docker Compose hosts the control plane. MARS provides the job's CPU, memory and workspace. An existing LLM gateway/provider remains a separate part of your model configuration. Allow its resolved hostname through MARS egress using `MARS_LLM_EGRESS_HOSTS`; see the installation guide.

```mermaid
flowchart LR
  A[Native Automation] --> E[Enterprise MARS provider]
  E -->|Create and manage| V[MARS microVM and Agent Server]
  A --> G[Authenticated runtime gateway]
  G -->|Private TCP over WebSocket| V
  V -->|HTTPS native completion| A
  V -->|HTTPS Agent Server callbacks| E
  E --> D[(Ownership and run history)]
  A --> D
```

[Architecture and five integration seams](docs/INTEGRATION_SEAMS.md) explains how this follows the earlier E2B provider pattern and where MARS requires different behavior.

## Sandbox Spec compatibility

The MARS adapter uses the Enterprise Sandbox Spec catalog. Its
`do-mars-agent-server` spec maps to the operator-configured DigitalOcean
MARS environment.

Enterprise’s Sandbox Spec selector and Agent Profile references use the
same ID contract when those features are available in the Enterprise
release. Kubernetes uses that contract to refer to a named runtime
configuration. This Compose package activates a single sandbox backend.
Offering Kubernetes and microVMs in one installation still requires
routing new launches to the selected provider and routing existing
conversations through their saved sandbox binding.

## Before you install

Use a Linux evaluation host with Python **3.11+**, Docker Engine and Docker Compose **2.24.4+**. The tested control-plane host had four vCPUs and 16 GB RAM; this is an observed configuration, not a minimum sizing guarantee.

You also need:

| Prerequisite | What to prepare |
|---|---|
| OpenHands version | Enterprise **1.88.0**, Automation **1.30.0**, Canvas **1.35.0**. The installer fetches the checksum-verified official Compose file for this release. It refuses unsupported patched bases. |
| Enterprise access | Registry access and the Enterprise licence/evaluation entitlement appropriate to your installation. You build the patched images from official released images. |
| MARS access | Your own DO team token and an operator-created environment config using the builtin `openhands` harness. The account used for validation did not support the custom-image path. |
| Public HTTPS | Separate application and runtime hostnames, with DNS/TLS configured by your operator. MARS must reach the callback hostname over egress; scripts calling their own public runtime also need that exact hostname allowed. |
| Baseline | Verify the official stock installation is healthy and can start its first normal conversation before switching to MARS. Take database backups before changing an existing deployment. |

Install Docker using the [official Docker Engine instructions](https://docs.docker.com/engine/install/). The add-on does not install system packages, configure your firewall/DNS, create a DO account or create application users for you.

## Install the add-on

Download the versioned ZIP and checksum from [GitHub Releases](https://github.com/rajistics-demo/openhands-mars-compose/releases), or clone this repository and check out the corresponding release tag. Extract the bundle on the machine that will run Compose.

For the earlier packaged Compose release, download both assets from
[v1.88.0-mars2](https://github.com/rajistics-demo/openhands-mars-compose/releases/tag/v1.88.0-mars2), then run:

```bash
sha256sum -c openhands-enterprise-mars-1.88.0-mars2.zip.sha256
unzip openhands-enterprise-mars-1.88.0-mars2.zip
cd openhands-enterprise-mars-1.88.0-mars2
python3 installer/mars_setup.py --help
```

The setup tool prepares a separate installation directory containing the official Compose file and your private configuration. Keep that directory outside this source checkout. Supply your own credentials there; none are included in the release.

Follow the [step-by-step installation guide](docs/INSTALL.md) for the exact preparation, baseline, configuration, build and activation commands. The setup stages are explicit: preparing files or running checks does not activate the MARS backend.

### Customer configuration

| Setting | Purpose |
|---|---|
| Application HTTPS origin | Enterprise UI/API and native completion callback target. |
| Runtime HTTPS origin | Session-authenticated gateway for Agent Server HTTP/WebSocket traffic. |
| `DO_MARS_CONFIG_ID` | The environment config you registered in your DO team. |
| DO token file | Provider control/port-forward credential, read only on the control plane. |
| Bootstrap init-key file | Must match `OH_SECRET_KEY` in your MARS environment config. |
| Session signing-key file | Signs per-VM JWTs; keep stable across app, worker and gateway. |
| Sandbox admission cap | The staged installer keeps this evaluation at ten per identity. The manual overlay exposes `MARS_MAX_SANDBOXES` for separately qualified configurations. Exceeding the cap can pause the oldest running sandbox; it is not a queue or autoscaler. |

The [environment template](templates/environment.example.yaml) describes the evaluated MARS configuration. Create a new environment config for each release rather than modifying an existing one. Store rendered manifests, secret files and site settings outside git. See the install guide for Linux file ownership/read permissions.

## Start an interactive conversation

After activating the MARS add-on, open Enterprise Canvas, choose **New Chat**, select a configured model and send your prompt. The active sandbox provider is MARS, so the agent's terminal, files and tools run inside a MARS VM while Compose hosts the Enterprise control plane. No separate MARS launch command is needed.

Enterprise creates a new MARS VM when the conversation needs a sandbox and no eligible running sandbox can be reused. Its normal sandbox-grouping settings can place multiple conversations in an existing VM; **New Chat does not guarantee a new VM every time**. Continuing an existing chat uses its assigned sandbox, subject to lifecycle availability. Native automation runs get their own assigned VMs.

The model connection must be funded and usable, and the resolved LLM endpoint must be allowed in the MARS environment config through `MARS_LLM_EGRESS_HOSTS`. A small coding task is a useful first check: ask the agent to write and execute a Python script in `/workspace` and report the observed output. Confirm terminal execution, rather than only a text response. See the [real Gemini conversation and post-reload follow-up results](docs/LLM_VALIDATION.md).

## Validate your installation

After onboarding, use an org-bound API key for your intended evaluation user and organization. The validator verifies its principal and actual organization binding before writing anything.

```bash
export OPENHANDS_HOST=https://app.example.invalid
export OPENHANDS_ORG_ID='<evaluation-org-id>'
export OPENHANDS_EXPECTED_EMAIL='<evaluation-user-email>'
# Set OPENHANDS_API_KEY securely in your shell, outside command history.
python3 validation/run_native_validation.py --runs 1
# After the single run passes, and within your DO quota:
python3 validation/run_native_validation.py --runs 10
```

The validator creates an **inactive** definition and manually dispatches normal native runs. Each job computes a known result, touches 64 MiB of memory, writes a workspace proof, holds for 120 seconds and sends a completion callback. It checks `COMPLETED` status and persisted passing `task_outcome`, and retains native run history. Save validator output outside git because it contains private run identifiers. Confirm resource cleanup in your DO account as well.

These tests do not invoke an LLM. Configure and validate your preferred model separately. To reproduce the stronger simultaneous-process/provider proof or understand the load measurements, read [Live validation](docs/VALIDATION.md).

## How we applied DigitalOcean's guidance

| Guidance | Current behavior |
|---|---|
| Immutable template per release; image digest pinning | Control-plane images are pinned. MARS uses an operator-selected config. Runtime digest pinning was rejected on the evaluated account's custom-image path, so it is not claimed. |
| Short-lived per-VM secrets and egress callbacks | Session-bound expiring JWTs, expiring native run keys and public HTTPS callbacks are implemented. The config-level bootstrap secret is shared, and native run keys remain owner-scoped rather than callback-only. |
| Private HTTP/WebSocket service connectivity | Implemented through authenticated DO port-forward, one WebSocket per TCP connection. Only Agent Server port 8000 is exposed through the gateway. |
| Pause/resume, persistence and reconnect | Plain pause/resume was exercised. Run state/outcomes remain in the control plane. Checkpoint integration, general process restoration, seamless key rotation and in-flight pause fencing remain open. |

The [technical integration contract](docs/INTEGRATION_CONTRACT.md) maps each recommendation to code behavior, evidence and remaining assumptions. It distinguishes implemented behavior from observations and planned work.

## Documentation and review

See the [provider status record](provider.json) for release and pilot validation.

- [Install and configure](docs/INSTALL.md)
- [Architecture and five integration seams](docs/INTEGRATION_SEAMS.md)
- [Technical contract and DO guidance](docs/INTEGRATION_CONTRACT.md)
- [Test results, screenshots and scale measurements](docs/VALIDATION.md)
- [Version compatibility and runtime image selection](docs/VERSIONS.md)
- [Security review and remaining qualification work](docs/SECURITY_REVIEW.md)
- [Rollback and backup compatibility](docs/ROLLBACK.md)
- [Developer tests](docs/DEVELOPMENT.md)

The patches modify licensed OpenHands Enterprise files and grant no additional product rights. Use an Enterprise image you are licensed to use; the new Enterprise modules follow the same product terms. Automation is MIT. The release contains placeholders and sanitized evidence, with no operator credentials or site-specific infrastructure.
