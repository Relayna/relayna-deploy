# Validate changes

Run from the Deploy repository root with Git, uv, Python 3.12+, the Docker Compose plugin and Helm on `PATH`. These checks need no running Relayna services or cluster.

## Distribution checks

```sh
docker compose version
helm version --short
uv run --no-project --with-requirements tests/requirements.txt python -m unittest discover -s tests -v
uv run --no-project --python 3.13 --with-requirements interactive/requirements.txt python -m unittest discover -s interactive -v
helm lint helm/relayna
helm package helm/relayna
```

Expect both suites to pass without skips, zero lint failures and a local `relayna-0.2.0.tgz` archive. If a tool is missing, some tests can skip. Check the summary. The tests cover the source lock, builder selection, profile membership, exposed ports, Studio image alignment and Kubernetes resources. The [interactive preview](interactive.md) checks also cover secret mounts, registration, key scope, pricing and the coordinator with a simulated Gateway.

For a profile change, compare the [Compose service lists](compose.md#inspect-the-selection) and [Helm resource counts](helm.md#render-without-a-cluster) against the intended profile. Treat [live task verification](verify.md) as a separate, state-changing check on a disposable stack.

## Build the documentation

```sh
uv run --no-project --with-requirements requirements-docs.txt mkdocs build --strict
```

The HTML goes to `.local/site/`. For a local preview on an unused loopback port, run the following and open `http://127.0.0.1:22649/`. Stop with Ctrl+C.

```sh
uv run --no-project --with-requirements requirements-docs.txt mkdocs serve -a 127.0.0.1:22649
```

Check navigation, search, copy buttons, light and dark modes, README links and image captions. Keep repository-relative links in the README and use local Markdown links between guide pages. The [central quickstart](https://github.com/Relayna/relayna/blob/main/docs/quickstart.md) and [profile map](https://github.com/Relayna/relayna/blob/main/docs/deployment-profiles.md) link into README headings.

## Refresh a terminal capture

The [Compose](compose.md#inspect-the-selection) and [Helm](helm.md#render-without-a-cluster) images show real command output from a private temporary checkout of Deploy `71c6289`. The shell sessions were replayed in an xterm.js terminal. Only generated local credentials were used for Compose interpolation.

1. Check out the revision in a clean directory. Run the commands beside the image, including the revision and tool version. Initialize Compose credentials outside the visible capture.
2. Capture the service names or rendered object counts. Keep all commands, output and warnings legible. Exclude user paths, credentials, raw Compose configuration and unrelated terminal history.
3. Inspect the image at page width, update the alt text and caption, and record the revision in the surrounding text. Keep copyable commands alongside it.
4. Rebuild strictly. Verify that the README and guide still point to the intended image. A render cannot establish live readiness or task completion.
