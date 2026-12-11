# ShiftBridge Operations, Rollback & Troubleshooting Runbook

This runbook covers day-2 diagnostics, zero-panic rollbacks, and failure playbooks for **ShiftBridge** running on **OpenShift** (including **Red Hat OpenShift Developer Sandbox**) and its **GitHub Actions + Buildah + Trivy + Quay.io** CI/CD pipeline.

---

## 1. Quick Reference (`oc` & Service Inventory)

| Component | Deployment / Resource | Service & Port | Health Probe / Check |
|---|---|---|---|
| **Route** | `route/shiftbridge` | Edge TLS -> `shiftbridge-nginx:8080` | `curl -fsS "https://$(oc get route shiftbridge -o jsonpath='{.spec.host}')/nginx-health"` |
| **Nginx** | `deployment/shiftbridge-nginx` | `shiftbridge-nginx:8080` | `GET /nginx-health` (`200 ok`) |
| **FastAPI API** | `deployment/shiftbridge-api` | `shiftbridge-api:8000` | `GET /health` (`200` when Postgres + Redis up, else `503`) |
| **PostgreSQL** | `deployment/shiftbridge-postgres` | `shiftbridge-postgres:5432` | `pg_isready -U shiftbridge -d shiftbridge` |
| **Redis** | `deployment/shiftbridge-redis` | `shiftbridge-redis:6379` | `redis-cli` authenticated `PING` |

Ensure your active `oc` context points to your Sandbox namespace before running commands:
```bash
oc project
oc get all,pvc,configmap,secret,hpa
```

---

## 2. Rollout History & Rollback Procedures

### Inspect Deployment Revision History
Check rollout revisions for any ShiftBridge Deployment (`shiftbridge-api`, `shiftbridge-nginx`, `shiftbridge-postgres`, `shiftbridge-redis`):
```bash
oc rollout history deployment/shiftbridge-api
oc rollout history deployment/shiftbridge-nginx
```

Inspect the exact image tag, environment, and Pod template of a specific revision:
```bash
oc rollout history deployment/shiftbridge-api --revision=2
```

### Roll Back to the Previous Revision
Immediately revert the most recent Deployment update:
```bash
oc rollout undo deployment/shiftbridge-api
oc rollout status deployment/shiftbridge-api --timeout=180s
```

### Roll Back to a Specific Known-Good Revision
If multiple broken revisions were pushed, jump directly to a verified revision number:
```bash
oc rollout undo deployment/shiftbridge-api --to-revision=1
oc rollout status deployment/shiftbridge-api --timeout=180s
```

### Roll Back Both Application Tiers Together
If an API schema or reverse-proxy path change requires reverting both `shiftbridge-api` and `shiftbridge-nginx`:
```bash
oc rollout undo deployment/shiftbridge-api
oc rollout undo deployment/shiftbridge-nginx
oc rollout status deployment/shiftbridge-api --timeout=180s
oc rollout status deployment/shiftbridge-nginx --timeout=180s
```

### Pause / Resume Rollouts During Live Triage
```bash
oc rollout pause deployment/shiftbridge-api
# ... inspect events, fix ConfigMap/Secret, or verify image tag ...
oc rollout resume deployment/shiftbridge-api
```

---

## 3. Core Diagnostic Commands (`oc logs`, `oc describe`, `oc get events`)

### Pod & Container Logs (`oc logs`)
```bash
# Stream current logs for a deployment or pod
oc logs -f deployment/shiftbridge-api
oc logs --tail=100 deployment/shiftbridge-nginx

# Inspect logs from the CRASHED previous container instance (critical for CrashLoopBackOff)
oc logs --previous pod/<pod-name>

# Target a specific container inside a pod (useful if init/sidecar containers are added)
oc logs pod/<pod-name> -c shiftbridge-api --previous
```

### Resource Descriptions (`oc describe`)
```bash
# Inspect Pod scheduling, volume mounts, SCC annotations, probe failures, and container exit codes
oc describe pod <pod-name>

# Inspect Route TLS configuration, admitted router status, and backend service endpoints
oc describe route shiftbridge

# Inspect PVC binding status, StorageClass, capacity, and provisioning events
oc describe pvc shiftbridge-postgres-data
```

### Chronological Cluster Events (`oc get events`)
Always sort events by `.lastTimestamp` so the newest failure sits at the bottom:
```bash
oc get events --sort-by=.lastTimestamp
```
Filter for warning events only:
```bash
oc get events --field-selector type=Warning --sort-by=.lastTimestamp
```

---

## 4. Troubleshooting Playbooks

### Playbook A: Trivy Security Gate Failure (`build-and-scan` Job)

**Symptom:**
GitHub Actions fails in Job 2 (`build-and-scan`) during the Trivy scan step with exit code `1`, preventing images from being pushed to Quay.io or deployed to OpenShift.

**Root Cause:**
Trivy found one or more `HIGH` or `CRITICAL` vulnerabilities in the UBI 9 base packages or Python dependencies of `shiftbridge-api` or `shiftbridge-nginx`.

**Diagnosis & Remediation:**
1. Open the failed GitHub Actions run and inspect the Trivy output table to see the CVE ID, affected package (`rpm` or `python-pkg`), installed version, and fixed version.
2. Reproduce locally before pushing:
   ```bash
   make build
   make scan
   # Or run Trivy directly against the built image:
   trivy image --severity HIGH,CRITICAL --ignore-unfixed=false --exit-code 1 localhost/shiftbridge-api:latest
   ```
3. Fix the vulnerability at its source:
   - **OS packages:** Rebuild against the latest `registry.access.redhat.com/ubi9/ubi-minimal:9.9` / `ubi9/python-312:9.9` digest and run `microdnf upgrade -y` (if unpatched packages exist).
   - **Python packages:** Bump affected packages in `api/requirements.txt` and re-run unit tests (`make test`).
4. Commit and push to re-trigger `.github/workflows/pipeline.yml`. Only after Trivy exits `0` will CI push to `quay.io/dharany7/*` and deploy.

---

### Playbook B: OpenShift `restricted-v2` SCC UID / Permission Errors

**Symptom:**
- Pod fails ReplicaSet creation (`oc describe rs <rs-name>` shows `unable to validate against any security context constraint: ... runAsUser: Invalid value`), **or**
- Container crashes immediately with `Permission denied` on `/tmp`, `/var/cache/nginx`, `/var/log/nginx`, `/var/run`, or `/var/lib/pgsql/data`.

**Root Cause:**
OpenShift enforces `restricted-v2`, injecting an arbitrary namespace UID (e.g., `1000680000`) with GID `0`. Either a manifest hardcoded `runAsUser`, a privileged port (`< 1024`) was used, or the image/volume lacks group `0` write permissions.

**Diagnosis:**
```bash
oc get events --sort-by=.lastTimestamp
oc describe rs -l app=shiftbridge-nginx
oc get pod <pod-name> -o jsonpath='{.metadata.annotations.openshift\.io/scc}{"\n"}'
oc exec <pod-name> -- id
```

**Remediation:**
1. **Never set a fixed `runAsUser`** in `manifests/deployment-*.yaml`. Keep `runAsNonRoot: true`, `allowPrivilegeEscalation: false`, `capabilities: { drop: ["ALL"] }`, `seccompProfile: { type: RuntimeDefault }`.
2. **Verify group `0` permissions in `Containerfile`:** Ensure writable runtime directories were chowned/chgrped with `chgrp -R 0` and `chmod -R g=u`.
3. **Verify `emptyDir` mounts in `manifests/deployment-*.yaml`:** Ensure runtime temp/PID/cache directories (`/tmp`, `/var/cache/nginx`, `/var/log/nginx`, `/var/run/postgresql`, `/data`) are backed by `emptyDir` volumes.
4. **Verify ports > 1024:** Ensure Nginx listens on `8080`, API on `8000`, Postgres on `5432`, Redis on `6379`.
5. **PostgreSQL arbitrary UID:** Ensure `manifests/deployment-postgres.yaml` uses `quay.io/sclorg/postgresql-16-c9s` rather than upstream `postgres:16-alpine` (which requires `UID 0` / `postgres` UID chown at init).

---

### Playbook C: `CrashLoopBackOff` or `CreateContainerConfigError` (Missing `shiftbridge-secrets`)

**Symptom:**
`oc get pods` shows `shiftbridge-api-*`, `shiftbridge-postgres-*`, or `shiftbridge-redis-*` in `CreateContainerConfigError`, `Init:CrashLoopBackOff`, or `CrashLoopBackOff`.

**Diagnosis:**
```bash
oc describe pod -l app=shiftbridge-api
oc logs --previous -l app=shiftbridge-api
oc get secret shiftbridge-secrets
```
Look for messages such as:
- `Error: secret "shiftbridge-secrets" not found`
- `RuntimeError: Missing required secret file /run/secrets/postgres_password`
- `password authentication failed for user "shiftbridge"`

**Remediation:**
1. Create `shiftbridge-secrets` imperatively (never commit real secrets or apply `manifests/secret.example.yaml`):
   ```bash
   oc create secret generic shiftbridge-secrets \
     --from-literal=postgres_password="$(openssl rand -base64 24)" \
     --from-literal=redis_password="$(openssl rand -base64 24)"
   ```
2. Verify both keys exist (without printing values):
   ```bash
   oc describe secret shiftbridge-secrets
   ```
   Expected keys: `postgres_password`, `redis_password`.
3. If PostgreSQL was previously initialized with a different password on `shiftbridge-postgres-data`, updating the Secret alone will not change the existing Postgres role password inside the PVC. Either update the role password via `oc rsh` / `psql` or recreate the PVC in non-production environments:
   ```bash
   oc rollout restart deployment/shiftbridge-api deployment/shiftbridge-postgres deployment/shiftbridge-redis
   ```

---

### Playbook D: PVC `Pending` or Quota Issues on Red Hat Developer Sandbox

**Symptom:**
`shiftbridge-postgres` stays in `Pending` (`0/N nodes are available: pod has unbound immediate PersistentVolumeClaims`) or Deployments fail to schedule due to CPU/memory/storage limits.

**Diagnosis:**
```bash
oc get pvc shiftbridge-postgres-data
oc describe pvc shiftbridge-postgres-data
oc get resourcequota
oc describe resourcequota
oc get limitrange
oc get events --sort-by=.lastTimestamp
```

**Remediation:**
1. **Storage size / StorageClass:** Verify `manifests/pvc.yaml` requests `1Gi` with `accessModes: ["ReadWriteOnce"]` and does not hardcode an unavailable `storageClassName` (leaving it unset uses the Developer Sandbox default StorageClass).
2. **Exceeded Sandbox quota:** Red Hat Developer Sandbox enforces tight per-user quotas (CPU, memory, storage, PVC count, Pod count).
   - Remove leftover test Pods, completed Jobs, or unused PVCs in the namespace:
     ```bash
     oc get pvc
     oc delete pod --field-selector=status.phase==Succeeded
     ```
   - Ensure `shiftbridge-api` HPA `maxReplicas` or replica counts do not exceed available CPU/memory quota.
3. **Multi-attach deadlock on `ReadWriteOnce`:** If `deployment-postgres.yaml` uses `RollingUpdate` while a second Postgres Pod tries to mount the same `ReadWriteOnce` PVC on another node, the new Pod can stall in `ContainerCreating` (`Multi-Attach error`). Keep `strategy: { type: Recreate }` on `shiftbridge-postgres`, or scale down and back up:
   ```bash
   oc scale deployment/shiftbridge-postgres --replicas=0
   oc scale deployment/shiftbridge-postgres --replicas=1
   ```

---

### Playbook E: OpenShift Route `502` / `503` Errors

**Symptom:**
Visiting `https://<route-host>/...` returns `503 Service Unavailable` ("Application is not available") from the OpenShift HAProxy router, or `502 Bad Gateway` from Nginx.

**Diagnosis Workflow:**
1. **Check Route and Router admission:**
   ```bash
   oc get route shiftbridge
   oc describe route shiftbridge
   ```
   Confirm `Requested Host`, TLS `edge` + `Redirect`, and target Service `shiftbridge-nginx` port `http` (`8080`).
2. **Check Service Endpoints (most common cause of router `503`):**
   ```bash
   oc get endpoints shiftbridge-nginx shiftbridge-api shiftbridge-postgres shiftbridge-redis
   ```
   If `ENDPOINTS` shows `<none>`, the Service label selector does not match the Pod labels **or** the Pod is failing its `readinessProbe`.
3. **Isolate Nginx vs. API (`502` from Nginx vs. `503` from Router or API):**
   - Test `/nginx-health` (served directly by Nginx without calling API):
     ```bash
     ROUTE_HOST="$(oc get route shiftbridge -o jsonpath='{.spec.host}')"
     curl -i "https://${ROUTE_HOST}/nginx-health"
     ```
     - If `/nginx-health` returns **Router `503`**: `shiftbridge-nginx` Pods are not Ready or Service `shiftbridge-nginx` selector/port (`8080`) is mismatched. Inspect `oc describe pod -l app=shiftbridge-nginx` and `oc logs deployment/shiftbridge-nginx`.
     - If `/nginx-health` returns **`200 ok`** but `/` or `/items` returns **Nginx `502 Bad Gateway`**: Nginx is healthy, but `shiftbridge-api:8000` is unreachable or crashed. Check `oc get endpoints shiftbridge-api` and `oc logs deployment/shiftbridge-api`.
     - If `/health` returns **API JSON `503` (`degraded`)**: FastAPI is running, but PostgreSQL (`shiftbridge-postgres:5432`) or Redis (`shiftbridge-redis:6379`) is down or unreachable. Inspect `oc logs deployment/shiftbridge-postgres` and `oc logs deployment/shiftbridge-redis`.
4. **Verify end-to-end internal DNS & connectivity from inside the Nginx Pod:**
   ```bash
   oc exec deployment/shiftbridge-nginx -- curl -fsSv http://shiftbridge-api:8000/health
   ```
