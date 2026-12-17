# Relayna Deploy changelog

## 0.2.0 - 2026-12-17

- Run [interactive tasks](docs/interactive.md) through a private Compose overlay. The coordinator discovers services through Gateway and keeps service credentials out of the browser.
- Add conversation history, source review, revision selection, streaming updates and workflows with parallel steps, explicit approvals, cancellation and reruns.
- Run [six portable services](docs/portable.md) on Spooltail by default. A separate test overlay supports RabbitMQ with Redis and mixed service backends. Use fresh projects and private volumes when switching.
- Package Helm chart 0.2.0 with the existing reference images and app version 1.0. The preview services and coordinator are Compose-only. The [source lock](sources.json) remains unchanged.
