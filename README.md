# Relayna Deploy

Run a Relayna task on a local machine with Docker Compose or a single-node Kubernetes cluster. Start with the SDK and Spooltail, add Studio to inspect task history, or put Gateway in front to test access with a scoped key.

[Choose a profile](docs/index.md) · [Documentation site](https://relayna.github.io/relayna-deploy/) · [Compose](docs/compose.md) · [Helm](docs/helm.md) · [Verify a task](docs/verify.md) · [Troubleshoot](docs/troubleshooting.md)

These are **development references**. Keep the listeners private. Spooltail gRPC runs without TLS, Studio uses a local operator token and Gateway has no live model provider configured.

## Deployment profiles

| Goal | Compose selection | Helm selection |
| --- | --- | --- |
| Run [Examples](https://github.com/Relayna/relayna-examples) against a worker | [Developer override](profiles/developer.compose.yaml) publishes SDK and Spooltail on loopback | [Developer values](profiles/developer.values.yaml) |
| Investigate tasks in Studio | `--profile studio` | [Observable values](profiles/observable.values.yaml) |
| Run the full echo smoke test | `--profile gateway --profile studio` | [Default chart](helm/relayna) |
| Run standard, interactive and conversational services | [Portable preview](docs/portable.md) on Spooltail or RabbitMQ with Redis | Compose only |
| Run parallel searches, rerun one branch and prepare a report | [Workflow preview](docs/interactive.md#run-the-workflow-preview) with five private workers | Compose only |
| Review search results, translate and summarize them | [Conversation preview](docs/interactive.md#run-the-conversation-preview) with a local fixture | Compose only |
| Answer a translation question and approve a summary | [Interactive preview](docs/interactive.md) with companion images | Compose only |
| Run the handler in Cell | [Cell override](profiles/cell.compose.yaml) on a trusted Linux host | Requires a separate supervisor |

## Run the reference stack

Use Git, Python 3.12+, Docker with Buildx and the Compose plugin, and a shell with no inherited Relayna or Compose overrides. Start in a new directory on a dedicated local Docker engine. The project name `relayna-local` and local image tags are shared across checkouts. If they already belong to another run, stop and [check isolation](docs/configuration.md#before-you-build).

```sh
git clone https://github.com/Relayna/relayna-deploy.git
cd relayna-deploy
python3 build.py --init-env
docker compose --profile gateway --profile studio config --services | sort
```

[![Terminal showing two base services and eight governed services at Deploy revision 71c6289](docs/assets/compose.png)](docs/assets/compose.png)

*Compose 5.7.1 on Deploy `71c6289`. The governed selection includes the one-time Studio migration. This checks configuration only.*

Keep ports `18380` (Gateway proxy), `18381` (control) and `18382` (Studio) free on `127.0.0.1`. For conflicts, set `RELAYNA_GATEWAY_PORT`, `RELAYNA_GATEWAY_CONTROL_PORT` and `RELAYNA_STUDIO_PORT` and [pass matching addresses to smoke.py](docs/verify.md#alternate-ports). For native ARM64, see [Studio image choices](docs/configuration.md#studio-on-arm64).

From the repository root, build and start the governed profile. Check the [readiness signals](docs/verify.md#check-the-listeners) before sending a task.

```sh
python3 build.py
docker compose --profile gateway --profile studio up -d --wait --wait-timeout 180
docker compose --profile gateway --profile studio ps -a
```

Only on your own fresh stack, run the provisioning test. It writes a Gateway project, policy, registration and key, registers the SDK in Studio and submits an echo task.

```sh
python3 smoke.py
```

Look for `Reference workflow passed for reference-…`. Sign in to [local Studio](http://127.0.0.1:18382/) with `RELAYNA_STUDIO_OPERATOR_TOKEN` from `.env` and look up that ID under `reference`. Keep `.env` and `.local/reference.key` private. To stop this project and keep its named volumes, run the following from the same checkout.

```sh
docker compose --profile gateway --profile studio down
```

## Install the Helm chart locally

Start with the cluster-free check below. The [kind walkthrough](docs/helm.md) covers image loading, the existing Secret, storage, port forwarding and cleanup. Uninstalling the release can delete its data claims.

```sh
helm lint helm/relayna
helm template relayna helm/relayna | grep '^kind:' | sort | uniq -c
```

## Run the SDK supervisor with Cell

Follow the [Cell setup](docs/cell.md) on a compatible Linux host. The SDK supervisor needs access to the Cell operator socket. Keep that access separate from the workload.

## Which versions run?

Deploy has no release tag for this snapshot. The [validated revision](https://github.com/Relayna/relayna-deploy/commit/71c6289c5a020a0bbaeac699ab9cde8d4ba9105b) uses the SDK 1.14.0 wheel and Studio 1.14.0 images. That snapshot used chart 0.1.1. This checkout packages chart 0.2.0 and adds [portable services for Compose](docs/portable.md). See the [changelog](CHANGELOG.md) for the distinction between the source build and the pinned stack. Follow the [pin guide](docs/configuration.md) if another quickstart checks out an older Deploy commit.

| Source | What to check |
| --- | --- |
| [sources.json](sources.json), [build.py](build.py), [Dockerfile.reference](Dockerfile.reference) | Component commits, wheel verification and image builds |
| [compose.yaml](compose.yaml), [profiles](profiles), [chart values](helm/relayna/values.yaml) | Services, image digests, ports and overrides |
| [smoke.py](smoke.py), [tests](tests/test_distribution.py) | Live task assertions and offline distribution checks |
| [Interactive overlay](profiles/interactive.compose.yaml), [coordinator](interactive/coordinator.md) | Opt-in preview, separate local images and scoped keys |

See the [Relayna component map](https://github.com/Relayna/relayna) and [v1.0 task contracts](https://github.com/Relayna/relayna-protocol/tree/main/contracts/v1.0).

## Verify a configuration change

From the repository root with uv, Compose and Helm installed, run the [validation checklist](docs/checks.md). Build the searchable documentation locally with the same strict settings.

```sh
uv run --no-project --with-requirements tests/requirements.txt python -m unittest discover -s tests -v
helm lint helm/relayna
helm package helm/relayna
uv run --no-project --with-requirements requirements-docs.txt mkdocs build --strict
```
