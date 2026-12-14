# Relayna Deploy

This repository packages the reference stack. Check `sources.json` for the
component revisions, `build.py` for image selection, and `profiles/` for
overrides to `compose.yaml` and `helm/relayna/`.

## Keep deployments reproducible

- Keep pins, checksums and image digests consistent. When changing a
  profile, compare the services, exposed ports and storage in both Compose
  and Helm. Update the profile guide and the matching test.
- Use a disposable Docker project or cluster. Keep generated credentials
  and rendered secrets out of commits and logs. [The smoke test](docs/verify.md)
  provisions access and submits work. Never point it at a shared stack.

## Verify

From the root with Python 3.12+, uv, Docker Compose and Helm, run the
[configuration checks](docs/checks.md) and check for skipped tests.

```sh
uv run --no-project --with-requirements tests/requirements.txt python -m unittest discover -s tests -v
helm lint helm/relayna
```

Report live task results separately from configuration checks.
