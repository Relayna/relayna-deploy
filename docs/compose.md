# Run with Docker Compose

Work from the `relayna-deploy` root. Use Git, Python 3.12+ and the Docker Compose plugin (v2 or later with `--wait`). Use a clean shell without `COMPOSE_FILE` or `COMPOSE_PROFILES` overrides. You can list services before building images.

## Inspect the selection

```sh
python3 build.py --init-env
git rev-parse --short HEAD
docker compose version
docker compose config --services | sort
docker compose --profile gateway --profile studio config --services | sort
```

[![Terminal showing sdk and spooltail in the base file and all eight services when Gateway and Studio are selected](assets/compose.png)](assets/compose.png)

*Deploy `71c6289` with Compose 5.7.1. The first list selects two services. The second adds Gateway, PostgreSQL, Redis, Studio, its backend and its migration.*

Inspect individual selections with these commands. The Studio profile includes seven services. Gateway alone includes five. Check `config --images` for the local tags and Studio digests before starting.

```sh
docker compose --profile studio config --services | sort
docker compose --profile gateway config --services | sort
docker compose --profile gateway --profile studio config --images | sort
```

These commands resolve configuration only. For a live run, [check the engine and pins](configuration.md#before-you-build), then choose **one** path below. Run from the same shell through cleanup. The commands assume the default ports are free.

## Developer

Use this for a host-side client or [Relayna Examples](https://github.com/Relayna/relayna-examples). The second file publishes SDK HTTP on `127.0.0.1:18379` and Spooltail gRPC on `127.0.0.1:17443`. Set `RELAYNA_SDK_PORT` or `RELAYNA_SPOOLTAIL_PORT` before startup to change them.

```sh
python3 build.py --image sdk --image spooltail
docker compose -f compose.yaml -f profiles/developer.compose.yaml up -d --wait --wait-timeout 180
docker compose -f compose.yaml -f profiles/developer.compose.yaml ps -a
curl -fsS "http://127.0.0.1:${RELAYNA_SDK_PORT:-18379}/relayna/capabilities"
```

Look for `spooltail.task_history.v1` and `spooltail.cancel.v1` in the response. The SDK connects to `spooltail:7443` internally even when you change the host port. This profile has no Gateway or Studio. Stop here and use a client that talks directly to the SDK.

## Observable agents

Use this to inspect the SDK service from Studio without Gateway. The command publishes only Studio. To submit from a host client too, add `-f compose.yaml -f profiles/developer.compose.yaml` immediately after `docker compose` for every command including teardown.

```sh
python3 build.py --image sdk --image spooltail
docker compose --profile studio up -d --wait --wait-timeout 180
docker compose --profile studio ps -a
curl -fsS http://127.0.0.1:18382/studio/auth/config
```

Expect `studio-migrate` to exit with code 0 and the backend and frontend to become healthy. [Register the SDK in Studio](verify.md#register-an-observable-service) using `http://sdk:8080`. The full smoke requires Gateway.

## Governed platform

Use this path for a complete echo task. The default build loads three local images. Docker pulls the digest-pinned Studio images when needed. For ARM64, [choose emulation or native builds](configuration.md#studio-on-arm64).

```sh
python3 build.py
docker compose --profile gateway --profile studio up -d --wait --wait-timeout 180
docker compose --profile gateway --profile studio ps -a
```

Only Gateway and Studio publish host ports. For alternate ports, [set overrides before startup](verify.md#alternate-ports).

| Listener | Host default | Container port |
| --- | --- | --- |
| Gateway proxy | `127.0.0.1:18380` | `8080` |
| Gateway control | `127.0.0.1:18381` | `8081` |
| Studio | `127.0.0.1:18382` | `80` |

PostgreSQL and Redis have health checks. Studio waits for its migration and backend. Gateway depends on a healthy SDK, PostgreSQL and Redis, but does not have a Compose health check of its own. [Check the listeners and run smoke.py](verify.md) after startup.

## Interactive preview

The [interactive guide](interactive.md) uses a separate Compose project and companion images. The overlay adds two private workers, a loopback coordinator and two setup jobs to the governed selection. The [conversation profile](interactive.md#run-the-conversation-preview) adds two more private workers and a local search fixture. Startup provisions Gateway and Studio. Use a fresh, disposable project for this path.

## Stop the selected profile

Repeat the exact files, profiles and project options used for startup. For example, to stop only the governed project above and retain the named volumes, run the following.

```sh
docker compose --profile gateway --profile studio down
```

See [cleanup by profile](troubleshooting.md#stop-your-own-stack) for the other commands and data retention details.
