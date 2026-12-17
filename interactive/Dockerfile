# syntax=docker/dockerfile:1
FROM python:3.13-slim-bookworm@sha256:a5a7017efc5969e00ae2b91c8eb0631049a569652aa4ffc4501769049ae45c72
WORKDIR /interactive
COPY interactive/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt && pip check \
    && install -d -m 0700 -o 65532 -g 65532 /state /run/interactive-keys /run/translate-auth /run/summarize-auth /run/search-auth /run/filter-auth /run/report-auth /run/review-auth \
    && install -d -m 0755 -o 65532 -g 65532 /run/rabbit-config /run/redis-config
COPY smoke.py interactive/preview.py interactive/coordinator.py interactive/conversations.py interactive/planning.py interactive/portable.py interactive/workflows.py interactive/watching.py ./
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 65532:65532
EXPOSE 8080
CMD ["uvicorn", "coordinator:app", "--host", "0.0.0.0", "--port", "8080"]
