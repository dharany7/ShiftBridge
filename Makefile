SHELL := /usr/bin/env bash
.DEFAULT_GOAL := help

QUAY_USER ?= dharany7
IMAGE_TAG ?= latest
NAMESPACE ?=
BUILDER ?= $(shell command -v buildah >/dev/null 2>&1 && echo buildah || echo podman)
PYTHON ?= $(shell command -v python3 >/dev/null 2>&1 && echo python3 || echo python)

ifeq ($(notdir $(BUILDER)),buildah)
BUILD_CMD := $(BUILDER) bud --format oci
else ifeq ($(findstring bud,$(BUILDER)),bud)
BUILD_CMD := $(BUILDER)
else
BUILD_CMD := $(BUILDER) build
endif

API_IMAGE := quay.io/$(QUAY_USER)/shiftbridge-api:$(IMAGE_TAG)
NGINX_IMAGE := quay.io/$(QUAY_USER)/shiftbridge-nginx:$(IMAGE_TAG)

PROD_MANIFESTS := \
	manifests/configmap.yaml \
	manifests/pvc.yaml \
	manifests/service-postgres.yaml \
	manifests/service-redis.yaml \
	manifests/service-api.yaml \
	manifests/service-nginx.yaml \
	manifests/deployment-postgres.yaml \
	manifests/deployment-redis.yaml \
	manifests/deployment-api.yaml \
	manifests/deployment-nginx.yaml \
	manifests/route.yaml \
	manifests/hpa.yaml

define VERIFY_MANIFESTS_SCRIPT
import pathlib
import re
import sys

expected = [
    "configmap.yaml",
    "pvc.yaml",
    "deployment-postgres.yaml",
    "deployment-redis.yaml",
    "deployment-api.yaml",
    "deployment-nginx.yaml",
    "service-postgres.yaml",
    "service-redis.yaml",
    "service-api.yaml",
    "service-nginx.yaml",
    "route.yaml",
    "hpa.yaml",
    "secret.example.yaml",
]
manifests_dir = pathlib.Path("manifests")
missing = [name for name in expected if not (manifests_dir / name).is_file()]
if missing:
    print(f"ERROR: Missing expected manifests: {missing}", file=sys.stderr)
    sys.exit(1)

yaml_files = sorted(manifests_dir.glob("*.yaml")) + [
    pathlib.Path(".github/workflows/pipeline.yml"),
    pathlib.Path(".hadolint.yaml"),
    pathlib.Path(".yamllint.yml"),
]

try:
    import yaml
except ImportError:
    yaml = None
    print("WARN: PyYAML not installed; running structural YAML checks without full YAML parser.")

errors = []
for path in yaml_files:
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---\n"):
        errors.append(f"{path}: missing '---' document start")
    if "\r\n" in text:
        errors.append(f"{path}: contains CRLF line endings")
    if yaml is not None:
        try:
            docs = list(yaml.safe_load_all(text))
            if not docs or docs[0] is None:
                errors.append(f"{path}: empty YAML document")
        except Exception as exc:
            errors.append(f"{path}: YAML parse error: {exc}")

    if path.name.startswith("deployment-") and yaml is not None:
        doc = yaml.safe_load(text) or {}
        pod_spec = doc.get("spec", {}).get("template", {}).get("spec", {})
        pod_sc = pod_spec.get("securityContext", {}) or {}
        containers = pod_spec.get("containers", []) or []
        if not containers:
            errors.append(f"{path}: no containers defined")
        for c in containers:
            cname = c.get("name", "<unnamed>")
            c_sc = c.get("securityContext", {}) or {}
            run_non_root = c_sc.get("runAsNonRoot", pod_sc.get("runAsNonRoot"))
            if run_non_root is not True:
                errors.append(f"{path} ({cname}): runAsNonRoot must be true")
            if "runAsUser" in c_sc or "runAsUser" in pod_sc:
                errors.append(f"{path} ({cname}): must NOT hardcode runAsUser for restricted-v2")
            if c_sc.get("allowPrivilegeEscalation") is not False:
                errors.append(f"{path} ({cname}): allowPrivilegeEscalation must be false")
            drops = (c_sc.get("capabilities") or {}).get("drop") or []
            if "ALL" not in drops:
                errors.append(f"{path} ({cname}): capabilities.drop must include ALL")
            seccomp = c_sc.get("seccompProfile") or pod_sc.get("seccompProfile") or {}
            if seccomp.get("type") != "RuntimeDefault":
                errors.append(f"{path} ({cname}): seccompProfile.type must be RuntimeDefault")
            for p in c.get("ports") or []:
                cport = p.get("containerPort", 0)
                if cport <= 1024:
                    errors.append(f"{path} ({cname}): containerPort {cport} must be > 1024")
    elif path.name.startswith("deployment-"):
        if "runAsNonRoot: true" not in text:
            errors.append(f"{path}: missing 'runAsNonRoot: true'")
        if re.search(r"^\s*runAsUser\s*:", text, re.MULTILINE):
            errors.append(f"{path}: must NOT hardcode runAsUser")
        if "allowPrivilegeEscalation: false" not in text:
            errors.append(f"{path}: missing 'allowPrivilegeEscalation: false'")
        if "RuntimeDefault" not in text:
            errors.append(f"{path}: missing RuntimeDefault seccompProfile")
        for m in re.finditer(r"containerPort:\s*(\d+)", text):
            cport = int(m.group(1))
            if cport <= 1024:
                errors.append(f"{path}: containerPort {cport} must be > 1024")

secret_example = (manifests_dir / "secret.example.yaml").read_text(encoding="utf-8")
if "CHANGE_ME" not in secret_example:
    errors.append("manifests/secret.example.yaml: expected CHANGE_ME placeholder values")

pipeline_text = pathlib.Path(".github/workflows/pipeline.yml").read_text(encoding="utf-8")
if re.search(r"oc\s+apply[^\n]*secret\.example\.yaml", pipeline_text):
    errors.append(".github/workflows/pipeline.yml: must NEVER apply secret.example.yaml")

if errors:
    for err in errors:
        print(f"ERROR: {err}", file=sys.stderr)
    sys.exit(1)

print(f"Manifest & config verification passed ({len(yaml_files)} files checked).")
endef
export VERIFY_MANIFESTS_SCRIPT

.PHONY: help lint test build scan push deploy verify-manifests

help: ## Show available ShiftBridge targets
	@echo "ShiftBridge Makefile targets:"
	@grep -E '^[a-zA-Z0-9_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-18s %s\n", $$1, $$2}'

lint: ## Run Python syntax, CRLF, hadolint, and yamllint checks
	@echo "==> Checking Python syntax..."
	$(PYTHON) -m py_compile api/app/*.py api/tests/*.py
	@echo "==> Checking for CRLF line endings..."
	@$(PYTHON) -c 'import pathlib, sys; exts = {".py", ".yml", ".yaml", ".sh", ".md", ".conf"}; names = {"Containerfile", "Makefile", ".gitignore"}; bad = [str(p) for p in pathlib.Path(".").rglob("*") if p.is_file() and ".git" not in p.parts and ".venv" not in p.parts and (p.suffix in exts or p.name in names) and b"\r\n" in p.read_bytes()]; print("CRLF found:", bad) if bad else None; sys.exit(1 if bad else 0)'
	@echo "==> Running hadolint on Containerfiles..."
	@command -v hadolint >/dev/null 2>&1 || { echo "Error: hadolint not found in PATH. Install hadolint to lint Containerfiles." >&2; exit 1; }
	hadolint --config .hadolint.yaml api/Containerfile nginx/Containerfile
	@echo "==> Running yamllint on manifests and CI workflow..."
	@command -v yamllint >/dev/null 2>&1 || { echo "Error: yamllint not found in PATH. Install yamllint (pip install yamllint)." >&2; exit 1; }
	yamllint -c .yamllint.yml manifests/ .github/workflows/pipeline.yml .hadolint.yaml .yamllint.yml
	@echo "All lint checks passed."

test: ## Run Python syntax check and API unit tests
	$(PYTHON) -m py_compile api/app/*.py api/tests/*.py
	@if $(PYTHON) -m pytest --version >/dev/null 2>&1; then \
		PYTHONPATH=api $(PYTHON) -m pytest -v api/tests; \
	else \
		PYTHONPATH=api $(PYTHON) -m unittest discover -s api/tests -v; \
	fi

verify-manifests: ## Validate OpenShift manifests, restricted-v2 SCC rules, and secret hygiene
	@$(PYTHON) -c "$$VERIFY_MANIFESTS_SCRIPT"

build: ## Build shiftbridge-api and shiftbridge-nginx container images
	$(BUILD_CMD) -t $(API_IMAGE) -f api/Containerfile api
	$(BUILD_CMD) -t $(NGINX_IMAGE) -f nginx/Containerfile nginx

scan: ## Scan local API and Nginx images with Trivy (fails on HIGH/CRITICAL)
	@command -v trivy >/dev/null 2>&1 || { echo "Error: trivy CLI not found in PATH." >&2; exit 1; }
	@tmpdir="$$(mktemp -d)"; \
	trap 'rm -rf "$$tmpdir"' EXIT; \
	if [ "$(notdir $(BUILDER))" = "buildah" ]; then \
		$(BUILDER) push "$(API_IMAGE)" "oci-archive:$$tmpdir/api.tar"; \
		$(BUILDER) push "$(NGINX_IMAGE)" "oci-archive:$$tmpdir/nginx.tar"; \
	else \
		$(BUILDER) save --format oci-archive -o "$$tmpdir/api.tar" "$(API_IMAGE)"; \
		$(BUILDER) save --format oci-archive -o "$$tmpdir/nginx.tar" "$(NGINX_IMAGE)"; \
	fi; \
	trivy image --input "$$tmpdir/api.tar" --severity HIGH,CRITICAL --ignore-unfixed=false --exit-code 1; \
	trivy image --input "$$tmpdir/nginx.tar" --severity HIGH,CRITICAL --ignore-unfixed=false --exit-code 1

push: ## Push API and Nginx images to Quay.io
	@if [ "$(notdir $(BUILDER))" = "buildah" ]; then \
		$(BUILDER) push "$(API_IMAGE)" "docker://$(API_IMAGE)"; \
		$(BUILDER) push "$(NGINX_IMAGE)" "docker://$(NGINX_IMAGE)"; \
	else \
		$(BUILDER) push "$(API_IMAGE)"; \
		$(BUILDER) push "$(NGINX_IMAGE)"; \
	fi

deploy: ## Apply OpenShift manifests (excluding secret.example.yaml) and roll out images
	@command -v oc >/dev/null 2>&1 || { echo "Error: oc CLI not found in PATH." >&2; exit 1; }
	@oc whoami >/dev/null 2>&1 || { echo "Error: Not logged in to OpenShift. Run 'oc login' first." >&2; exit 1; }
	@if [ -n "$(NAMESPACE)" ]; then oc project "$(NAMESPACE)"; fi
	@oc get secret shiftbridge-secrets >/dev/null 2>&1 || { \
		echo "Error: Secret 'shiftbridge-secrets' missing in current project. Create it with 'oc create secret generic shiftbridge-secrets' first." >&2; \
		exit 1; \
	}
	@for f in $(PROD_MANIFESTS); do oc apply -f "$$f"; done
	oc set image deployment/shiftbridge-api "shiftbridge-api=$(API_IMAGE)"
	oc set image deployment/shiftbridge-nginx "shiftbridge-nginx=$(NGINX_IMAGE)"
	oc rollout status deployment/shiftbridge-postgres --timeout=180s
	oc rollout status deployment/shiftbridge-redis --timeout=180s
	oc rollout status deployment/shiftbridge-api --timeout=180s
	oc rollout status deployment/shiftbridge-nginx --timeout=180s
	oc get route shiftbridge
