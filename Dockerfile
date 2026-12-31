# Build the browser SDK using its checked-in dependency lock.
FROM node:22-bookworm-slim AS browser-build
WORKDIR /build/sdk
COPY sdk/typescript/package.json sdk/typescript/package-lock.json ./
RUN npm ci
COPY sdk/typescript/tsconfig.json ./
COPY sdk/typescript/src/ ./src/
RUN npm run build

FROM python:3.12-slim-bookworm AS runtime
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app:/app/cloud:/app/sdk/python/src
WORKDIR /app

COPY cloud/requirements.txt /app/cloud/requirements.txt
RUN python -m pip install --no-cache-dir --disable-pip-version-check -r /app/cloud/requirements.txt

# Copy independent application sources explicitly. Do not copy the whole repository.
COPY cloud/app/*.py /app/cloud/app/
COPY cloud/account_admin.py /app/cloud/account_admin.py
COPY cloud/edge_outbox.py /app/cloud/edge_outbox.py
COPY apps/monitor/ /app/apps/monitor/
COPY apps/maintenance/ /app/apps/maintenance/
COPY sdk/python/src/edge_node_cloud/ /app/sdk/python/src/edge_node_cloud/
COPY --from=browser-build /build/sdk/dist/ /app/sdk/typescript/dist/
COPY simulator/*.py /app/simulator/
COPY analytics/*.py /app/analytics/
COPY analytics/profiles/ /app/analytics/profiles/
COPY analytics/benchmarks/pump-v1.json /app/analytics/benchmarks/pump-v1.json
COPY demo/run.py demo/maintenance_lab.py demo/benchmark.py demo/benchmark_load.py demo/benchmark_verify.py /app/demo/
COPY consumers/*.py /app/consumers/
COPY deployment/*.py /app/deployment/

# Named volume roots are created with the same owner as the runtime process.
RUN groupadd --gid 10001 edge && \
    useradd --uid 10001 --gid 10001 --create-home edge && \
    install -d -o edge -g edge -m 0700 \
      /state/cloud /state/cloud-secret /state/pump-credentials \
      /state/bike-credentials /state/demo-access /state/pump-state \
      /state/bike-state /state/maintenance && \
    for directory in /state/cloud /state/cloud-secret /state/pump-credentials \
      /state/bike-credentials /state/demo-access /state/pump-state /state/bike-state /state/maintenance; do \
      install -o edge -g edge -m 0600 /dev/null "$directory/.keep"; \
    done
USER 10001:10001
CMD ["python", "-m", "deployment.cloud"]
