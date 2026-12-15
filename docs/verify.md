# Verify readiness and a task

Use this guide from the `relayna-deploy` root after starting [Compose](compose.md) or opening [Helm port forwards](helm.md#reach-the-services). For developer, check [SDK capabilities](compose.md#developer) only. For observable, [register the service](#register-an-observable-service). The provisioning smoke requires Gateway, Studio and the reference echo worker.

For the Compose-only preview, run the [interactive task check](interactive.md#verify-the-workflow) to exercise decisions, task history and per-service interaction pricing.

## Check the listeners

Confirm that the addresses belong to your own local stack. For default governed ports, check the Gateway control API and Studio through the frontend.

```sh
curl -fsS http://127.0.0.1:18381/admin-ui/readyz
curl -fsS http://127.0.0.1:18382/studio/auth/config
```

Expect HTTP 200 from both. Gateway returns `{"status":"ready"}` when PostgreSQL and Redis are ready. Studio returns an authentication configuration. If either fails, [diagnose startup](troubleshooting.md) before provisioning anything. These responses alone do not test the worker.

## Run the governed smoke

**This writes state.** On a fresh local stack, `smoke.py` provisions the `Relayna local reference` Gateway project, project policy, `reference` service and a scoped key. It also registers the SDK in Studio and refreshes capabilities. Subsequent runs check existing records for compatibility and submit a new task. Do not use this script against shared or production endpoints.

Choose the command for your stack. Keep the original `.env` with its matching key file. The script uses the Gateway admin and Studio operator tokens from the environment or `.env`. Use `--env-file` to specify a different credential file.

### Compose

```sh
python3 smoke.py
```

The SDK upstream defaults to `http://sdk:8080` and the task key goes in `.local/reference.key`.

### Helm

Keep both forwards open. The service DNS name includes the Helm release name. Use a separate key file because this Gateway has a different database.

```sh
python3 smoke.py --sdk-upstream http://relayna-sdk:8080 --key-file .local/helm-reference.key
```

Both backends use `--sdk-upstream` unless you explicitly set `--studio-sdk-upstream` for Studio. Never pass a host-side forward as the internal SDK URL.

## Interpret the result

The expected final line starts with `Reference workflow passed for reference-` followed by a unique ID suffix. Only a successful run prints this line. The script checks the following behavior.

| Stage | Evidence required by the script |
| --- | --- |
| Authorization and retry | An unauthenticated submission gets 401. Two identical authorized submissions get 202 with the same ID. A changed payload gets 409. |
| Execution | One attempt reaches one `completed` event with `{"echo":{"number":21}}`. Latest status agrees with the event stream. |
| Replay | History and server-sent events agree. Replay excludes the cursor. A missing cursor produces HTTP 410 for history and a gap event for streaming. |
| Studio | The registered service advertises task history. Studio returns the same terminal event, history and live Spooltail information. |
| Cancellation and usage | Cancellation of a missing task gets 404 and a completed task gets 409. Gateway usage matches the task and service. Studio usage is checked when the optional usage token is supplied. |

Open [local Studio](http://127.0.0.1:18382/) at the port you selected. Sign in privately with `RELAYNA_STUDIO_OPERATOR_TOKEN` from the matching `.env`. Look up the full printed task ID under `reference`. Compare the completed result and event sequence with the checks above. A failed script can leave partial provisioning behind. [Resolve the first error](troubleshooting.md#smoke-and-registration) before retrying.

## Alternate ports

For Compose, choose three unused loopback ports. Export the variables **before** running the governed `up` command, and keep the same shell for verification and shutdown. These examples use ports 22640–22642.

```sh
export RELAYNA_GATEWAY_PORT=22640
export RELAYNA_GATEWAY_CONTROL_PORT=22641
export RELAYNA_STUDIO_PORT=22642
```

After startup, verify the matching listeners. The script does not infer these ports from Compose.

```sh
curl -fsS http://127.0.0.1:22641/admin-ui/readyz
curl -fsS http://127.0.0.1:22642/studio/auth/config
python3 smoke.py --gateway http://127.0.0.1:22640 \
  --control http://127.0.0.1:22641 --studio http://127.0.0.1:22642
```

For Helm, use `22640:8080 22641:8081` and `22642:80` on the [port forwards](helm.md#reach-the-services) instead of exporting variables. Run the two curl checks above, then use the following command for the cluster.

```sh
python3 smoke.py --gateway http://127.0.0.1:22640 \
  --control http://127.0.0.1:22641 --studio http://127.0.0.1:22642 \
  --sdk-upstream http://relayna-sdk:8080 --key-file .local/helm-reference.key
```

## Register an observable service

For Studio without Gateway, open the local Studio frontend and sign in with the operator token. The governed smoke handles this registration automatically.

1. In **Services**, look for `reference` first. If it belongs to another setup, stop.
2. For a new record choose **New Service**. Enter `reference` for **Service id**, `Relayna local reference` for **Name**, `local` for **Environment** and `internal_network` for **Auth mode**.
3. Set **Base URL** to `http://sdk:8080` for Compose or `http://relayna-sdk:8080` for the chart installed as `relayna`. Choose **Register Service**.
4. On the service detail page choose **Refresh**. Confirm the capability data includes `spooltail.task_history.v1`. An empty task list is expected until a client submits work.

When finished, [stop the stack you started](troubleshooting.md#stop-your-own-stack).
