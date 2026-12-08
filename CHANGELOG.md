# Changelog

## v1.0.0 — First stable local prototype

This release brings together the standalone platform, the independent edge and consumer interfaces, and the reproducible maintenance pipeline. The device targets and maintenance dataset are simulated; the release is intended for local evaluation and further integration, not production deployment.

### Edge-cloud platform

- FastAPI cloud with SQLite persistence, heartbeat-based node availability and a versioned edge-cloud protocol.
- Independent pump and bicycle gateway simulators with distinct node identities, telemetry and point metadata.
- Remote write commands with scoped permissions, durable receipts, readback verification and explicit review of unknown execution outcomes instead of blind retries.
- WebSocket telemetry subscriptions, stable history pagination, revocable API keys and Python/TypeScript consumer SDKs.
- Bilingual monitoring and management pages, administrator/operator/viewer permissions, configurable high-threshold alarms and recovery.
- Optional adapter for a separately supplied BlueBird runtime and SDK; the original runtime and SDK are not bundled in this public repository.

### Data and maintenance

- Deterministic synthetic dataset, SDK-based incremental archive and configurable cleaning with source-event traceability, duplicate checks and missing-sample diagnostics.
- Independent sliding-window analysis with slope, baseline deviation, coverage and confirmation rules; weighted equipment-health assessment and bilingual dashboard.
- Ordered per-run audit timestamps even after a backward system-clock adjustment, using monotonic elapsed time for the completion estimate; observation timestamps remain unchanged.
- Seed-42 reproducibility experiment: 2,157 raw records, 2,112 cleaned samples, 97 assessment windows and 291 point-level evidence records. These results characterize the synthetic scenario, not field accuracy.

### Performance and deployment

- Bounded ingestion queue and group-commit SQLite writer with per-reading savepoints and commit-before-acknowledgement behavior.
- Reproducible local benchmark: at 64 concurrent simulated nodes, throughput increased from 159.9 to 440.6 samples/s and P95 latency decreased from 1,460 to 172 ms. Both benchmark runs verified all 15,750 samples; results are specific to the recorded test environment.
- Standalone multi-stage Docker image and Compose deployment with persistent named volumes, generated local credentials and loopback-bound browser ports.
- Automated deployment smoke test covering a clean build, two independent gateways, authorization, WebSocket delivery, simulated device write/readback, threshold alarm and recovery, and state preservation across container recreation.
- Independent GitHub Actions workflows for code/SDK tests and end-to-end Docker verification; actual product screenshots and matching English/Chinese quickstarts.

### Scope for future work

Validate the maintenance rules using real operating and failure data, evaluate larger deployments and realistic network conditions, and add production-grade transport security, operations and recovery practices.
