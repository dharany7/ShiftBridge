# ShiftBridge

**ShiftBridge** evolves the local **PodForge** stack (rootless Podman + Quadlet `systemd --user` on RHEL 9) into an automated, security-gated **CI/CD and OpenShift deployment** targeting **Red Hat OpenShift Developer Sandbox**.

It preserves the multi-tier FastAPI + Nginx + PostgreSQL + Redis application while hardening container images and Kubernetes/OpenShift manifests for OpenShift's **`restricted-v2` Security Context Constraint (SCC)**, automating container builds with **Buildah**, enforcing **Trivy** `HIGH`/`CRITICAL` CVE gates in **GitHub Actions**, publishing images to **Quay.io**, and deploying via **`oc`**.

---

## Architecture & Documentation

- **[docs/architecture.md](docs/architecture.md)** — CI/CD & runtime Mermaid diagrams, Pod vs. Container, `Deployment` vs. legacy `DeploymentConfig`, OpenShift `restricted-v2` SCC mechanics (arbitrary UID, GID `0`, ports `> 1024`, `emptyDir`), OpenShift `Route` vs. Kubernetes `Ingress`, and the `podman kube generate` evolution.
- **[docs/rollback.md](docs/rollback.md)** — `oc rollout history` / `oc rollout undo`, `oc logs`, `oc describe`, `oc get events --sort-by=.lastTimestamp`, and troubleshooting playbooks (Trivy gate failure, `restricted-v2` SCC errors, `CrashLoopBackOff` / missing `shiftbridge-secrets`, Sandbox PVC `Pending` / quota limits, and Route `502`/`503`).

### Key Contract Summary

| Component | Name / Resource | Port / Route | Image / Backing |
|---|---|---|---|
| **OpenShift Route** | `shiftbridge` | Edge TLS + HTTP Redirect -> `shiftbridge-nginx:8080` | Cluster HAProxy Router (`manifests/route.yaml`) |
| **Nginx Reverse Proxy** | `shiftbridge-nginx` | `8080` | `quay.io/dharany7/shiftbridge-nginx` (UBI 9 multi-stage) |
| **FastAPI API** | `shiftbridge-api` | `8000` (HPA 1–5 replicas @ 70% CPU) | `quay.io/dharany7/shiftbridge-api` (UBI 9 multi-stage) |
| **PostgreSQL** | `shiftbridge-postgres` | `5432` | `quay.io/sclorg/postgresql-16-c9s` + PVC `shiftbridge-postgres-data` (`1Gi`) |
| **Redis** | `shiftbridge-redis` | `6379` | `quay.io/sclorg/redis-7-c9s` + `emptyDir` (`/data`, `/tmp`) |
| **Config & Secrets** | `shiftbridge-config`, `shiftbridge-secrets` | Env + `/run/secrets/*` | ConfigMap committed; Secret created via `oc create secret` |

---

## Repository Layout

| Path | Purpose |
|---|---|
| `api/Containerfile` | Multi-stage UBI 9 (`ubi9/python-312:9.9` -> `ubi9/ubi-minimal:9.9`) FastAPI build (GID `0`, port `8000`) |
| `api/app/` | FastAPI application (`/`, `/health`, `/items`, `/counter`, `/counter/hit`, `/metrics`) reading `/run/secrets/*` |
| `api/tests/` | Unit tests for configuration, secret loading, and API endpoints (`api/tests/test_api.py`) |
| `api/requirements.txt` | Pinned Python dependencies |
| `api/.containerignore` | Excludes tests, caches, and local artifacts from API build context |
| `nginx/Containerfile` | Multi-stage UBI 9 (`ubi9/ubi:9.9` -> `ubi9/ubi-minimal:9.9`) Nginx build (GID `0`, port `8080`) |
| `nginx/nginx.conf` | Unprivileged Nginx config (`/nginx-health`, `/tmp` PID/temp paths, upstream `shiftbridge-api:8000`) |
| `nginx/.containerignore` | Excludes extraneous local files from Nginx build context |
| `scripts/podman-kube-generate-draft.yaml` | Raw PodForge-derived `podman kube generate` starting draft before OpenShift decomposition |
| `manifests/configmap.yaml` | `shiftbridge-config` non-sensitive DB/Redis host, port, and secret path settings |
| `manifests/secret.example.yaml` | Placeholder template ONLY (`CHANGE_ME`); never commit real credentials or apply directly in CI |
| `manifests/pvc.yaml` | `shiftbridge-postgres-data` (`ReadWriteOnce`, `1Gi`) PersistentVolumeClaim |
| `manifests/deployment-postgres.yaml` | Arbitrary-UID PostgreSQL Deployment (`quay.io/sclorg/postgresql-16-c9s`) |
| `manifests/deployment-redis.yaml` | `restricted-v2` compliant Redis Deployment with `emptyDir` |
| `manifests/deployment-api.yaml` | FastAPI API Deployment mounting `shiftbridge-secrets` at `/run/secrets` |
| `manifests/deployment-nginx.yaml` | Nginx reverse-proxy Deployment with `emptyDir` writable paths |
| `manifests/service-postgres.yaml` | ClusterIP Service `shiftbridge-postgres` (`5432`) |
| `manifests/service-redis.yaml` | ClusterIP Service `shiftbridge-redis` (`6379`) |
| `manifests/service-api.yaml` | ClusterIP Service `shiftbridge-api` (`8000`) |
| `manifests/service-nginx.yaml` | ClusterIP Service `shiftbridge-nginx` (`8080`) |
| `manifests/route.yaml` | OpenShift `Route` `shiftbridge` (`edge` TLS + `Redirect` -> `shiftbridge-nginx:8080`) |
| `manifests/hpa.yaml` | `HorizontalPodAutoscaler` `shiftbridge-api` (`1`–`5` replicas, `70%` CPU target) |
| `.github/workflows/pipeline.yml` | GitHub Actions CI/CD: `lint` -> `build-and-scan` (Buildah + Trivy + Quay) -> `deploy` (`oc`) |
| `.hadolint.yaml` | Hadolint Containerfile lint configuration |
| `.yamllint.yml` | Yamllint YAML lint configuration for manifests and workflow files |
| `.gitignore` | Ignores local `.secrets/`, Python caches, virtualenvs, and temporary OCI archives |
| `Makefile` | Local lint, test, manifest validation, build, Trivy scan, Quay push, and OpenShift deploy targets |
| `docs/architecture.md` | Architecture diagrams, SCC deep dive, and `podman kube generate` migration guide |
| `docs/rollback.md` | Rollback runbook (`oc rollout`) and troubleshooting playbooks |
| `README.md` | Project overview, Sandbox setup, and stage-by-stage verification guide |

---

## Step-by-Step Setup: Red Hat Developer Sandbox, Quay.io & GitHub Actions

### 1. Create a Red Hat Developer Sandbox & Get `oc login`
1. Sign up or log in at **Red Hat Developer Sandbox** (<https://developers.redhat.com/developer-sandbox>) and click **Launch** / **Start using your Sandbox**.
2. Open the **OpenShift Web Console**.
3. Click your username in the top-right corner and select **Copy login command** -> **Display Token**.
4. Copy the displayed `oc login` command and save the token, server URL, and namespace:
   ```bash
   oc login --token=sha256~<YOUR_TOKEN> --server=https://api.<sandbox-cluster>.openshiftapps.com:6443
   oc project -q   # Typically <your-username>-dev
   ```
   Keep the exact values of:
   - `OPENSHIFT_TOKEN`: the `sha256~...` token
   - `OPENSHIFT_SERVER`: `https://api.<sandbox-cluster>.openshiftapps.com:6443`
   - `OPENSHIFT_NAMESPACE`: output of `oc project -q`

> **Note:** Developer Sandbox tokens expire periodically (and sandboxes recycle after 30 days of inactivity). Refresh `OPENSHIFT_TOKEN` in GitHub Secrets before re-running CI deploys after expiry.

### 2. Configure Quay.io Repositories & Robot Account
1. Sign in to **Quay.io** (<https://quay.io>) under your account (default namespace `dharany7`; if using a different Quay username, set the GitHub repository variable `QUAY_USER` under **Settings -> Secrets and variables -> Actions -> Variables** and update image references in `manifests/deployment-api.yaml` and `manifests/deployment-nginx.yaml`).
2. Create two repositories:
   - `shiftbridge-api`
   - `shiftbridge-nginx`
   *(Public repositories avoid needing cluster image-pull secrets on OpenShift; if you set them to Private, create an OpenShift `docker-registry` pull secret and link it to the `default` ServiceAccount.)*
3. Create a **Robot Account** (e.g., `dharany7+shiftbridge_ci`) under **Account Settings -> Robot Accounts** and grant it **Write** permission on both `shiftbridge-api` and `shiftbridge-nginx`.

### 3. Configure GitHub Actions Repository Secrets
In your GitHub repository, navigate to **Settings -> Secrets and variables -> Actions -> New repository secret** and add:

| Secret Name | Value |
|---|---|
| `QUAY_USERNAME` | Quay robot username (e.g., `dharany7+shiftbridge_ci`) |
| `QUAY_PASSWORD` | Quay robot token |
| `OPENSHIFT_TOKEN` | Token from OpenShift Web Console `Copy login command` |
| `OPENSHIFT_SERVER` | Cluster API URL (e.g., `https://api.sandbox-....openshiftapps.com:6443`) |
| `OPENSHIFT_NAMESPACE` | Your Sandbox project name (e.g., `<username>-dev`) |

### 4. Create `shiftbridge-secrets` in OpenShift (Imperatively)
Never commit real credentials to Git or apply `manifests/secret.example.yaml` directly. Create `shiftbridge-secrets` directly in your Developer Sandbox namespace before deploying:
```bash
oc create secret generic shiftbridge-secrets \
  --from-literal=postgres_password="$(openssl rand -base64 24)" \
  --from-literal=redis_password="$(openssl rand -base64 24)"
```
Verify creation (without exposing values):
```bash
oc describe secret shiftbridge-secrets
```

---

## Stage-by-Stage Verification Instructions

### Stage 1: Local Lint & Unit Tests
Validate Containerfiles, Kubernetes/OpenShift manifests, workflow YAML, Python syntax, and unit tests locally:
```bash
make lint
make test
make verify-manifests
```
*(Or run tools individually matching CI and `Makefile`: `hadolint --config .hadolint.yaml api/Containerfile nginx/Containerfile`, `yamllint -c .yamllint.yml manifests/ .github/workflows/pipeline.yml .hadolint.yaml .yamllint.yml`, `python3 -m py_compile api/app/*.py api/tests/*.py`, and `PYTHONPATH=api python3 -m unittest discover -s api/tests -v`.)*

### Stage 2: Verify `podman kube generate` Origin
Inspect `scripts/podman-kube-generate-draft.yaml` alongside `manifests/` to verify how the raw single-Pod PodForge export was decomposed into independent Deployments, Services, `pvc.yaml`, `configmap.yaml`, `route.yaml`, and `hpa.yaml` for `restricted-v2` SCC compliance.

### Stage 3: Trivy Security Gate Verification (Intentional Failure Test)
To prove the CI security gate actually blocks vulnerable images (`HIGH`/`CRITICAL` CVEs):
1. Create a temporary test branch or PR and temporarily change the runtime `FROM` line in `api/Containerfile` (or `nginx/Containerfile`) to an older unpatched base image known to carry `HIGH`/`CRITICAL` CVEs (for example, `docker.io/library/python:3.9.0-slim-buster` or an older unpatched Debian/Alpine base).
2. Run locally with Buildah + Trivy (or `make build && make scan`) or push a PR to trigger `.github/workflows/pipeline.yml`:
   ```bash
   buildah bud --format oci -t shiftbridge-api:vuln-test -f api/Containerfile api
   buildah push shiftbridge-api:vuln-test "oci-archive:/tmp/shiftbridge-api-vuln.tar"
   trivy image --input /tmp/shiftbridge-api-vuln.tar --severity HIGH,CRITICAL --ignore-unfixed=false --exit-code 1
   rm -f /tmp/shiftbridge-api-vuln.tar
   ```
3. Confirm Trivy exits with code `1` and fails the `build-and-scan` job before pushing to Quay.io or deploying.
4. Revert the temporary base image change back to `registry.access.redhat.com/ubi9/ubi-minimal:9.9` and confirm `build-and-scan` passes cleanly.

### Stage 4: Quay.io Push Verification
On a push to `main` (after `lint` and Trivy pass), confirm both images are pushed to Quay.io with both the commit SHA tag and `latest`:
```bash
skopeo inspect docker://quay.io/dharany7/shiftbridge-api:latest
skopeo inspect docker://quay.io/dharany7/shiftbridge-nginx:latest
```

### Stage 5: Live OpenShift Sandbox Deployment & Smoke Tests
Once deployed to your OpenShift Developer Sandbox (via GitHub Actions `deploy` job or `make deploy`), verify Pods, Rollouts, Route, and all API/Nginx endpoints:
```bash
oc get pods,svc,route,pvc,hpa
oc rollout status deployment/shiftbridge-postgres --timeout=180s
oc rollout status deployment/shiftbridge-redis --timeout=180s
oc rollout status deployment/shiftbridge-api --timeout=180s
oc rollout status deployment/shiftbridge-nginx --timeout=180s

ROUTE_URL="https://$(oc get route shiftbridge -o jsonpath='{.spec.host}')"
echo "Route URL: ${ROUTE_URL}"

# 1. Nginx local health check
curl -fsS "${ROUTE_URL}/nginx-health"

# 2. FastAPI + PostgreSQL + Redis health check
curl -fsS "${ROUTE_URL}/health"

# 3. PostgreSQL CRUD check (/items)
curl -fsS -X POST "${ROUTE_URL}/items" \
  -H 'Content-Type: application/json' \
  -d '{"name":"sandbox-check","description":"persisted on pvc"}'
curl -fsS "${ROUTE_URL}/items"

# 4. Redis counter check (/counter)
curl -fsS -X POST "${ROUTE_URL}/counter/hit"
curl -fsS "${ROUTE_URL}/counter"

# 5. Prometheus exposition metrics check (/metrics)
curl -fsS "${ROUTE_URL}/metrics" | head -n 30
```

### Phase 5 Screenshot Capture Notes (User Action Required)
> **Honesty & Execution Note:** This repository contains the source code, Containerfiles, OpenShift manifests, CI/CD workflow, and documentation only. Live deployment to **Red Hat OpenShift Developer Sandbox**, live **Quay.io** pushes, live **GitHub Actions** workflow runs, and **Phase 5 screenshots** cannot be executed or captured offline from this workspace—you must run the pipeline against your own GitHub/Quay/Sandbox accounts and capture screenshots directly.

Recommended Phase 5 screenshots to capture once you run the live deployment:
1. **GitHub Actions:** Passing `lint` -> `build-and-scan` -> `deploy` run (plus an optional screenshot of the intentional Trivy failure test failing the gate).
2. **Quay.io:** `shiftbridge-api` and `shiftbridge-nginx` repository tag views showing commit SHA and `latest` tags and Quay security scan summary.
3. **OpenShift Developer Console:** **Topology** view showing `shiftbridge-nginx`, `shiftbridge-api` (with HPA), `shiftbridge-postgres` (with `shiftbridge-postgres-data` PVC), `shiftbridge-redis`, and the active `shiftbridge` Route URL.
4. **Terminal Smoke Test:** `oc get pods,route,pvc,hpa` alongside `curl` verification of `/nginx-health`, `/health`, `/items`, `/counter`, and `/metrics`.
