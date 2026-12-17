# Choose a deployment profile

Relayna Deploy packages a single-node development stack. Choose the smallest profile that answers your question. If you want to see a task travel through Gateway and appear in Studio, start with **Governed platform**.

| Profile | What you can check | [Compose](compose.md) | [Helm](helm.md) |
| --- | --- | --- | --- |
| Developer | Submit work directly to the SDK and read Spooltail history | [Developer override](compose.md#developer) | [Developer values](helm.md#render-without-a-cluster) |
| Observable agents | Register the SDK and inspect tasks in Studio | [Studio profile](compose.md#observable-agents) | [Observable values](helm.md#render-without-a-cluster) |
| Governed platform | Test authentication, retry, replay, cancellation responses and task usage | [Gateway and Studio](compose.md#governed-platform) | [Chart defaults](helm.md#render-without-a-cluster) |
| Portable preview | Pass completed work through a report and an approval gate | [Spooltail and RabbitMQ with Redis](portable.md) | Compose only |
| Workflow preview | Join two searches in a report and replace one branch | [Local workflow setup](interactive.md#run-the-workflow-preview) | Compose only |
| Interactive preview | Answer questions and approve a summary of a completed translation | [Companion images and overlay](interactive.md) | Compose only |
| Secure autonomous agents | Run a handler under [Cell](cell.md) supervision | [Cell override](cell.md#select-the-overlay) on Linux | Separate supervisor |

The base Compose file starts SDK and Spooltail without host ports. Either optional profile adds PostgreSQL and Redis. Gateway alone (`--profile gateway`) selects five services and omits Studio. Only the governed setup with the echo handler supports the whole [smoke test](verify.md).

## Follow one governed task

![A local client submits a task through Gateway to the SDK. The SDK uses Spooltail for delivery and history. An operator reads the same SDK task through Studio.](assets/task-path.svg)

The diagram shows the default host ports for Compose and the suggested Helm forwards. The client sends `POST /services/reference/tasks` to the Gateway proxy. Gateway checks the scoped key and routes to the SDK. The reference SDK process hosts both the HTTP service and the worker. The worker publishes the result to Spooltail. Studio reads task history from the registered SDK service. PostgreSQL and Redis support Gateway and Studio.

Inside the stack, both Gateway and Studio must be able to reach the SDK. Use `http://sdk:8080` for Compose or `http://relayna-sdk:8080` for the Helm release named `relayna`. Loopback in a container or pod points back to that container or pod.

## Start from a clean checkout

Use a POSIX shell. From a parent directory, clone once. Run subsequent commands from the repository root unless a step names a different directory.

```sh
git clone https://github.com/Relayna/relayna-deploy.git
cd relayna-deploy
git rev-parse --short HEAD
```

1. [Check the pins and local environment](configuration.md). These guides cover Deploy `71c6289` and its 1.14.0 SDK and Studio artifacts.
2. [Inspect Compose services](compose.md#inspect-the-selection) or [render the chart](helm.md#render-without-a-cluster). You can stop after these checks without launching anything.
3. For a live run, follow the setup on that page, [verify the result](verify.md), then [stop your own stack](troubleshooting.md#stop-your-own-stack).

**Keep this stack local.** Spooltail gRPC has TLS off, Studio uses HTTP session cookies and the Gateway provider URL is a placeholder. Do not expose these services to untrusted networks or use production credentials.

## Find the owner

- [Relayna](https://github.com/Relayna/relayna) maps the ecosystem. [Protocol](https://github.com/Relayna/relayna-protocol/tree/main/contracts/v1.0) defines the task contracts.
- [SDK](https://github.com/Relayna/relayna-sdk) owns the service and worker. [Spooltail](https://github.com/Relayna/relayna-spooltail) owns delivery and replay.
- [Gateway](https://github.com/Relayna/relayna-gateway) owns registration and policy. [Studio](https://github.com/Relayna/relayna-studio) owns task investigation.
- [Cell](https://github.com/Relayna/relayna-cell) owns the execution boundary. [Examples](https://github.com/Relayna/relayna-examples) supplies sample clients and workloads.
- [Validate a documentation or profile change](checks.md) before proposing an update here.
