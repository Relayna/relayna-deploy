# Install the chart on local kind

Run from the `relayna-deploy` root. Helm alone can lint and render. A live install also needs Git, Python 3.12+, Docker with Buildx, kind, kubectl, and a dedicated local cluster with a default StorageClass.

## Render without a cluster

```sh
git rev-parse --short HEAD
helm version --short
helm lint helm/relayna
helm template relayna helm/relayna | grep '^kind:' | sort | uniq -c
```

[![Helm reports zero lint failures and counts one ConfigMap, seven Deployments, two claims and seven Services](assets/helm.png)](assets/helm.png)

*Deploy `71c6289`, Helm 4.3.3, chart 0.1.1. The icon recommendation is informational. The counts describe rendered YAML only.*

Compare the smaller profiles before choosing a values file.

```sh
helm template relayna helm/relayna -f profiles/developer.values.yaml | grep '^kind:' | sort | uniq -c
helm template relayna helm/relayna -f profiles/observable.values.yaml | grep '^kind:' | sort | uniq -c
```

| Selection | Deployments / Services | Claims | Keys needed in `relayna-local` |
| --- | --- | --- | --- |
| Developer | 2 / 2 | Spooltail | None |
| Observable | 6 / 6 | Spooltail, PostgreSQL | `db-password`, `studio-operator-token` |
| Governed (default) | 7 / 7 | Spooltail, PostgreSQL | Observable keys plus `gateway-admin-token` |

The last two profiles add a PostgreSQL initialization ConfigMap. The Studio backend runs `alembic upgrade head` in a `migrate` init container. This accounts for the extra service in [Compose](compose.md#inspect-the-selection). Every Deployment has one replica and uses `Recreate`. Services default to ClusterIP. Each claim requests 1 GiB by default.

**Stop here for a configuration review.** Rendering does not test image availability, storage provisioning, cluster permissions or readiness.

## Check the target

The remaining commands install the **governed** profile into a fresh namespace `relayna` in an existing disposable kind cluster named `relayna-dev`. Confirm this is your own local cluster before continuing.

```sh
kind get clusters
kubectl config get-contexts kind-relayna-dev
```

If either name is missing or unfamiliar, stop. On the confirmed cluster, check the nodes, available storage and namespace.

```sh
kubectl --context kind-relayna-dev get nodes -L kubernetes.io/arch
kubectl --context kind-relayna-dev get storageclass
kubectl --context kind-relayna-dev get namespace relayna --ignore-not-found
```

Expect a Ready node, a default StorageClass and no existing `relayna` namespace. If storage has no default, select a suitable class via `storage.storageClassName`. Stop for an existing namespace or any access error.

## Load the images

[Check the build environment](configuration.md#before-you-build). Use a build host matching the node architecture. Build and load the three local images on both AMD64 and ARM64.

```sh
python3 build.py --init-env
python3 build.py
kind load docker-image --name relayna-dev \
  relayna-local/gateway:reference relayna-local/sdk:reference relayna-local/spooltail:reference
```

The nodes need access to the pinned PostgreSQL, Redis and Studio images. On ARM64, run the same preparation and load commands above, then [build Studio locally](configuration.md#studio-on-arm64) and load both tags.

```sh
kind load docker-image --name relayna-dev \
  relayna-local/studio-backend:reference relayna-local/studio:reference
```

On ARM64 append `--set images.studioBackend=relayna-local/studio-backend:reference --set images.studio=relayna-local/studio:reference` to the Helm install command. For a private registry, provide matching `images` and `imagePullSecrets` values. The default pull policy is `IfNotPresent`.

## Create the Secret and install

Create the namespace once. If any command fails, stop before the next step. The Secret name must match `existingSecret`. This example maps the generated plain `.env` entries without printing them. It includes the optional usage token only if present.

```sh
kubectl --context kind-relayna-dev create namespace relayna
```

```sh
sed -n \
  -e 's/^RELAYNA_DB_PASSWORD=/db-password=/p' \
  -e 's/^RELAYNA_GATEWAY_ADMIN_TOKEN=/gateway-admin-token=/p' \
  -e 's/^RELAYNA_STUDIO_OPERATOR_TOKEN=/studio-operator-token=/p' \
  -e 's/^RELAYNA_STUDIO_GATEWAY_USAGE_TOKEN=/studio-gateway-usage-token=/p' .env |
  kubectl --context kind-relayna-dev -n relayna create secret generic relayna-local --from-env-file=/dev/stdin
kubectl --context kind-relayna-dev -n relayna get secret relayna-local
```

Expect three data entries, or four with the optional token. Do not print the Secret contents. For smaller profiles, supply only the required keys from the table and append the corresponding `-f profiles/…values.yaml` argument from the render step. Skip Secret creation for developer.

```sh
helm install relayna helm/relayna --kube-context kind-relayna-dev -n relayna --wait --timeout 5m
kubectl --context kind-relayna-dev -n relayna get deployments,pods,pvc
```

For governed, look for seven ready Deployments and two Bound claims. If the install times out, [inspect pod and claim state](troubleshooting.md#helm) before trying again.

## Reach the services

Check that the local ports are free. From the repository root, keep each forward open in its own terminal. Wait for the `Forwarding from 127.0.0.1` lines.

```sh
kubectl --context kind-relayna-dev -n relayna port-forward --address 127.0.0.1 svc/relayna-gateway 18380:8080 18381:8081
```

```sh
kubectl --context kind-relayna-dev -n relayna port-forward --address 127.0.0.1 svc/relayna-studio 18382:80
```

From a third terminal [check readiness and run the Helm smoke](verify.md#run-the-governed-smoke). Use `http://relayna-sdk:8080` for the in-cluster upstream and a separate key file. If Compose occupies these ports, change the left side of each mapping and pass [matching host URLs](verify.md#alternate-ports).

For observable, forward only Studio and [register the service](verify.md#register-an-observable-service). For developer, forward the SDK instead, then request `http://127.0.0.1:18379/relayna/capabilities` in another terminal.

```sh
kubectl --context kind-relayna-dev -n relayna port-forward --address 127.0.0.1 svc/relayna-sdk 18379:8080
```

Stop forwards with Ctrl+C. [Review data retention before uninstalling](troubleshooting.md#stop-your-own-stack).
