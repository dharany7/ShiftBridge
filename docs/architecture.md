# ShiftBridge Architecture

**ShiftBridge** bridges local rootless Podman development (**PodForge**, RHEL 9 + Quadlet) into enterprise-ready Kubernetes/OpenShift deployment on **Red Hat OpenShift Developer Sandbox**, backed by an automated **GitHub Actions -> Buildah -> Trivy -> Quay.io -> `oc`** CI/CD pipeline.

---

## 1. End-to-End Architecture Diagrams

### CI/CD Pipeline Flow (`.github/workflows/pipeline.yml`)

```mermaid
flowchart LR
    Commit["Git Push or PR to main"] --> Lint["Job 1: lint (hadolint, yamllint, Python compile and unit tests)"]
    Lint --> Build["Job 2: build-and-scan (Buildah builds shiftbridge-api and shiftbridge-nginx)"]
    Build --> Trivy["Trivy Image Scan Gate (Severity HIGH,CRITICAL fails build on findings)"]
    Trivy -->|Pass on main push or dispatch| Quay["Push Images to quay.io/dharany7/* (SHA tag and latest)"]
    Trivy -->|PR only| PRDone["PR Verified (No Registry Push or Cluster Deploy)"]
    Quay --> Deploy["Job 3: deploy (oc login, verify shiftbridge-secrets, oc apply manifests, oc set image)"]
    Deploy --> Rollout["oc rollout status (Wait for Postgres, Redis, API, Nginx and print Route URL)"]
```

### OpenShift Runtime Topology (`manifests/`)

```mermaid
flowchart TB
    Client["External HTTPS Client"] --> Route["OpenShift Route: shiftbridge (Edge TLS + HTTP Redirect)"]
    Route --> SvcNginx["Service: shiftbridge-nginx (ClusterIP :8080)"]
    SvcNginx --> PodNginx["Deployment/Pod: shiftbridge-nginx (Nginx :8080, UBI 9, arbitrary UID:0)"]

    PodNginx -->|/nginx-health| PodNginx
    PodNginx -->|proxy_pass /| SvcApi["Service: shiftbridge-api (ClusterIP :8000)"]

    HPA["HPA: shiftbridge-api (1 to 5 replicas at 70% CPU)"] -.->|scales| PodApi
    SvcApi --> PodApi["Deployment/Pod: shiftbridge-api (FastAPI :8000, UBI 9, arbitrary UID:0)"]

    PodApi --> SvcPg["Service: shiftbridge-postgres (ClusterIP :5432)"]
    PodApi --> SvcRedis["Service: shiftbridge-redis (ClusterIP :6379)"]

    SvcPg --> PodPg["Deployment/Pod: shiftbridge-postgres (sclorg/postgresql-16-c9s)"]
    PodPg --> PVC["PVC: shiftbridge-postgres-data (1Gi ReadWriteOnce)"]

    SvcRedis --> PodRedis["Deployment/Pod: shiftbridge-redis (sclorg/redis-7-c9s :6379)"]
    PodRedis --> EmptyRedis["emptyDir: /data (ephemeral cache)"]

    CM["ConfigMap: shiftbridge-config"] -.->|env vars| PodApi
    CM -.->|env vars| PodPg
    Sec["Secret: shiftbridge-secrets (created via oc create secret)"] -.->|/run/secrets + env| PodApi
    Sec -.->|DB password| PodPg
    Sec -.->|Redis password| PodRedis
```

---

## 2. Core OpenShift & Kubernetes Concepts

### Pod vs. Container
In **PodForge**, each service ran as an isolated rootless Podman container attached to a shared bridge network (`podforge.network` with `aardvark-dns`). In **OpenShift/Kubernetes**, the atomic unit of scheduling is the **Pod**, not the raw container:
- **Shared namespaces & storage:** Every container inside a Pod shares one network namespace (`localhost`, single Pod IP), optional IPC/process visibility, and declared volumes (`emptyDir`, `Secret`, `ConfigMap`, `PersistentVolumeClaim`).
- **One concern per Deployment:** Rather than packing Nginx, FastAPI, PostgreSQL, and Redis into a single monolithic multi-container Pod, ShiftBridge splits each tier into its own **Deployment** and **ClusterIP Service** (`shiftbridge-nginx`, `shiftbridge-api`, `shiftbridge-postgres`, `shiftbridge-redis`).
- **Why this matters:** Splitting tiers allows `shiftbridge-api` to scale horizontally from 1 to 5 Pods via `HorizontalPodAutoscaler` (`manifests/hpa.yaml`) without duplicating the stateful PostgreSQL Pod (`shiftbridge-postgres-data` `ReadWriteOnce` PVC) or the Nginx proxy tier unnecessarily.

### `Deployment` (`apps/v1`) vs. Legacy `DeploymentConfig` (`apps.openshift.io/v1`)
OpenShift historically introduced **`DeploymentConfig` (DC)** before Kubernetes **`Deployment`** became GA:
- **`DeploymentConfig` (legacy OpenShift-specific):** Controlled `ReplicationController` objects, provided built-in OpenShift `ImageChange` / `ConfigChange` triggers and custom lifecycle deployment hook Pods, and is now deprecated in modern OpenShift 4 releases.
- **`Deployment` (standard Kubernetes `apps/v1`, used in ShiftBridge):** Declaratively manages `ReplicaSet` objects, supports rolling updates with `maxSurge`/`maxUnavailable`, integrates natively with `autoscaling/v2` (`HorizontalPodAutoscaler`), works identically across OpenShift and upstream Kubernetes, and still supports full revision management via `oc rollout history` and `oc rollout undo`.

### Why OpenShift `restricted-v2` SCC Blocks Root & Fixed UIDs
By default, OpenShift projects (including Red Hat Developer Sandbox) enforce the **`restricted-v2` Security Context Constraint (SCC)** at pod admission time. Compared to permissive container runtimes or Podman defaults:
1. **No root (`UID 0`) and no privilege escalation:** `restricted-v2` requires `allowPrivilegeEscalation: false`, `capabilities.drop: ["ALL"]`, `runAsNonRoot: true`, and `seccompProfile.type: RuntimeDefault`. Containers running as `root` (such as upstream `nginx` listening on port `80` or standard Postgres images expecting `chown` at startup) are rejected by the admission controller or fail at runtime.
2. **Arbitrary namespace-assigned UIDs (no hardcoded `runAsUser`):** OpenShift assigns each project/namespace a dedicated UID range (for example `1000680000/10000` in namespace annotations) and injects an arbitrary UID from that range into every Pod. Hardcoding `runAsUser: 1001` in a Deployment manifest will fail admission if `1001` is outside the project's UID range. ShiftBridge therefore omits `runAsUser` in all four `manifests/deployment-*.yaml` files while keeping `USER 1001` in `Containerfile`s as a safe non-root local default for `buildah`/`podman` and `restricted-v2` compatibility.
3. **GID `0` (`root` group) ownership & `g=u` permissions:** When OpenShift launches a container with an arbitrary UID, it always sets the process primary/supplemental group to **GID `0`**. In `api/Containerfile` and `nginx/Containerfile`, runtime directories (`/app`, `/opt/venv`, `/var/log/nginx`, `/var/cache/nginx`, `/etc/nginx`, etc.) are assigned group `0` (`chgrp -R 0`) with group permissions equal to user permissions (`chmod -R g=u`) so any arbitrary UID in GID `0` operates identically to `UID 1001`.
4. **Unprivileged ports (`> 1024`):** With `ALL` capabilities dropped (including `CAP_NET_BIND_SERVICE`), processes cannot bind ports below `1024`. Every ShiftBridge service binds an unprivileged port: Nginx on `8080`, FastAPI on `8000`, PostgreSQL on `5432`, and Redis on `6379`.
5. **Writable paths via `emptyDir` & arbitrary-UID base images:**
   - **Nginx & API:** Write PIDs, temp buffers, and scratch files to `emptyDir` volumes mounted at `/tmp` (and `/var/cache/nginx`, `/var/log/nginx` for Nginx) so runtime writes succeed even with an arbitrary UID and read-only/ephemeral container layers.
   - **PostgreSQL (`quay.io/sclorg/postgresql-16-c9s`):** Unlike upstream `postgres:16-alpine` (which initializes as root and uses `gosu`/`su-exec`), Red Hat's Software Collections PostgreSQL image is built for OpenShift arbitrary UIDs (using `nss_wrapper` and group-`0` permissions) and persists data on PVC `shiftbridge-postgres-data` (`1Gi`, `/var/lib/pgsql/data`) alongside `emptyDir` mounts at `/var/run/postgresql` and `/tmp`.
   - **Redis (`quay.io/sclorg/redis-7-c9s`):** Runs `redis-server --bind 0.0.0.0 --port 6379 --appendonly yes --dir /data` reading `/run/secrets/redis_password`, backed by `emptyDir` volumes at `/data` and `/tmp` under `restricted-v2`.

### What an OpenShift `Route` Adds Over Standard Kubernetes `Ingress`
ShiftBridge exposes external HTTPS traffic via `manifests/route.yaml` (`route.openshift.io/v1` `Route` named `shiftbridge`):
- **Built-in cluster router:** OpenShift includes a managed HAProxy-based router out of the box—Developer Sandbox users do not need to deploy or maintain a separate `ingress-nginx` controller.
- **Automatic wildcard DNS & TLS:** Leaving `spec.host` unset automatically generates a valid route hostname (`shiftbridge-<namespace>.apps.<cluster>.openshiftapps.com`) with a cluster-managed wildcard TLS certificate.
- **Native TLS termination policies:** Supports `edge` (TLS terminated at the router, plain HTTP internally to `shiftbridge-nginx:8080`), `passthrough`, and `reencrypt`, plus `insecureEdgeTerminationPolicy: Redirect` to automatically redirect HTTP `80` requests to HTTPS `443`.
- **Advanced traffic controls & CLI ergonomics:** Supports weighted canary `alternateBackends` traffic splitting, sticky-session cookies, and one-command discovery (`oc get route shiftbridge`).

---

## 3. From `podman kube generate` to Clean OpenShift Manifests

A key migration workflow in ShiftBridge is translating a working rootless Podman stack into declarative OpenShift YAML:

1. **Generate initial draft (`scripts/podman-kube-generate-draft.yaml`):**
   Running `podman kube generate` against a running PodForge/Podman pod or container set produces a raw Kubernetes `Pod` (or `Deployment`) YAML draft containing single-Pod co-located containers, `hostPort` bindings, Podman-specific annotations, and inline environment values.
2. **Decompose into independent Deployments & Services:**
   The monolithic generated Pod is split into four independent `Deployment` manifests (`deployment-postgres.yaml`, `deployment-redis.yaml`, `deployment-api.yaml`, `deployment-nginx.yaml`) paired with four `ClusterIP` `Service` definitions (`service-*.yaml`) using stable Kubernetes DNS (`shiftbridge-postgres`, `shiftbridge-redis`, `shiftbridge-api`, `shiftbridge-nginx`).
3. **Externalize configuration & secrets:**
   Non-sensitive connection defaults move to `manifests/configmap.yaml` (`shiftbridge-config`), while credentials move out of plaintext YAML into a cluster `Secret` (`shiftbridge-secrets`, created imperatively with `oc create secret generic` and documented via placeholders in `manifests/secret.example.yaml`).
4. **Replace Podman volumes with Kubernetes storage:**
   `podman-postgres-data` becomes `manifests/pvc.yaml` (`shiftbridge-postgres-data`, `1Gi` `ReadWriteOnce`), while transient caches/PIDs/logs use `emptyDir` mounts.
5. **Harden for `restricted-v2` SCC & production scaling:**
   Each Deployment receives `securityContext` hardening (without fixed `runAsUser`), explicit CPU/memory `requests` and `limits` (sized for Red Hat Developer Sandbox quotas), `readinessProbe` + `livenessProbe` checks, an edge-TLS `Route` (`manifests/route.yaml`), and CPU-based `HorizontalPodAutoscaler` (`manifests/hpa.yaml`).

---

## 4. Service & Port Contract Summary

| Component | Kind / Resource | Service / Hostname | Port | Storage / Backing | Security / Probes |
|---|---|---|---|---|---|
| **Route** | `Route` (`shiftbridge`) | Auto `*.apps.*` | `443 -> 8080` | Edge TLS + HTTP Redirect | Targets `Service/shiftbridge-nginx` |
| **Nginx** | `Deployment` + `Service` | `shiftbridge-nginx` | `8080` | `emptyDir` (`/tmp`, cache, logs) | `restricted-v2`, `/nginx-health` probes |
| **FastAPI API** | `Deployment` + `Service` + `HPA` | `shiftbridge-api` | `8000` | `emptyDir` (`/tmp`), Secret `/run/secrets` | `restricted-v2`, `/health` probes, HPA 1–5 (70% CPU) |
| **PostgreSQL** | `Deployment` + `Service` | `shiftbridge-postgres` | `5432` | PVC `shiftbridge-postgres-data` (`1Gi`) | `quay.io/sclorg/postgresql-16-c9s`, `pg_isready` probes |
| **Redis** | `Deployment` + `Service` | `shiftbridge-redis` | `6379` | `emptyDir` (`/data`, `/tmp`) | `quay.io/sclorg/redis-7-c9s`, `redis-cli` auth probes |

For day-2 rollouts, log inspection, and troubleshooting playbooks, see [docs/rollback.md](rollback.md). For setup and end-to-end verification commands, see [README.md](../README.md).
