# Troubleshooting and cleanup

Work from the original Deploy checkout with the same environment, files, profiles and project name. Confirm the engine or cluster first. **Stop if ownership is unclear.** Inspect only your local resources. Keep logs private and redact tokens, connection strings, task content and machine paths before sharing an error.

## Compose

For a governed run, check the state of all containers, including the completed migration. Omit unavailable services and adjust the profile flags for smaller stacks.

```sh
docker compose --profile gateway --profile studio ps -a
docker compose --profile gateway --profile studio logs --tail 50 sdk studio-migrate studio-backend
```

| Symptom | Check first |
| --- | --- |
| Required variable missing during `config` | Run `python3 build.py --init-env` from the repository root. It leaves existing files unchanged. Check for missing variable names and stale shell overrides privately. |
| Unexpected services or ports | Check `COMPOSE_FILE`, `COMPOSE_PROFILES`, project name and the order of `-f` arguments. Compare [service lists](compose.md#inspect-the-selection). |
| Local image unavailable | SDK, Spooltail and Gateway use `pull_policy: never`. Build the selected tags into the same local engine. Compare [image labels and pins](configuration.md#build-only-what-you-need). |
| Wheel checksum or image digest fails | Stop. Check the commit, lock, network and registry access. Keep checksum and digest verification enabled. |
| Studio fails with a platform error | Check the node architecture and both Studio image choices. Use [native ARM64 builds](configuration.md#studio-on-arm64) if needed. |
| Address already in use | Leave the other process alone. Choose [free ports](verify.md#alternate-ports) and use the same addresses for readiness and smoke. |
| SDK repeatedly restarts | Check Spooltail first. Compose waits for the broker container to start, then the SDK pings it. Keep `spooltail:7443` as the internal target. |
| Studio migration exited | Exit 0 is expected. Otherwise check PostgreSQL readiness, the original database password and migration logs. The initialization SQL runs on fresh database storage. |
| Gateway readiness returns 503 | Check PostgreSQL and Redis. Verify the control port, separate from the proxy. Wait for readiness before smoke. |

## Helm

Use these read-only commands for your dedicated `kind-relayna-dev` context and `relayna` namespace.

```sh
helm status relayna --kube-context kind-relayna-dev -n relayna
kubectl --context kind-relayna-dev -n relayna get deployments,pods,pvc
kubectl --context kind-relayna-dev -n relayna get events --sort-by=.metadata.creationTimestamp
```

- **Pending claims** — Check the default StorageClass, available capacity and `storage.storageClassName`. Resolve storage before retrying the install.
- **ImagePullBackOff** — Check images loaded into the named kind cluster, node architecture, digest access and any registry pull secrets.
- **CreateContainerConfigError** — Check that `existingSecret` names a Secret in the release namespace with the [required keys](helm.md#render-without-a-cluster). Never paste Secret YAML into a report.
- **Studio stuck in Init** — Check PostgreSQL first. Inspect the migration privately with `kubectl --context kind-relayna-dev -n relayna logs deployment/relayna-studio-backend -c migrate --tail=50`.
- **Forward disconnected** — Check pod readiness and restart only your [port forwards](helm.md#reach-the-services). Confirm both point to the same cluster and namespace.

## Smoke and registration

| Error or symptom | Safe next action |
| --- | --- |
| Readiness timeout or connection refused | Verify host ports and forwards. Check [both listeners](verify.md#check-the-listeners) and identify the failing one before retrying. |
| Unexpected 401 or 403 | Match the credentials to the stack and check shell overrides. The unauthenticated submission deliberately expects 401. |
| Policy, service, upstream or auth mode differs | Stop. Check whether another project owns `reference`. Compare `http://sdk:8080` with `http://relayna-sdk:8080`. Do not overwrite an existing registration. |
| Gateway has a key but the private file is missing | Supply its original file via `--key-file`. A new filename cannot recover an issued key. Stop if the original is unavailable. |
| A file exists but Gateway has no reference key | Verify this really is a new database. Select a fresh unused `--key-file` under `.local/` and preserve the old file. |
| Missing history, cancellation, broker stats or usage | Check pins and cancellation topic, then refresh Studio capabilities. Verify any optional scoped usage token on both sides. `--baseline` skips current checks and is for earlier revisions only. |

## Stop your own stack

**Compose.** Pick the one command matching your start. Preserve any extra files and project flags. See [Cell shutdown](cell.md#stop-the-supervisor) for the supervisor override.

**Developer**

```sh
docker compose -f compose.yaml -f profiles/developer.compose.yaml down
```

**Observable**

```sh
docker compose --profile studio down
```

**Governed**

```sh
docker compose --profile gateway --profile studio down
```

`down` retains named PostgreSQL and Spooltail volumes. Keep the matching `.env` and task key for reuse. Redis has no named data volume here. Avoid volume removal and global pruning.

**Helm.** Stop each port forward with Ctrl+C. To keep data in place, leave the release installed. The chart manages the claims directly. Uninstall can remove them and the storage provisioner may delete the backing data. Check the claims and confirm that this release is disposable or backed up before proceeding.

```sh
kubectl --context kind-relayna-dev -n relayna get pvc
helm list --kube-context kind-relayna-dev -n relayna
```

Only for the disposable release you created, uninstall it and check for remaining resources.

```sh
helm uninstall relayna --kube-context kind-relayna-dev -n relayna
kubectl --context kind-relayna-dev -n relayna get deployments,services,pvc
```

The pre-created Secret and namespace are outside the release. If you created the Secret solely for this run and nothing uses it, remove it separately. Keep shared namespaces and clusters intact.

```sh
kubectl --context kind-relayna-dev -n relayna delete secret relayna-local
```
