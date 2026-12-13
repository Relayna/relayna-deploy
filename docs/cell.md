# Run the SDK supervisor with Cell

Use this optional Compose override on a **trusted Linux host or VM** running [Relayna Cell](https://github.com/Relayna/relayna-cell) with its supported runtime. The SDK owns broker credentials, delivery and status reporting. The launcher delegates a task attempt to Cell. The workload image must be available to the container engine used by the Cell server.

The chart has no Cell switch. For Kubernetes, plan a separately deployed supervisor with the Cell operator. A chart render cannot verify this boundary.

## Prepare the launcher and workload

Follow the [pinned Cell task guide](https://github.com/Relayna/relayna-cell/blob/2577b048da3833f26ee03c6ebc75386e22d6a9f2/examples/relayna-sdk-task/README.md) to set up and test the server and workload. Use the Go toolchain required by that checkout. From the Deploy repository root on the Linux host, build the launcher in a new sibling checkout.

```sh
git clone https://github.com/Relayna/relayna-cell.git ../relayna-cell-reference
git -C ../relayna-cell-reference checkout --detach 2577b048da3833f26ee03c6ebc75386e22d6a9f2
(cd ../relayna-cell-reference && go build -o ./bin/cell-task ./cmd/cell-task)
```

For the echo workload, use the Cell guide to build `relayna-cell/sdk-task:local` in the server's engine. The following example assumes that image exists. Use an immutable image reference when you need a fixed workload. For another handler, use its own test input and expected result.

## Verify the operator boundary

Run from the Deploy root. Replace the socket directory if the trusted operator chose another location.

```sh
export RELAYNA_CELL_HOST_LAUNCHER="$(cd ../relayna-cell-reference && pwd)/bin/cell-task"
export RELAYNA_CELL_HOST_SOCKET_DIR=/run/relayna-cell
export RELAYNA_CELL_IMAGE=relayna-cell/sdk-task:local
test -x "$RELAYNA_CELL_HOST_LAUNCHER" && test -S "$RELAYNA_CELL_HOST_SOCKET_DIR/api.sock"
```

Stop if either check fails, the Docker engine cannot see those paths, or the socket owner is unknown. The override runs the SDK as `0:0`, drops all capabilities, sets `no-new-privileges` and mounts the launcher and socket directory read-only. **Socket access grants operator authority** even with a read-only bind. Never pass the socket to the workload or loosen its permissions.

## Select the overlay

[Prepare the dedicated engine](configuration.md#before-you-build). Inspect the combined files before launch.

```sh
python3 build.py --init-env
docker compose -f compose.yaml -f profiles/developer.compose.yaml \
  -f profiles/cell.compose.yaml config --services | sort
```

Expect only `sdk` and `spooltail`. Cell runs separately. The launcher timeout defaults to 60 seconds (`RELAYNA_CELL_TIMEOUT`). Inference defaults to `off`. Enable `RELAYNA_CELL_INFERENCE=on` only after configuring scoped inference policy and credentials on the trusted Cell host.

```sh
python3 build.py --image sdk --image spooltail
docker compose -f compose.yaml -f profiles/developer.compose.yaml \
  -f profiles/cell.compose.yaml up -d --wait --wait-timeout 180
curl -fsS http://127.0.0.1:18379/relayna/capabilities
```

A capabilities response checks the SDK. Submit a synthetic task with [Relayna Examples](https://github.com/Relayna/relayna-examples) and verify the matching attempt, result and cleanup in Cell's execution evidence. Stop if execution or deletion cannot be confirmed. For the governed path, build Gateway too and add `--profile gateway --profile studio` before the Compose subcommand. The [governed smoke](verify.md) expects an echo response.

## Stop the supervisor

Use the same files and profiles you started. For the two-service example, run this command.

```sh
docker compose -f compose.yaml -f profiles/developer.compose.yaml \
  -f profiles/cell.compose.yaml down
```

The host Cell server has its own lifecycle. Confirm any outstanding attempts with its operator.
