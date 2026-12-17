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
| GET /api/services | Lists reachable interactive registrations and their input and action schemas. `planner_enabled` signals model routing and `conversation_enabled` signals the conversation API. |
| POST /api/tasks | Send a random `turn_id` UUID, `service` and `payload`. Returns 202 with `task_id` and `service`. |
| GET /api/tasks | Lists up to 100 recent tasks in this session. Rechecks the eight most recent unconfirmed submissions by reading status. |
| GET /api/tasks/{id}/history | Reads an event page. Pass `?after=` with the last event ID for the next page. Start over on 410. |
| GET /api/tasks/{id}/events | Stream status events using fetch with the session header. Forward the last event ID as `Last-Event-ID`. Fall back to history on disconnect or a gap. |
| POST /api/tasks/{id}/interactions | Send a UUID `interaction_id`, `action`, `input` and `expected_revision` (required on all conversation-capable services). Replies also require `question_id`. A 202 receipt confirms recording. Look for an applied or rejected event. |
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

Add a positive top-level `content_revision` to reuse a specific published
snapshot of a completed task. A missing or partial snapshot fails the request.
The coordinator takes `parent_revision` from the selected event’s interaction
revision. For live edits, `restore` takes `input: {"content_revision": 1}`
and the current `expected_revision`. It creates a new revision.

## Conversation API

Enable the [conversation profile](../docs/interactive.md#run-the-conversation-preview).
Use the same session header for every request. All successful conversation
requests return HTTP 200.

| Request | Behavior |
| --- | --- |
| POST /api/conversations | Send a UUID `conversation_id` and optional `title`. Repeating creation keeps the original title. |
| GET /api/conversations | Returns `conversations` with IDs and titles, newest first. |
| GET /api/conversations/{id} | Returns the ID, title, ordered `messages`, `active_task_id`, `busy` and `review_required`. Each started task has one assistant message with its service and task ID. |
| POST /api/conversations/{id}/messages | Send one of the turns below. Returns updated detail. Repeat the same UUID and body safely. Changing a used turn returns 409. |

```json
{"turn_id":"fbba2906-9205-4858-9029-c73c199ba3e3","text":"Search for solar energy"}
```

```json
{"turn_id":"f3f79691-5aa6-430f-a400-9dbb31609af9","service":"search","payload":{"query":"solar energy","limit":4}}
```

```json
{"turn_id":"0dc1dc83-2fb8-46c5-aa0e-b609a17f8eaa","decision":"continue"}
```

Structured turns can also include a parent and content revision. The decision
form accepts `continue` or `stop` only at review. Query refinements repeat
the review before any remaining steps. Poll detail about once a second
while busy or active. An active worker can accept messages during rendering
when it advertises `message`. Use the ordinary task controls for questions,
approval, cancellation and finish.

One coordinator process owns the SQLite queue and resumes outstanding work
on startup. A failed or cancelled task stops the chain. After repeated
Gateway errors, inspect task history before starting new work. Keep the
volume private since it contains user messages and pending requests.

## Optional language routing

If a planner key is mounted, a client can send a `prompt` instead of
`service` and `payload`, or instead of an edit's `action` and `input`.
The coordinator sends that prompt and the available schemas to the OpenAI
chat completions endpoint. The default model is `gpt-4.1-mini`. Set
`PLANNER_MODEL` to use a different compatible model. This costs money.
Use synthetic text. Structured requests bypass the planner. In conversations
the coordinator can also send the last five user requests, prior search
parameters and service name. The planner receives no worker results or
credentials. It can propose up to six steps using advertised read-only
services. Active task paraphrases can select only tone, language, glossary
or length edits allowed at the current revision. Answers,
approval decisions, finishing and cancellation require explicit client operations.
For an editable draft, send `action: finish`, `input: {}` and the displayed
`expected_revision` only when `finish` is allowed. Wait for completion before
using the result as a parent.

Run the focused tests from the Deploy repository root.

```sh
uv run --no-project --with-requirements interactive/requirements.txt python -m unittest discover -s interactive -v
```
