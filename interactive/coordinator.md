# Local interactive coordinator

Use the [Compose preview](../docs/interactive.md) on a trusted machine. The
coordinator is a single-process browser adapter. It reads Gateway credentials
from a private volume and can serve a static client on the same origin. The
browser generates a random UUID for the `X-Demo-Session` header and retains it
across reloads. Anyone with this value can act on that session's tasks.
Anyone who can reach the listener can create a new session and use its
services. Keep it on loopback. A production deployment needs authenticated
users, tenant-specific grants, quotas and a retention policy.

## Client requests

Use JSON for POST bodies. All API requests require the session header.
The status and command schemas follow the interactive task v1 preview.

| Request | Behavior |
| --- | --- |
| GET /healthz | Process readiness, no credentials |
| GET /api/services | Lists reachable interactive registrations and their input and action schemas. The `planner_enabled` flag controls optional free text. |
| POST /api/tasks | Send a random `turn_id` UUID, `service` and `payload`. Returns 202 with `task_id` and `service`. |
| GET /api/tasks | Lists up to 100 recent tasks in this session. Rechecks the eight most recent unconfirmed submissions by reading status. |
| GET /api/tasks/{id}/history | Reads an event page. Pass `?after=` with the last event ID for the next page. Start over on 410. |
| POST /api/tasks/{id}/interactions | Send a UUID `interaction_id`, `action`, `input` and optional `expected_revision`. Replies also require `question_id`. A 202 receipt confirms recording. Look for an applied or rejected event. |
| POST /api/tasks/{id}/cancel | Requests cancellation. Read history for the terminal outcome. |

For a follow-up, include a top-level `parent_task_id` when starting a new task.
The coordinator reads the completed parent in the same session, checks its
identity and revision, and supplies its text to the selected service. This
requires compatible text input and output schemas. Request bodies cannot
supply their own parent revision or service.

When a response is lost, resend the same request with its original ID.
The coordinator saves the resolved command before transmission. Reusing
an ID with different input returns 409. SQLite keeps ownership, input hashes,
receipts and unconfirmed payloads across restarts. Protect the state volume.
Each service also retains its own work and history.

## Optional language routing

If a planner key is mounted, a client can send a `prompt` instead of
`service` and `payload`, or instead of an edit's `action` and `input`.
The coordinator sends that prompt and the available schemas to the OpenAI
chat completions endpoint. The default model is `gpt-4.1-mini`. Set
`PLANNER_MODEL` to use a different compatible model. This costs money.
Use synthetic text. Structured requests bypass the planner. Answers,
approval decisions, finishing and cancellation require explicit client operations.
For an editable draft, send `action: finish`, `input: {}` and the displayed
`expected_revision` only when `finish` is allowed. Wait for completion before
using the result as a parent.

Run the focused tests from the Deploy repository root.

```sh
uv run --no-project --with-requirements interactive/requirements.txt python -m unittest discover -s interactive -p test_coordinator.py -v
```
