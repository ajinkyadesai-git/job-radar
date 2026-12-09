"""The Kubernetes manifests: the same image, probes on /health, limits, non-root, no secrets in
the repo. CI also deploys them to a kind cluster (.github/workflows/k8s.yml)."""

import gzip
import json
import os
import time
from pathlib import Path

import yaml

from jobradar.serving import FileSnapshotStore, store_from_environment

K8S = Path(__file__).resolve().parents[1] / "deploy" / "k8s"


def docs():
    out = {}
    for f in K8S.glob("*.yaml"):
        for d in yaml.safe_load_all(f.read_text()):
            if d:
                out[(d.get("kind"), f.name)] = d
    return out


def deployment():
    return yaml.safe_load((K8S / "deployment.yaml").read_text())


def test_kustomization_lists_every_manifest_and_no_secret_file():
    listed = yaml.safe_load((K8S / "kustomization.yaml").read_text())["resources"]
    manifests = {f.name for f in K8S.glob("*.yaml")} - {"kustomization.yaml", "kind-config.yaml"}
    assert set(listed) == manifests
    assert not any(d.get("kind") == "Secret" for d in docs().values())  # created by command


def test_deployment_is_safe_to_update_and_to_run():
    d = deployment()
    spec, pod = d["spec"], d["spec"]["template"]["spec"]
    c = pod["containers"][0]
    assert spec["replicas"] >= 2
    assert spec["strategy"]["rollingUpdate"]["maxUnavailable"] == 0
    assert c["readinessProbe"]["httpGet"]["path"] == "/health"
    assert c["livenessProbe"]["httpGet"]["path"] == "/health"
    assert c["resources"]["limits"]["memory"] and c["resources"]["requests"]["cpu"]
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["securityContext"]["runAsUser"] == 1000  # numeric: kubelet can verify non-root
    assert "--uid 1000" in (K8S.parents[1] / "Dockerfile").read_text()
    assert c["securityContext"]["allowPrivilegeEscalation"] is False
    assert {r.get("secretRef", {}).get("name") for r in c["envFrom"]} >= {"job-radar-api"}


def test_service_selects_the_deployment_pods():
    svc = yaml.safe_load((K8S / "service.yaml").read_text())
    labels = deployment()["spec"]["template"]["metadata"]["labels"]
    assert all(labels.get(k) == v for k, v in svc["spec"]["selector"].items())
    port = svc["spec"]["ports"][0]["nodePort"]
    kind = yaml.safe_load((K8S / "kind-config.yaml").read_text())
    assert kind["nodes"][0]["extraPortMappings"][0]["containerPort"] == port


def test_the_api_serves_the_snapshot_from_a_mounted_file(tmp_path, monkeypatch):
    f = tmp_path / "snapshot.json.gz"
    f.write_bytes(gzip.compress(json.dumps({"employers": [{"company": "a"}]}).encode()))
    monkeypatch.setenv("JOBRADAR_SERVING_FILE", str(f))
    store = store_from_environment()
    assert isinstance(store, FileSnapshotStore)
    assert store.get()["employers"] == [{"company": "a"}]

    f.write_bytes(gzip.compress(json.dumps({"employers": []}).encode()))  # a new day's file
    later = time.time() + 5
    os.utime(f, (later, later))
    assert store.get()["employers"] == []

    f.write_bytes(b"not gzip")  # a half-copied file keeps the last good copy
    os.utime(f, (later + 5, later + 5))
    assert store.get()["employers"] == []
    assert FileSnapshotStore(str(tmp_path / "missing.gz")).get() is None
