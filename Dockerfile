FROM python:3.13-slim AS build
RUN pip install --no-cache-dir uv
WORKDIR /build
COPY pyproject.toml uv.lock LICENSE ./
COPY docs/pypi.md docs/
COPY src src
RUN UV_PROJECT_ENVIRONMENT=/opt/sluice uv sync --locked --no-dev --extra server --no-editable

FROM python:3.13-slim
RUN useradd --uid 10001 --create-home sluice
COPY --from=build /opt/sluice /opt/sluice
# The practice tools with their fake data. Mount your own file here to protect your own tools.
COPY deploy/practice.yaml /etc/sluice/sluice.yaml
ENV PATH=/opt/sluice/bin:$PATH PYTHONUNBUFFERED=1
USER sluice
EXPOSE 8321
# Only asks whether the process lives. A restart would not repair the database, and it would make
# Sluice forget what the open sessions have read.
HEALTHCHECK --interval=30s --timeout=5s CMD ["python", "-c", "import os, urllib.request as r; r.urlopen(f\"http://127.0.0.1:{os.environ.get('PORT', 8321)}/livez\")"]
ENTRYPOINT ["sluice"]
CMD ["serve", "/etc/sluice/sluice.yaml", "--host", "0.0.0.0"]
