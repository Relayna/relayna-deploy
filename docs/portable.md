# Run six portable services

Use this Compose preview to pass a finished summary to a standard report service and get an explicit decision from an interactive reviewer. **All six workers use Spooltail by default.** The optional [RabbitMQ and Redis test](#test-rabbitmq-and-redis) runs the same requests against a separate disposable project.

| Service | Mode | Input and completion |
| --- | --- | --- |
| `search` | Conversational | A `query` returns a JSON array in `result.text` |
| `filter` | Conversational | A source array in `text` returns deduplicated sources |
| `translate` | Conversational | `text` and `language` produce an editable translation |
| `summarize` | Conversational | `text` and optional `bullets` produce an editable summary |
| `report` | Standard | `text` and optional `title` produce a formatted report through the private REST fixture |
| `review` | Interactive | `text` opens a question immediately. Approval returns the original text. Declining fails the task. |

All six are read-only and support cancellation. The coordinator checks each registration through Gateway. Each has a separate upstream credential, project, scoped key and worker state. Only the four conversational registrations get Gateway conversation access. Sample pricing follows the [workflow preview](interactive.md#run-the-workflow-preview) with USD 0.001 per review submission. No provider key is needed.

## Prepare the images

Use a fresh checkout, a disposable Docker engine and unused [loopback ports](verify.md#alternate-ports). Follow the [local image build instructions](interactive.md#select-the-images) with Deploy 0.2.0, SDK 1.18.0, Examples 0.1.0, Studio 1.17.0, Gateway 1.10.0 and Spooltail 0.1.0 (broker and Python client). These versions refer to source trees. The previously published Spooltail 0.0.9 client lacks deferred settlement. Record the exact commits. Use the source SDK build, both Studio images and the new coordinator image. The stable source lock is unchanged. Helm chart 0.2.0 deploys the reference stack only. Set `INTERACTIVE_UI_DIR` to a compatible static Cortex build if you want a browser client.

Use synthetic material and keep the engine private. Anyone with loopback access can create a session and submit work. The provisioner creates registrations and keys. Keep the generated environment, session headers, full rendered configuration and volume contents private.

## Start with Spooltail

Run these commands from the Deploy root in a clean shell. Leave backend overrides unset. Choose a fresh project name if the example name is already in use.

```sh
python3 build.py --init-env
mkdir -p .local/interactive-ui
portable_compose() {
  docker compose -f compose.yaml -f profiles/interactive.compose.yaml \
    -f profiles/portable.compose.yaml --profile gateway --profile studio \
    --profile conversation --profile workflows --profile portable "$@"
}
portable_spooltail() {
  portable_compose -p relayna-portable-spooltail "$@"
}
portable_spooltail config --services | sort
portable_spooltail up -d --wait --wait-timeout 240
portable_spooltail ps -a
```

The overlay sets `INTERACTIVE_PORTABLE=1` on initialization, provisioning, the coordinator and all workers. It enables conversations, workflows, worker wake-ups and manual finish, and selects `RELAYNA_MODE` and `RELAYNA_BACKEND` per worker. Expect 18 services and 16 named volumes. Only Gateway, Studio and the coordinator publish ports, all on loopback. The coordinator defaults to `http://127.0.0.1:18392`. The init job, Studio migration and provisioner exit successfully before the coordinator is ready.

**The following test submits seven tasks.** Run it only on this disposable project with the unmodified offline fixtures.

```sh
portable_spooltail run --rm --no-deps interactive-provision verify-portable
```

Expect `Portable services passed`. The smoke checks the search and filter results, pauses for source review, explicitly continues and finishes both text drafts. It checks the six catalog entries, sends the completed summary to `report`, approves one review, checks the unchanged output and cancels another pending review. It also verifies Gateway prices for the completed tasks. To exercise a parallel join and branch replacement separately, run `portable_spooltail run --rm --no-deps interactive-provision verify-workflows`.

Stop the project with `portable_spooltail down` before reusing the ports. Preserve its volumes and environment to resume with the same settings. Never switch a worker's backend in a running or saved project. Initialization records each selection and rejects changes. Use fresh projects for backend tests.

## Test RabbitMQ and Redis

Use the same images and shell function above on an isolated engine. Adding the test overlay creates a private RabbitMQ 4 service and dedicated Redis 7 with AOF persistence. The original `redis` continues to serve Gateway and Studio. The reference SDK and Spooltail remain available for legacy verification. Expect 20 services, 20 volumes and the same published ports.

```sh
portable_rabbit() {
  PORTABLE_BACKEND=rabbitmq_redis portable_compose -p relayna-portable-rabbit \
    -f profiles/portable-rabbit.compose.yaml "$@"
}
portable_rabbit config --services | sort
portable_rabbit up -d --wait --wait-timeout 240
portable_rabbit run --rm --no-deps interactive-provision verify-portable
portable_rabbit down
```

The init job creates broker configuration on two private volumes mounted read-only by the daemons. Each Rabbit worker reads URLs from `RELAYNA_AMQP_URL_FILE` and `RELAYNA_REDIS_URL_FILE` in its own mounted credential directory. These test workers share broker access within the project. Spooltail workers receive no URL files. The two additional data volumes persist RabbitMQ and Redis state. Workers use separate state directories under `/state` for each backend. Do not copy tasks, credentials or individual volumes between projects.

For a mixed test, leave the default as Spooltail and override selected workers. Each uppercase service name plus `_BACKEND` takes precedence over `PORTABLE_BACKEND`. This example uses RabbitMQ and Redis for translation and review. The other four workers use Spooltail.

```sh
portable_mixed() {
  TRANSLATE_BACKEND=rabbitmq_redis REVIEW_BACKEND=rabbitmq_redis \
    portable_compose -p relayna-portable-mixed -f profiles/portable-rabbit.compose.yaml "$@"
}
portable_mixed up -d --wait --wait-timeout 240
portable_mixed run --rm --no-deps interactive-provision verify-portable
portable_mixed down
```

For permanent cleanup, run the matching function with `down -v` only for a disposable project you own. This deletes its tasks, credentials and broker state.

## Use the coordinator API

See the [portable protocol guide](https://github.com/Relayna/relayna-protocol/blob/main/docs/portable-services.md) and [coordinator OpenAPI document](https://github.com/Relayna/relayna-protocol/blob/main/contracts/preview/coordinator.openapi.yaml). Send a private random UUID in `X-Demo-Session` on every `/api` request. Keep it for the entire workflow. Send JSON with `Content-Type: application/json`. Use a fresh UUID for each new turn or interaction and reuse the original ID and body after a lost response.

1. Read `GET /api/services`. For portable entries, use `service_profile.mode`, `backend`, `output`, `side_effects` and `cancellation`. Render the form from `interaction.input_schema`. A standard form has an empty action list in this catalog.
2. Send the following to `POST /api/tasks`. A 202 response contains the qualified `task_id`.

```json
{"turn_id":"70de68fc-73cb-49e4-9241-762bb1d9229a","service":"report","payload":{"text":"Solar and wind","title":"Energy"}}
```

3. Read `GET /api/tasks/{task_id}/history` or stream `GET /api/tasks/{task_id}/events`. Resume history with `?after=` or the stream with `Last-Event-ID`. After `completed`, replace the example parent ID below with the report ID and submit a new task.

```json
{"turn_id":"a1991b73-ce80-4987-ac77-c6b2c4b7f7dd","service":"review","parent_task_id":"report~example","payload":{}}
```

4. Wait for `waiting_for_approval`. Read `meta.interaction` from the latest event. Check `allowed_actions`, copy `question.id` and `revision` into the following request, then send it to `POST /api/tasks/{review_task_id}/interactions` only after the user approves.

```json
{"interaction_id":"010d4db3-963e-42b0-a29d-7f4b08aacfa1","action":"approve","question_id":"example","expected_revision":0,"input":{"approved":true}}
```

A 202 receipt confirms recording. Wait for the terminal event to confirm the outcome. To decline, send `approved: false` instead. Review offers no draft or Finish action. Use `POST /api/tasks/{task_id}/cancel` for a supported cancellation and read history for the outcome.

The same service and payload fields work in structured conversation turns. Read-only services can participate in graphs and follow-ups across backends. The coordinator supplies completed parent text, formats source arrays as numbered paragraphs for prose steps and blocks dependent work until approval or manual finish. Use explicit forms for services with external effects.

For an offline example, try “Search for solar, review the sources, then prepare a report and send for approval”. Choose Continue at the source review to start the report. The reviewer then asks for a separate approval. The planner cannot make either decision.
