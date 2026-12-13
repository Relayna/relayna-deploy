# Check the pins and local configuration

Run commands from the `relayna-deploy` repository root. For a render alone, use [Compose](compose.md#inspect-the-selection) or [Helm](helm.md#render-without-a-cluster). Building images needs Git, Python 3.12+, a local Docker engine with Buildx and network access to GitHub, image registries and package repositories.

## Identify the snapshot

The terminal captures use untagged Deploy commit [71c6289](https://github.com/Relayna/relayna-deploy/commit/71c6289c5a020a0bbaeac699ab9cde8d4ba9105b). Chart `0.1.1` and its `appVersion` of `1.0` are chart metadata. The actual components come from [sources.json](https://github.com/Relayna/relayna-deploy/blob/71c6289/sources.json), [Compose](https://github.com/Relayna/relayna-deploy/blob/71c6289/compose.yaml) and [chart values](https://github.com/Relayna/relayna-deploy/blob/71c6289/helm/relayna/values.yaml).

```sh
git rev-parse HEAD
python3 -m json.tool sources.json
```

| Input | Verified revision | How it reaches the stack |
| --- | --- | --- |
| Gateway | [935779a](https://github.com/Relayna/relayna-gateway/commit/935779a2ea07ce1c21555b070dfbec07ebdff4d9) | Local source build |
| Spooltail | [97c49a2](https://github.com/Relayna/relayna-spooltail/commit/97c49a2e9322869306e22d7313ca4461620f7bf6) | Broker `0.0.6` and Python client for the SDK image |
| SDK | [828b20a](https://github.com/Relayna/relayna-sdk/commit/828b20a0b833fc90733632f5a87b9992b81c82f9) | Reference service and dependency lock plus the [1.14.0 wheel](https://github.com/Relayna/relayna-sdk/releases/tag/sdk-v1.14.0) |
| Studio | [2919abe](https://github.com/Relayna/relayna-studio/commit/2919abe982a89895eaa883c96fe2a77912a6d653) | [1.14.0 images](https://github.com/Relayna/relayna-studio/releases/tag/studio-v1.14.0) by digest, or explicit local builds |
| Cell | [2577b04](https://github.com/Relayna/relayna-cell/commit/2577b048da3833f26ee03c6ebc75386e22d6a9f2) | Optional [host launcher](cell.md), built separately |

`Dockerfile.reference` verifies the wheel with `ADD --checksum`. The downloaded wheel matched `wheel_sha256`, and the two public Studio manifests matched the SHA-256 digests in Compose and Helm at the captured revision. The migration uses the backend image. PostgreSQL and Redis also use digest references.

**Following an older quickstart?** Deploy [fe8df35](https://github.com/Relayna/relayna-deploy/tree/fe8df352554e2e961ef27463e6ab673c76c08ade) builds Studio locally by default and uses SDK source. Follow that checkout's instructions and lock together. Newer component commits and changes on sibling branches do not enter a pinned build automatically. To reproduce the captures, use a separate clone and run `git checkout --detach 71c6289c5a020a0bbaeac699ab9cde8d4ba9105b` there.

## Before you build

Use an isolated development engine. Check the target before contacting it, then check for existing resources. Start by checking the selected context.

```sh
docker context show
```

If the context, `DOCKER_HOST` or selected builder points somewhere unexpected, stop. On the intended local engine, check for collisions.

```sh
docker buildx version
docker compose version
docker compose ls -a
docker volume ls --filter label=com.docker.compose.project=relayna-local
docker image ls 'relayna-local/*'
```

A second checkout shares the default Compose project `relayna-local` and the image tags on that engine. Stop if the project, volumes or tags belong to another run. Use a separate engine or deliberately isolate the project, tags, ports, credentials and key files. A different port alone does not isolate state.

## Initialize credentials

```sh
python3 build.py --init-env
```

This creates a private `.env` (mode `0600`) or prints `Using existing` and leaves the file intact. It does not build images. Compose interpolates required variables before profile selection, so initialize even for the developer profile. Helm only needs the corresponding keys for enabled components.

| Variable | Purpose | Helm Secret key |
| --- | --- | --- |
| `RELAYNA_DB_PASSWORD` | PostgreSQL initialization and application connections | `db-password` |
| `RELAYNA_GATEWAY_ADMIN_TOKEN` | Gateway bootstrap and smoke provisioning | `gateway-admin-token` |
| `RELAYNA_STUDIO_OPERATOR_TOKEN` | Studio sign-in and smoke provisioning | `studio-operator-token` |
| `RELAYNA_STUDIO_GATEWAY_USAGE_TOKEN` | Optional scoped Gateway usage lookup from Studio | `studio-gateway-usage-token` |

Only the first three are generated. Leave the optional token unset unless you have provisioned a scoped token. When supplied, configure it for both the Studio backend and the smoke process. Never substitute the admin token.

Keep `.env` and `.local/*.key` out of logs, screenshots and commits. Avoid dumping full `docker compose config` output. Shell variables can override file values. `smoke.py` reads plain `NAME=value` pairs and does not interpret shell quoting or substitutions. Changing `.env` does not reset stored credentials.

## Build only what you need

Choose one command. The first builds SDK, Spooltail and Gateway for a governed stack. The second skips Gateway for developer or observable use.

```sh
python3 build.py
```

```sh
python3 build.py --image sdk --image spooltail
```

The builder fetches the locked commits into temporary directories and loads `relayna-local/<name>:reference` into Docker. For a custom tag, export the corresponding `RELAYNA_SDK_IMAGE`, `RELAYNA_SPOOLTAIL_IMAGE` or `RELAYNA_GATEWAY_IMAGE` **before** the build. The Python builder reads its process environment only. Use the same tags for Compose or override Helm's `images` entries. Check the SDK image labels against the lock.

```sh
docker image inspect "${RELAYNA_SDK_IMAGE:-relayna-local/sdk:reference}" \
  --format '{{index .Config.Labels "org.opencontainers.image.revision"}} {{index .Config.Labels "org.relayna.sdk.wheel.sha256"}}'
```

The first value should equal `sdk.commit` and the second `sdk.wheel_sha256`. Stop on a mismatch. Preserve `SPOOLTAIL_BROKER_VERSION=0.0.6` and `RELAYNA_CANCEL_TOPIC=reference.cancel` (Helm `broker.version` and `broker.cancelTopic`) for the current smoke checks.

## Studio on ARM64

Released Studio images target Linux AMD64. Compose requests `linux/amd64` and Docker Desktop can use emulation on Apple Silicon. For native ARM64, build both Studio images on an ARM64 build host with default tags.

```sh
python3 build.py --image studio-backend --image studio
```

For Compose, set these variables in the shell used to start the stack.

```sh
export RELAYNA_STUDIO_BACKEND_IMAGE=relayna-local/studio-backend:reference
export RELAYNA_STUDIO_IMAGE=relayna-local/studio:reference
export RELAYNA_STUDIO_PLATFORM=linux/arm64
```

For Kubernetes, [load the matching images and override both chart values](helm.md#load-the-images). Helm does not read these Compose variables.
