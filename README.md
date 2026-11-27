# Relayna Deploy

Docker Compose, Helm, and deployment profiles for the Relayna ecosystem.
[`sources.json`](sources.json) pins the component commits used to build the
reference images. The builder labels each image with its source and revision.

## Run the reference stack

Install Git, Python 3.12 or later, Docker with Buildx, and Compose v2.

```sh
git clone https://github.com/Relayna/relayna-deploy.git
cd relayna-deploy
python3 build.py --init-env
python3 build.py
docker compose --profile gateway --profile studio up -d --wait --wait-timeout 180
python3 smoke.py
```

The smoke registers the SDK service, creates an authorized task key, submits
an echo task, and verifies status, event replay, and the result in Studio.
Open [Studio](http://127.0.0.1:18382/) with the
`RELAYNA_STUDIO_OPERATOR_TOKEN` from `.env` and look up the printed task ID in
the `reference` service. The Gateway proxy and control API use
`127.0.0.1:18380` and `127.0.0.1:18381`. The smoke stores its scoped client key
in `.local/reference.key`.

Use `RELAYNA_GATEWAY_PORT`, `RELAYNA_GATEWAY_CONTROL_PORT`, and
`RELAYNA_STUDIO_PORT` to select alternate ports. Pass the matching addresses
to `smoke.py --gateway … --control … --studio …`. To stop the reference stack
and retain its data volumes, run
`docker compose --profile gateway --profile studio down`.

## Deployment profiles

| Profile | Compose | Helm |
| --- | --- | --- |
| Developer | Base stack with the [loopback ports](profiles/developer.compose.yaml) override | [Developer values](profiles/developer.values.yaml) |
| Observable agents | Add `--profile studio` | [Observable values](profiles/observable.values.yaml) |
| Governed platform | Add `--profile gateway --profile studio` | [Default chart](helm/relayna) |
| Secure autonomous agents | Add the [Cell override](profiles/cell.compose.yaml) to a host running Cell | Connect a separately deployed Cell supervisor |

Start a developer stack with only the SDK and Spooltail images:

```sh
python3 build.py --init-env
python3 build.py --image sdk --image spooltail
docker compose -f compose.yaml -f profiles/developer.compose.yaml up -d --wait
```

This publishes the SDK on `127.0.0.1:18379` and Spooltail gRPC on
`127.0.0.1:17443` for the [Examples](https://github.com/Relayna/relayna-examples).
For the observable profile, build `studio` and `studio-backend`, start with
`--profile studio`, and register `http://sdk:8080` in Studio.

### Run the SDK supervisor with Cell

Install [Cell](https://github.com/Relayna/relayna-cell) on a compatible Linux
host with its supported runtime. Build the Linux `cell-task` launcher from
the Cell revision in `sources.json`, and load the workload image into the
engine used by Cell. Use the trusted operator socket directory on that host.

```sh
export RELAYNA_CELL_HOST_LAUNCHER=/absolute/path/to/cell-task
export RELAYNA_CELL_HOST_SOCKET_DIR=/run/relayna-cell
export RELAYNA_CELL_IMAGE=relayna-examples/text-agent:local
docker compose -f compose.yaml -f profiles/developer.compose.yaml -f profiles/cell.compose.yaml up -d --wait
```

`RELAYNA_CELL_HOST_SOCKET_DIR` must contain `api.sock`. The Compose override
mounts the launcher and socket directory read-only. The SDK process
supervises the task outside Cell. For a workload configured for scoped
inference, set `RELAYNA_CELL_INFERENCE=on` after configuring the policy on
the trusted Cell host. To submit to the workload through Gateway and view it
in Studio, add the `gateway` and `studio` profiles.

## Install the Helm chart locally

Use a local Kubernetes cluster with a default StorageClass. Make the built
images available to the cluster. For a kind cluster named `relayna-dev`:

```sh
kind load docker-image --name relayna-dev \
  relayna-local/gateway:reference relayna-local/sdk:reference relayna-local/spooltail:reference \
  relayna-local/studio-backend:reference relayna-local/studio:reference
kubectl --context kind-relayna-dev create namespace relayna
sed -n \
  -e 's/^RELAYNA_DB_PASSWORD=/db-password=/p' \
  -e 's/^RELAYNA_GATEWAY_ADMIN_TOKEN=/gateway-admin-token=/p' \
  -e 's/^RELAYNA_STUDIO_OPERATOR_TOKEN=/studio-operator-token=/p' \
  -e 's/^RELAYNA_STUDIO_GATEWAY_USAGE_TOKEN=/studio-gateway-usage-token=/p' .env |
  kubectl --context kind-relayna-dev -n relayna create secret generic relayna-local --from-env-file=/dev/stdin
helm upgrade --install relayna helm/relayna --kube-context kind-relayna-dev -n relayna --wait --timeout 5m
```

Forward Gateway and Studio from separate terminals. Pick free local ports
if Compose is running.

```sh
kubectl --context kind-relayna-dev -n relayna port-forward svc/relayna-gateway 18380:8080 18381:8081
kubectl --context kind-relayna-dev -n relayna port-forward svc/relayna-studio 18382:80
```

Run the smoke from a third terminal.

```sh
python3 smoke.py --sdk-upstream http://relayna-sdk:8080 --key-file .local/helm-reference.key
```

Override the chart's `images` values and `imagePullSecrets` for registry
images. To show correlated Gateway usage in Studio, supply a scoped usage
token with `RELAYNA_STUDIO_GATEWAY_USAGE_TOKEN`.

The chart and Compose files are single-node development references. See the
[ecosystem roadmap](https://github.com/Relayna/relayna/blob/main/docs/roadmap.md)
for production hardening and the
[Protocol contracts](https://github.com/Relayna/relayna-protocol/tree/main/contracts/v1.0)
for the task API.

## Verify a configuration change

```sh
uv run --no-project --with-requirements tests/requirements.txt python -m unittest discover -s tests -v
helm lint helm/relayna
helm package helm/relayna
```
