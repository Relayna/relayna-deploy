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
| GET /api/services | Lists reachable interactive and portable registrations and their input and action schemas. `planner_enabled` signals model routing and `conversation_enabled` signals the conversation API. `workflows_enabled` advertises graph execution. |
| POST /api/tasks | Send a random `turn_id` UUID, `service` and `payload`. Returns 202 with `task_id` and `service`. |
| GET /api/tasks | Lists up to 100 recent tasks in this session. Rechecks the eight most recent unconfirmed submissions by reading status. |
| GET /api/tasks/{id}/history | Reads an event page. Pass `?after=` with the last event ID for the next page. Start over on 410. |
| GET /api/tasks/{id}/events | Stream status events using fetch with the session header. Forward the last event ID as `Last-Event-ID`. Fall back to history on disconnect or a gap. |
| POST /api/tasks/{id}/interactions | Send a UUID `interaction_id`, `action`, `input` and `expected_revision` (required on all portable or conversation-capable services). Replies also require `question_id`. A 202 receipt confirms recording. Look for an applied or rejected event. |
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

## Portable discovery and controls

See the [six-service setup and request examples](../docs/portable.md) and
[coordinator OpenAPI](https://github.com/Relayna/relayna-protocol/blob/feat/portable-services/contracts/preview/coordinator.openapi.yaml).
The coordinator recognizes a paired `relayna.service.v1` flag and
`service_profile` through Gateway. It omits inconsistent registrations.
Portable entries retain their profile and a common `interaction` form.
Only conversational entries have a `conversation` descriptor. Legacy
interactive registrations retain their original catalog shape.

Use the mode and backend from the profile. Standard entries have
`actions: []` and accept no interactions. Interactive entries use explicit
actions only. Offer the intersection of descriptor actions and the current
event's `meta.interaction.allowed_actions`. Use the separate cancel endpoint
only if `service_profile.cancellation` is true. Unsupported controls return
422. A stale revision, stale question or currently unavailable action
returns 409. Read the latest history before choosing another action.
An immutable standard result without interaction metadata has parent
revision zero. Omit `content_revision` unless the parent supports snapshots.

## Conversation API

Enable the [conversation profile](../docs/interactive.md#run-the-conversation-preview).
Use the same session header for every request. All successful conversation
requests return HTTP 200.

| Request | Behavior |
| --- | --- |
| POST /api/conversations | Send a UUID `conversation_id` and optional `title`. Repeating creation keeps the original title. |
| GET /api/conversations | Returns `conversations` with IDs and titles, newest first. |
| GET /api/conversations/{id} | Returns the ID, title, ordered `messages`, `active_task_id`, `busy` and `review_required`. Each started task has one assistant message with its service and task ID. |
| GET /api/conversations/{id}/events | Stream full detail as default SSE messages, initially and on change. Ignore keepalive comments. Reconnect with the session header to get the latest detail. |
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
the review before any remaining steps. Use the conversation stream for plan changes and the linked task streams for live drafts and revision usage. An active worker can accept messages during rendering
when it advertises `message`. Use the ordinary task controls for questions,
approval, cancellation and finish.

One coordinator process owns the SQLite queue and resumes outstanding work
on startup. A failed or cancelled task stops the chain. After repeated
Gateway errors, inspect task history before starting new work. Keep the
volume private since it contains user messages and pending requests.

Gateway task SSE drives the queue independently of browser connections. On
disconnect the coordinator retries with the last task event ID. A cursor gap
or restart starts a fresh replay. Durable submission and interaction IDs
protect retries. The coordinator uses task status for explicit parent reads
and edit guards. A receipt alone cannot advance the plan.

The detail field `expired` becomes true after `CONVERSATION_IDLE_SECONDS`
(default 1800, minimum 1) without a user turn or interaction on a current
task. Reads and reconnects do not reset the deadline. The queue stops watching
and scheduling, leaving submitted tasks and review gates intact. Send
`{"turn_id":"5d6d20d2-7dde-4f1c-b768-50519dc3c4aa","decision":"resume"}`
to reattach and continue. A running workflow can also be cancelled while expired.

## Parallel workflows

Use the [workflow profile](../docs/interactive.md#run-the-workflow-preview).
A turn can supply a graph directly, without a planner.

```json
{
  "turn_id": "a8211382-e364-4ed7-a64b-b241d41d26d0",
  "workflow": {
    "nodes": [
      {"id":"solar","service":"search","payload":{"query":"solar energy"}},
      {"id":"wind","service":"search","payload":{"query":"wind energy"}},
      {"id":"summary","service":"summarize","depends_on":["solar","wind"],"payload":{"bullets":3}},
      {"id":"brief","service":"report","depends_on":["summary"],"payload":{"title":"Energy"}}
    ]
  }
}
```

Use 1–12 nodes with unique case-sensitive IDs matching
`[A-Za-z][A-Za-z0-9_-]{0,47}`. Each node needs a service and a payload.
Dependencies default to `[]` and must be distinct, known and acyclic.
The coordinator discovers registrations through Gateway using the
`<service>.key` files in its private key directory. Register other compatible
services with scoped keys and task grants. Add conversation grants only
for conversational services. Only discovered `read_only` services with
a strategy other than `clarify` can run automatically. Standard and
interactive steps use the portable profile's output and side effects.

Omit `text` on dependents and omit all parent metadata. A dependent must
accept a string `text` input. The coordinator checks the graph and static
inputs before starting tasks. It waits for every parent to complete, resolves
the published outputs in dependency order and validates the final payload.
Single-parent tasks keep v1 lineage. A join combines source arrays for source
processing, or joins text with blank lines, formatting sources as prose.
The graph records all dependency links. Task outputs stay out of planner prompts.

Detail includes `workflow.status` and `workflow.nodes`. Each node has a
`generation` starting at 1 and a `status` of `pending`, `running`, `completed`,
`failed` or `cancelled`. A launched node also has a `task_id`. Use the linked
task controls to answer questions, approve or finish each editable branch.
Messages target the first ready active task. A failure or cancellation stops
descendants. Independent branches continue. The workflow stays `running`
until it ends as `completed`, `failed` or `cancelled`.

```json
{"turn_id":"dedfa8fd-d6ae-488b-88fe-dd6cde268e2c","rerun":{"node_id":"solar","payload":{"query":"rooftop solar"}}}
```

A rerun replaces the entire payload, increments the generation of that node
and all its descendants, and requests cancellation of superseded tasks.
Earlier task links remain in messages. Only current tasks can advance the
graph. Rerun an unsuccessful parent before its child. To stop all pending
and running branches, send a fresh turn with `decision` set to
`cancel_workflow`. Check task history for the actual outcomes of cancellation
races.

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
services. With workflows enabled it can also propose a graph under the
same bounds and validation as structured turns. Root text and queries must
appear in the request. Source review stays on the sequential path.
In workflow mode the coordinator sends the full active-draft message to the
worker with the current revision. The worker can interpret the request against
its own draft history. In the smaller conversation profile the planner can
propose simple tone, language, glossary or length edits. Scoped changes,
compound requests and explanations stay as messages. Answers,
approval decisions, finishing and cancellation require explicit client operations.
For an editable draft, send `action: finish`, `input: {}` and the displayed
`expected_revision` only when `finish` is allowed. Wait for completion before
using the result as a parent.

Run the focused tests from the Deploy repository root.

```sh
uv run --no-project --with-requirements interactive/requirements.txt python -m unittest discover -s interactive -v
```
