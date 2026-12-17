# Run the interactive tasks preview

Use the Compose overlay to answer a translation question, then approve a summary of the result. Both workers can run offline with synthetic text. The coordinator discovers the forms through Gateway. A prebuilt static UI is optional. The live check uses the same coordinator API and needs no browser or provider account.

**Use a fresh, disposable local project.** Startup creates Gateway projects, policies, registrations and keys, and registers the workers in Studio. Keep the network trusted. Studio reads the workers directly over private HTTP. Anyone with access to this machine's loopback listener can start a demo session.

This is a Compose-only preview. The base Compose file, source lock and Helm chart keep their existing versions. The chart has no preview workers, coordinator, additional listeners or volumes.

For standard report tasks and interactive approvals on either backend, use the [portable preview](portable.md).

## Select the images

Start in a clean Deploy checkout with [an isolated Docker engine](configuration.md#before-you-build), Buildx with the local Docker driver, and Compose v2.20 or later with `--wait`. Use matching interactive v1 revisions of [Gateway](https://github.com/Relayna/relayna-gateway), [SDK](https://github.com/Relayna/relayna-sdk), [Spooltail](https://github.com/Relayna/relayna-spooltail), [Studio](https://github.com/Relayna/relayna-studio) and [Examples](https://github.com/Relayna/relayna-examples). For the four-service conversation preview use the companion `feat/conversational-services-v1` branches. The original two-worker workflow also works with the `feat/interactive-tasks-v1` services. Record the exact commits used for a run. The ordinary `python3 build.py` builds the stable snapshot.

If you already have compatible images, skip the build commands and check the local tags below. Otherwise set these paths to your own clean checkouts. Build the SDK from source with the matching Spooltail Python client. The Examples image inherits both from that local SDK image.

```sh
SDK=../relayna-sdk
SPOOLTAIL=../relayna-spooltail
GATEWAY=../relayna-gateway
STUDIO=../relayna-studio
EXAMPLES=../relayna-examples
for repo in . "$SDK" "$SPOOLTAIL" "$GATEWAY" "$STUDIO" "$EXAMPLES"; do
  printf '%s ' "$repo"
  git -C "$repo" rev-parse HEAD
done

docker buildx build --load -t relayna-local/spooltail:interactive "$SPOOLTAIL"
docker buildx build --load -t relayna-local/gateway:interactive "$GATEWAY"
docker buildx build --load -t relayna-local/sdk:interactive -f Dockerfile.reference \
  --build-context "sdk=$SDK" --build-context "spooltail=$SPOOLTAIL" \
  --build-arg SDK_INSTALL_MODE=source .
docker buildx build --load -t relayna-local/studio-backend:interactive \
  -f "$STUDIO/studio/backend/Dockerfile" "$STUDIO"
docker buildx build --load -t relayna-local/studio:interactive \
  -f "$STUDIO/apps/studio/Dockerfile" "$STUDIO"
docker buildx build --load -t relayna-local/examples:interactive \
  -f interactive/Dockerfile.examples "$EXAMPLES/interactive"
docker buildx build --load -t relayna-local/coordinator:interactive -f interactive/Dockerfile .
```

For a native ARM64 Studio build, export `RELAYNA_STUDIO_PLATFORM=linux/arm64`. If you use other image names, set the standard [image overrides](configuration.md#build-only-what-you-need) plus `RELAYNA_INTERACTIVE_EXAMPLES_IMAGE` and `RELAYNA_COORDINATOR_IMAGE`. For a custom SDK tag pass `--build-arg "RELAYNA_SDK_IMAGE=$RELAYNA_SDK_IMAGE"` to the Examples build too. Set `SPOOLTAIL_BROKER_VERSION` to match the built broker if it differs from `0.0.9`.

## Start a private preview

Choose unused loopback ports. The defaults are `18380` and `18381` for Gateway, `18382` for Studio and `18392` for the coordinator. Use the [existing port overrides](verify.md#alternate-ports) and `RELAYNA_COORDINATOR_PORT` if needed. For a browser client, export `INTERACTIVE_UI_DIR` as the absolute path to its built static directory containing `index.html`. Only public files belong there. The coordinator serves that directory read-only at the same origin as `/api`.

Use a new project name if `relayna-interactive` is already taken. Run all commands in the same shell. The function below keeps the project, profiles and file selection together.

```sh
python3 build.py --init-env
mkdir -p .local/interactive-ui
interactive_compose() {
  docker compose -p relayna-interactive -f compose.yaml -f profiles/interactive.compose.yaml \
    --profile gateway --profile studio "$@"
}
interactive_compose config --services | sort
interactive_compose config --images | sort -u
```

Expect the eight governed services plus `interactive-init`, `translate`, `summarize`, `interactive-provision` and `coordinator`. Only Gateway, Studio and the coordinator publish host ports. The workers use separate task, status, feedback and cancellation topics on the same private broker. The preview images use local tags with pulling disabled.

```sh
interactive_compose up -d --wait --wait-timeout 240
interactive_compose ps -a
curl -fsS "http://127.0.0.1:${RELAYNA_COORDINATOR_PORT:-18392}/healthz"
```

Expect `studio-migrate`, `interactive-init` and `interactive-provision` to exit with code 0. The coordinator should report `{"status":"ready"}`. With a UI mounted, open `http://127.0.0.1:18392/` using your selected port. The configured browser origin uses `127.0.0.1`. With an empty UI directory, a 404 on `/` is normal.

## Run the conversation preview

Choose this option **before starting the stack**. Use fresh project volumes and available loopback ports. Do not switch modes on an existing project. Both the environment variable and the profile are required. Use the image build commands above with the conversation branches, including the Examples fixture and `search.json`.

```sh
python3 build.py --init-env
mkdir -p .local/interactive-ui
export INTERACTIVE_CONVERSATION=1
export INTERACTIVE_WINDOW_SECONDS=manual
conversation_compose() {
  docker compose -p relayna-conversation -f compose.yaml -f profiles/interactive.compose.yaml \
    --profile gateway --profile studio --profile conversation "$@"
}
conversation_compose config --services | sort
conversation_compose up -d --wait --wait-timeout 240
conversation_compose ps -a
```

Expect 16 services. The profile adds private `search` and `filter` workers and a separate `fixture` HTTP server using the same Examples image. The overlay sets `SEARCH_CONFIG=/app/search.json` for the search adapter. Its default upstream is `http://fixture:8080/search` with synthetic sources. No provider account is needed. The broker wakes deferred workers on feedback and cancellation. The three host-facing services and their ports stay the same. Helm continues to provide the standard stack only.

The following **submits four tasks and finishes two drafts** on your disposable fixture stack. It checks turn retries, four search results, three unique sources, an explicit review decision, parent links, manual finish and Gateway pricing. Use the unmodified fixture for this check.

```sh
conversation_compose run --rm --no-deps interactive-provision verify-conversation
```

Expect `Conversation workflow passed`. With a conversation UI mounted, try “Search for electric vehicles in Thailand, remove duplicates, let me review the sources, then translate into Thai and summarize in 3 bullets.” At review, refine the query or choose **Continue** or **Stop**. Choose **Finish** on the translation to start the summary. Finish the summary separately. In a new conversation try “Search for solar energy” followed by “Only include results from 2026”. The coordinator reuses the query and starts a new search from January 1, 2026.

The four registrations enable Gateway conversation validation in addition to task access. Each worker has its own upstream credential, volume and virtual key. The example prices for `POST /tasks` are USD 0.005 for search and USD 0.002 for filter. Translation and summary retain the interaction prices below. The coordinator stores the conversation and pending steps on its existing private volume. Stop this project with `conversation_compose down` and use the same function and environment to resume.

## Run the workflow preview

Use a **fresh disposable project** with the companion `feat/advanced-conversations` revisions and unused loopback ports. Follow the image build steps above, including the updated Examples fixture, `search.json` and `rest.json`. Keep the ordinary source lock unchanged. This mode requires both conversation and workflow settings, both profiles and manual finish. Leave optional flags unset for the smaller profiles.

```sh
python3 build.py --init-env
mkdir -p .local/interactive-ui
export INTERACTIVE_CONVERSATION=1 INTERACTIVE_WORKFLOWS=1
export INTERACTIVE_WINDOW_SECONDS=manual WORKER_WAKE=1
export CONVERSATION_IDLE_SECONDS=1800
workflow_compose() {
  docker compose -p relayna-workflows -f compose.yaml -f profiles/interactive.compose.yaml \
    --profile gateway --profile studio --profile conversation --profile workflows "$@"
}
workflow_compose config --services | sort
workflow_compose up -d --wait --wait-timeout 240
workflow_compose ps -a
```

Expect 17 services. The new `report` worker uses `REST_CONFIG=/app/rest.json` to send text and an optional title to the private read-only fixture at `http://fixture:8080/report`. It returns formatted text. The example Gateway estimate is USD 0.003 per report submission. The extra worker gets its own upstream credential, scoped virtual key and private state. Only Gateway, Studio and the coordinator publish ports. The Helm chart has no workflow services, ports or storage.

The following **submits five fixture tasks** on your disposable project. It joins solar and wind searches in a report, replaces solar with hydro and checks that only the changed search and report run again. It reads conversation events and verifies both reports and their Gateway prices.

```sh
workflow_compose run --rm --no-deps interactive-provision verify-workflows
```

Expect `Parallel workflow passed`. With a compatible UI, try “Search for solar energy and wind energy in parallel, then summarize both in 3 bullets”. Both searches can run at once. The summary stays editable until **Finish**. Replace one query to cancel the stale draft and get a fresh summary using the other result. A workflow can also take a structured graph without a model. Use the optional planner for other parallel requests. Complete any source review separately before starting parallel work.

The coordinator watches Gateway task events even when the UI disconnects. The worker option `WORKER_WAKE=1` uses deferred broker wake-ups for feedback and cancellation. Conversation mode enables the corresponding broker setting. After `CONVERSATION_IDLE_SECONDS` (a positive integer, default 1800) without a new turn or current task interaction, watching and scheduling pause. Already submitted tasks can still finish. Reconnect and choose **Resume** to restore the watches, or cancel a running workflow. Reads leave the deadline unchanged. Stop with `workflow_compose down`, preserving the volumes and environment for restart.

## Verify the workflow

**This submits two tasks.** Run only against the disposable project you just started.

```sh
interactive_compose run --rm --no-deps interactive-provision verify
```

Look for two task IDs and the final line `Interactive workflow passed`. The check starts a session, translates synthetic text, answers the worker's question using its current revision and question ID, then submits a distinct summary task using the completed result. It approves the summary. By default the check finishes the displayed translation explicitly. With
`INTERACTIVE_WINDOW_SECONDS=manual`, an ungated draft stays editable until you
choose **Finish** or cancel. A running task with `result.text` and `finish` in
`allowed_actions` is ready to review. Edits replace earlier work. Finish
uses the displayed revision and the planner cannot choose it. Approval
continues to withhold the result until the current revision is approved.

Set `INTERACTIVE_WINDOW_SECONDS` to a nonnegative number before startup for
automatic completion that many seconds after a draft is ready. Zero completes
immediately. For live translation, disable any separate upstream feedback
timer and allow concurrent requests so a replacement can start immediately.

For each decision the check expects a durable 202 receipt, the same receipt on coordinator retry, one applied feedback event and a completed text result. It checks the matching event IDs in Studio and polls the Gateway usage ledger for a successful `POST /tasks/{task_id}/interactions` observation. The example fixed estimates are USD 0.02 for `translate` and USD 0.01 for `summarize`. Other routes on those two services have no configured charge. The coordinator caches a confirmed receipt. Repeating a request directly at Gateway can create another priced usage row.

To inspect the events, sign in privately to [local Studio](http://127.0.0.1:18382/) with the matching operator token and look up each printed ID under its service. Studio's optional usage panel needs a separate [scoped usage token](configuration.md#initialize-credentials). The live check reads Gateway usage with each service's virtual key.

## Credentials and optional integrations

The network-isolated init job creates one bearer secret per worker. Each worker reads only its own secret at `INTERACTIVE_AUTH_FILE`. Provisioning supplies that raw value as the corresponding Gateway upstream credential. It creates a separate project and virtual key per service, refreshes Studio capabilities and checks that each key is denied access to every other worker. The coordinator reads one scoped key per enabled service from its read-only key volume. The browser's random `X-Demo-Session` value grants access to its tasks. Keep session values, keys, operator tokens and rendered configuration private.

The default translation uses a small deterministic vocabulary. The summarizer extracts sentences. The structured forms work without external services. For either optional integration below, add just the relevant service block to an ignored `.local/extra.compose.yaml` file. Include `-f .local/extra.compose.yaml` after the preview file in the shell function for every command. Use dedicated secret files outside the UI and source trees, readable by container UID 65532.

```yaml
services:
  translate:
    environment:
      TRANSLATION_KEY_FILE: /run/translation.key
    volumes:
      - /absolute/private/translation.key:/run/translation.key:ro
  coordinator:
    environment:
      PLANNER_KEY_FILE: /run/planner.key
    volumes:
      - /absolute/private/planner.key:/run/planner.key:ro
```

- For external translation, first register a compatible `translation-service` on **this disposable Gateway** and supply a virtual key scoped only to it. The worker submits child text tasks through Gateway. Keep provider credentials out of the worker. If the service needs feedback mode for multilingual output, add `TRANSLATION_STEERABLE: "1"` to the translator environment. This sends the full document in one child request when no glossary is set. Configure the upstream service to return its result immediately after translation.
- For natural language routing, the planner key enables direct OpenAI calls from the coordinator. Prompts, service schemas and recent user requests from the same conversation can leave the machine and incur costs. Worker results stay out of planner requests. Use synthetic text only.

## Stop and resume

```sh
interactive_compose down
```

Keep the generated `.env` and all project volumes together. PostgreSQL and Spooltail hold stack data. The two-worker preview adds three private state volumes, five credential volumes (three reserved and empty) and a virtual key volume. Conversation mode uses four credentials and adds search and filter state, for thirteen volumes in total. Workflow mode uses all five credentials and adds report state, for fourteen volumes in total. Repeat the same `up` command to resume. If a stored registration, policy, price or key differs, inspect the failed job with `interactive_compose logs interactive-provision` and check the selected project and images. Avoid replacing individual volumes or printing secrets. For a full reset, `interactive_compose down -v` permanently deletes the project's volumes, credentials and tasks. Use it only when retiring your own disposable run.
