# Job Radar API on Kubernetes (local, kind)

Production runs this API as a container on AWS Lambda: one small service, scale to zero,
about $0. This folder runs **the same container image** on Kubernetes, to show what changes
when a team has many long-running services: a Deployment with 2 replicas, a Service in front,
health probes, resource limits, a non-root security context, config in a ConfigMap, the API
key in a Secret, rolling updates and rollback. It runs on a local cluster (kind, Kubernetes in
Docker) for $0; a managed cluster (EKS) would cost about $73 a month for its control plane
alone, which this project doesn't need. CI deploys these same manifests on every change
(`.github/workflows/k8s.yml`).

```
Mac (localhost:8080) -> kind node port 30080 -> Service job-radar-api -> 2 pods (the API image)
                                                                        reading the daily snapshot
                                                                        from /tmp/job-radar-k8s
```

## Run it

Needs Docker Desktop running, plus `brew install kind kubectl`. If port 8080 is busy on your
Mac (`ports are not available ... 8080`), change `hostPort` in `kind-config.yaml` to 8090 and
use that port below.

```bash
cd ~/Projects/job-radar
mkdir -p /tmp/job-radar-k8s
aws s3 cp "s3://$(grep '^JOBRADAR_S3_BUCKET=' .env | cut -d= -f2)/prod/ops/serving/snapshot.json.gz" \
  /tmp/job-radar-k8s/snapshot.json.gz --profile jobradar-admin --region us-west-2
kind create cluster --config deploy/k8s/kind-config.yaml
docker build -t job-radar-api:local .
kind load docker-image job-radar-api:local --name job-radar
kubectl apply -f deploy/k8s/namespace.yaml
kubectl -n job-radar create secret generic job-radar-api --from-literal=JOBRADAR_API_KEY="$(openssl rand -hex 16)"
kubectl apply -k deploy/k8s
kubectl -n job-radar rollout status deployment/job-radar-api
kubectl -n job-radar get pods,svc
```

Try it:

```bash
curl http://localhost:8080/health
KEY=$(kubectl -n job-radar get secret job-radar-api -o jsonpath='{.data.JOBRADAR_API_KEY}' | base64 -d)
curl -s -H "X-API-Key: $KEY" http://localhost:8080/employers | head -c 300
```

The snapshot endpoints (Employers, Insights, resume match) answer from the file; Ask and the
owner's list need the warehouse and its secrets, which this local cluster doesn't have.

What a good run looks like (Dec 9, on the Mac): the rollout waits for each pod's readiness
probe (0 of 2, then 1 of 2), both pods run with 0 restarts, and `/health` answers through the
Service.

![Deploy, rollout and /health through the Service](../../docs/images/k8s-pods.png)

To watch it live, `brew install k9s` then `k9s -n job-radar` (`:q` to quit). After deleting the
pods, both came back with new names (self-healing), and the container view shows the probes
(liveness and readiness on) and the requests and limits from `deployment.yaml`.

![k9s: two replacement pods running](../../docs/images/k8s-k9s-pods.png)

![k9s: probes on, CPU 100m of 500m, memory 256 of 512 MiB](../../docs/images/k8s-k9s-container.png)

## Things worth showing

| Try | What it shows |
|---|---|
| `kubectl -n job-radar delete pod -l app=job-radar-api --wait=false` then `get pods -w` | The Deployment replaces deleted pods (self-healing) |
| `kubectl -n job-radar rollout restart deployment/job-radar-api` | Rolling update: a new pod must pass its readiness probe before an old one stops (maxUnavailable 0) |
| `kubectl -n job-radar rollout undo deployment/job-radar-api` | Rollback to the previous ReplicaSet |
| `kubectl -n job-radar scale deployment/job-radar-api --replicas=3` | Scale out; the Service spreads requests |
| `kubectl -n job-radar describe pod -l app=job-radar-api` | Probes, limits and the non-root security context |

New snapshot: copy the new file over `/tmp/job-radar-k8s/snapshot.json.gz`; the API re-reads it
when the file changes. Clean up with `kind delete cluster --name job-radar`.

## Lambda vs Kubernetes, the same API

| | AWS Lambda (production) | Kubernetes (this folder) |
|---|---|---|
| Image | the same Dockerfile | the same Dockerfile |
| Scaling | per request, to zero | replicas (or an HPA) |
| Health | Lambda Web Adapter readiness on /health; deploy checks /health and rolls back | readiness and liveness probes on /health; `rollout undo` |
| Config and secrets | env vars and SSM SecureString | ConfigMap and Secret |
| Cost here | about $0 (free tier) | $0 locally; EKS control plane about $73 a month |
| Fits | one small, spiky service | many long-running services, a platform team |
