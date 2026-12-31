# Edge Cloud Platform

[English](README.md) | [简体中文](README.zh-CN.md)

[![CI](https://github.com/zhao2132/edge-cloud-platform/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/zhao2132/edge-cloud-platform/actions/workflows/ci.yml) [![Docker deployment](https://github.com/zhao2132/edge-cloud-platform/actions/workflows/deployment.yml/badge.svg?branch=main)](https://github.com/zhao2132/edge-cloud-platform/actions/workflows/deployment.yml)

[Version history](https://github.com/zhao2132/edge-cloud-platform/releases) · [Changelog](CHANGELOG.md)

A FastAPI platform that connects industrial gateways, a bicycle simulator and an emulated ESP32-C3 through one device protocol. It supports authorized remote control, offline delivery, time-series history and reproducible maintenance analytics.

**Python · FastAPI · PostgreSQL / TimescaleDB · SQLite · WebSocket · TypeScript · JavaScript · scikit-learn · Docker Compose**

## Architecture

```mermaid
flowchart LR
    I["Industrial pump simulator"] <-->|"v1 telemetry / commands"| C["FastAPI cloud"]
    B["Bicycle gateway simulator"] <-->|"v1 telemetry / unlock sounds"| C
    Q["ESP32-C3 / MicroPython in QEMU"] <-->|"Serial gateway"| C
    E["BlueBird edge runtime"] <-->|"Optional SDK adapter"| C
    C -->|"Telemetry writes"| W["Bounded queue / group commit"]
    W --> S[("SQLite")]
    S -->|"Live data / pending readings"| C
    S -->|"Checkpointed batches"| P[("Optional TimescaleDB")]
    P -->|"Archived history"| C
    C <-->|"REST / WebSocket"| M["Bilingual monitor and management"]
    C <-->|"Python / TypeScript SDK"| X["External consumers"]
    C -->|"Paged telemetry history"| A["Independent archive"]
    A --> D["Data cleaning"]
    D --> F[("Clean samples and diagnostics")]
    F --> T["Independent trend analysis"]
    T --> R[("Trend evidence and alerts")]
    R --> H["Equipment health assessment"]
    H --> V["Bilingual maintenance dashboard"]
    F --> V
```

## Implemented capabilities

- **Anomaly detection experiments** compare fixed limits, moving averages and Isolation Forest on paired synthetic pump runs. The [interactive comparison](#pump-anomaly-benchmark) shows event timing, missed faults, false alarms and separate communication timeouts.
- **Time-series history** with [TimescaleDB](docs/deployment.md#timescale), partitioning by observation time, resumable SQLite migration, scoped pagination across archived and pending records, and an administrator view of backlog and connection status.
- **Device integration:** registered node identities, authenticated telemetry ingestion, heartbeat-based availability, a versioned protocol, and independent industrial and bicycle gateways.
- **Offline telemetry:** the pump, bicycle and optional BlueBird bridge persist readings locally, then replay unacknowledged samples in order. The [v1 upload protocol](docs/protocol-v1.md) uses per-node sample IDs to return the original receipt after a lost response.
- **Monitoring after reconnection** uses an authorized point catalog so quiet sensors remain visible. The chart orders readings by observation time, while history cursors still pick up late arrivals in commit order. [Dataset replay](analytics/README.md) can resume from a local checkpoint.
- **Device control:** scoped write commands, unique command IDs, durable edge receipts, readback verification, and administrator review of unknown execution outcomes.
- **Consumer access:** live WebSocket subscriptions, history pagination with observation-time filters and stable cursors, Python and TypeScript SDKs, and revocable API keys restricted to nodes and points.
- **Web management:** Chinese/English language switching, live telemetry trends, configurable threshold alarms, role-based accounts, API key administration, and command review.
- **Data engineering:** deterministic synthetic pump telemetry, incremental archiving through the public SDK, configurable cleaning policies, and traceable cleaned samples, quality diagnostics, duplicate detection, and missing intervals.
- **Independent trend analysis:** observation-time sliding windows, historical baselines, configurable directional slope and deviation rules, minimum coverage, consecutive-window confirmation, and persisted, traceable analysis evidence for maintenance investigation. The analyzer reads a cleaning run without requiring a running cloud server.
- **Health assessment and maintenance dashboard:** configurable weighted health index, evidence-based composite warnings, synchronized measurement trends, data quality diagnostics and missing intervals, and a bilingual web interface for completed assessment runs.
- **Concurrent ingestion:** bounded write queue, a dedicated SQLite writer thread, group commits with per-reading savepoints, commit-before-acknowledgement semantics, and reproducible ingestion and history integrity benchmarks.
- **Containerized deployment:** a multi-stage image, a Compose-managed cloud service, two independently registered edge simulators, an isolated maintenance analytics service, and named volumes for persistent state and credentials.

The pump and bicycle simulators share the cloud protocol and storage while maintaining distinct node identities and units. The platform is a local, working prototype with simulated measurements and control targets.

## Product screenshots

The following screens were captured from the running Compose deployment using simulated devices and synthetic maintenance data. The interface supports both English and Chinese.

### Live monitoring and device control

[<img src="docs/images/live-monitor.png" alt="Live monitoring and device control" width="880">](docs/images/live-monitor.png)

Live temperature crosses the configured threshold after an authorized command. The command table shows the matching device readback and the resulting active alarm.

### Node and access management

[<img src="docs/images/management.png" alt="Node and access management" width="880">](docs/images/management.png)

Administrator view of configurable alarm thresholds, command review and scoped viewer/operator API keys.

### Independent maintenance analytics

[<img src="docs/images/maintenance.png" alt="Independent maintenance analytics" width="880">](docs/images/maintenance.png)

A health assessment window classified as high risk (18/100), with time-aligned sensor trends, point-level evidence and data quality information from the reproducible synthetic scenario.

## Run with Docker Compose (recommended)

Requirements: Docker Engine with Linux containers and Docker Compose v2. On Windows with Docker Desktop, enable WSL 2 integration for your Ubuntu distribution. The image installs the Python dependencies and builds the browser SDK automatically.

```bash
git clone https://github.com/zhao2132/edge-cloud-platform.git
cd edge-cloud-platform
docker compose up -d --build
docker compose ps -a
```

The first startup provisions the pump and bicycle nodes, creates local administrator and viewer credentials, and generates an independent synthetic historical assessment for the maintenance dashboard. Allow the one-time provisioning job and maintenance initialization to finish. The provisioning job should exit successfully while the other services continue running. The historical assessment uses synthetic data and is independent of the live simulator telemetry.

| Page | Local URL |
| --- | --- |
| Live monitor | [http://127.0.0.1:18080/monitor/](http://127.0.0.1:18080/monitor/) |
| Management | [http://127.0.0.1:18080/manage/](http://127.0.0.1:18080/manage/) |
| Maintenance analytics | [http://127.0.0.1:18160/](http://127.0.0.1:18160/) |

Retrieve the initial browser administrator credentials and read-only viewer API key from your own terminal. Keep the output private and out of Git.

```bash
docker compose run --rm --no-deps provision python -m deployment.provision --show-access
```

Use the viewer key for the live monitor and the administrator credentials for management. Create an operator key with write access to the simulated pump's temperature point `101/1001` to try the command and readback workflow described below.

```bash
docker compose down
docker compose up -d
```

The ordinary stop and restart sequence retains named volumes in the same Compose project, including cloud records, node identities, both telemetry queues, simulated pump state and receipts, initial access credentials, and the completed maintenance assessment. Reserve `docker compose down -v` for intentional deletion of those volumes. Both published browser ports bind to the host loopback interface by default. See [deployment details](docs/deployment.md) for port configuration, credential handling and deployment scope.

## Run with TimescaleDB

For a **separate deployment** with PostgreSQL 17 and TimescaleDB, run these commands from the repository root with both browser ports free. Wait for `provision` to exit successfully before the last command. The default quick start and local demos continue to use SQLite alone.

```bash
python3 deployment/init_timescale.py
docker compose -p edge-ts --env-file cloud/data/.env.timescale -f compose.yaml -f compose.timescale.yaml up -d --build
docker compose -p edge-ts --env-file cloud/data/.env.timescale -f compose.yaml -f compose.timescale.yaml ps -a
docker compose -p edge-ts --env-file cloud/data/.env.timescale -f compose.yaml -f compose.timescale.yaml run --rm --no-deps provision python -m deployment.provision --show-access
```

Keep the printed credentials private. Sign in to [Management](http://127.0.0.1:18080/manage/) as administrator and check **Telemetry storage**. The database has no published port. For an existing deployment, back up the volumes before enabling the overlay. See [migration, recovery and verification](docs/deployment.md#timescale).

## Run locally without Docker

Requirements: Python 3.11+ (CI uses 3.12), Node.js 22.12+ and npm. The demo uses temporary local databases and generated credentials. The standalone demo, analytics and benchmarks do not require the optional BlueBird runtime or SDK.

```bash
git clone https://github.com/zhao2132/edge-cloud-platform.git
cd edge-cloud-platform

python3 -m venv cloud/.venv
cloud/.venv/bin/python -m pip install -r cloud/requirements.txt
npm --prefix sdk/typescript ci
npm --prefix sdk/typescript run build

cloud/.venv/bin/python demo/run.py --management --bike --port 18080
```

1. Open the Dashboard and Management URLs printed in the terminal. Select **English** to switch the interface.
2. Use the generated viewer API key to explore pump temperature/vibration and bicycle battery/docking telemetry.
3. Sign in to Management using the generated administrator credentials. Create an operator API key with write permission for the **simulated pump's temperature point** `101/1001`.
4. Connect the dashboard with that key, select the pump temperature, open **Point commands**, and send the value `31`. Observe the matched readback and active threshold alarm; send `25` to observe recovery.
5. Revoke the operator key in Management and observe the connected consumer losing access.
6. In Management, select **Simulated bicycle station**. Under **Bicycle unlock sound**, choose **Use test tone** or a local WAV, then **Preview** and **Send to selected bicycle**. Watch the version and simulated play count after the next unlock.

The [small-file channel](docs/protocol-v1.md#bike-prompt) accepts mono 16-bit PCM WAV at 8–48 kHz, up to 10 seconds and 512 KiB. Only administrators can queue a sound. The gateway validates the download and saves the audio and receipt together. An interrupted transfer retries from the start. Select a recent version and send it again to restore its content as a new version.

To exercise the review workflow, add `--example-unknown` when starting the demo. This creates an intentionally unconfirmed receipt on the isolated simulated pump. An administrator can review its original outcome, record confirmation and a note, and release the point for subsequent commands.

Stop the demo with Ctrl+C. Temporary data and credentials are recreated each time.

## ESP32-C3 cooling station

After the local setup above, run these commands on x86-64 Ubuntu or WSL. The first command prepares the optional emulator and firmware once. The second runs an isolated control-loop check. The third starts the interactive monitor.

```bash
cloud/.venv/bin/python -m simulator.esp32.setup
cloud/.venv/bin/python demo/verify_esp32.py
cloud/.venv/bin/python demo/run.py --esp32 --management --bike
```

Connect the monitor with the temporary **ESP32 fan operator key**. On the cooling station, temperatures above 30 °C open an alarm. Select `301/1002` and send **True** in **Point commands**. Check the separate readback, fan speed at `301/1003`, and alarm recovery at or below 28 °C on `301/1001`. Send **False** to switch off the fan. The operator can read all three points and write only the switch.

The [MicroPython application](simulator/esp32/firmware.py) runs inside Espressif QEMU. It models the sensor, relay and fan speed in software. A Linux gateway exchanges serial frames with the guest and uses the existing cloud protocol. [Runtime requirements and scope](demo/README.md#esp32-c3).

## Reproducible data engineering experiment

Generate 720 one-minute synthetic pump sampling steps, including temperature, vibration, flow, and deliberately injected data quality issues. Then upload the data to an isolated cloud, archive the three points through the consumer SDK, and run the independent cleaner.

```bash
cloud/.venv/bin/python -m analytics.dataset \
  --output analytics/data/pump-42.jsonl --seed 42 --samples 720

cloud/.venv/bin/python demo/maintenance_lab.py \
  --output-dir analytics/data/clean-42
```

The output directory must be new. It contains `raw.sqlite3` and `clean.sqlite3`. The default synthetic scenario generates **2,157 records**, with **2,112 retained** after configurable quality, duplicate and range checks. Valid late samples are reordered and missing sample times are recorded. Synthetic scenario labels remain in the generated file for evaluation. Every cleaned sample retains its source event identifier.

## Reproducible maintenance trend analysis

Run the independent analyzer on the cleaned data:

```bash
cloud/.venv/bin/python -m analytics.analyze \
  --clean-db analytics/data/clean-42/clean.sqlite3 \
  --profile analytics/profiles/pump-trend.json \
  --output analytics/data/clean-42/trends.sqlite3
```

The default policy uses the first three hours for baseline calibration, followed by complete 60-minute windows every five minutes. The analyzer uses only measurements observed before each window ends. It records the window mean, actual observation-time regression slope per hour, directional deviation from the baseline, coverage, confirmation count and an explanation for the status (`NORMAL`, `WATCH`, `TREND_ALERT`, or `INSUFFICIENT_DATA`). A trend is confirmed when three consecutive windows satisfy the configured directional slope and deviation thresholds. A minimum of 80% valid sampling coverage is required.

For the 12-hour example, the default policy produces **97 windows per point and 291 results** across the three points. The seed-42 synthetic degradation begins at 04:48 UTC. The first confirmed trend alerts occur at 06:00 UTC for temperature and vibration and 06:10 UTC for flow. Regression tests with fixed seeds 42, 7 and 1234 verify detection during synthetic degradation and no confirmed trend alerts in the evaluated fully normal windows. The synthetic labels are test-only and are never supplied to the analyzer.

Alternatively, replay, archive, clean and analyze in one command using the generated dataset:

```bash
cloud/.venv/bin/python demo/maintenance_lab.py \
  --dataset analytics/data/pump-42.jsonl \
  --profile analytics/profiles/pump-synthetic.json \
  --trend-profile analytics/profiles/pump-trend.json \
  --output-dir analytics/data/trend-lab-42
```

Use a new output directory. It retains `raw.sqlite3`, `clean.sqlite3` and `trends.sqlite3`. Analysis runs preserve source identifiers, configuration and window evidence for audit. Use `--run <cleaning-run-UUID>` with the analyzer if the cleaning database contains multiple runs.

This experiment demonstrates reproducible trend detection on simulated data. A confirmed trend is a signal for investigation, not a validated forecast of real equipment failure or remaining useful life.

## Equipment health assessment and maintenance dashboard

The independent assessor combines the three synchronized trend results for each observation window. The default pump policy assigns temperature, vibration and flow weights of 25%, 45% and 30%, respectively. The index ranges from 0 to 100. A watch state applies a partial penalty and a confirmed trend alert applies the full point weight. Composite severity depends on the point states and the configured alert count threshold. When required evidence is missing or insufficient, the assessment retains available point evidence and leaves the index unavailable.

After generating the seed-42 dataset above, run the complete history pipeline in a single command:

```bash
cloud/.venv/bin/python demo/maintenance_lab.py \
  --dataset analytics/data/pump-42.jsonl \
  --profile analytics/profiles/pump-synthetic.json \
  --trend-profile analytics/profiles/pump-trend.json \
  --health-profile analytics/profiles/pump-health.json \
  --output-dir analytics/data/health-lab-42
```

Use a new output directory. The pipeline produces four databases (`raw.sqlite3`, `clean.sqlite3`, `trends.sqlite3` and `health.sqlite3`). For the default scenario, the assessment produces **97 equipment health windows with 291 point-level evidence records**. The seed-42 health index is 100 at 04:00 UTC, 72 (watch) at 05:10, 18 (high risk) at 06:00 and 0 (high risk) at 06:10.

Launch the read-only maintenance dashboard from the repository root:

```bash
cloud/.venv/bin/python -m analytics.dashboard \
  --health-db analytics/data/health-lab-42/health.sqlite3 \
  --clean-db analytics/data/health-lab-42/clean.sqlite3
```

Open the printed address (default [http://127.0.0.1:18160/](http://127.0.0.1:18160/)). Select a health window or warning transition to inspect the corresponding point means, slopes, coverage and explanations. View historical health and sensor curves, cleaning diagnostics and sampling gaps. Switch between English and Chinese. The dashboard reads a snapshot of the completed assessment and can run with the cloud and simulators stopped. Stop it with Ctrl+C. See [the analytics documentation](analytics/README.md) for independent per-stage commands and run selection.

The example index and warning thresholds are calibrated for synthetic data. Estimation of real failure probabilities and remaining useful life requires labeled operating data.

## Pump anomaly benchmark

Open [Compare anomaly detectors](http://127.0.0.1:18160/comparison) from the maintenance dashboard after starting Compose. To view the published results on their own, run the following from the repository root with Python 3.11+ and open [the standalone comparison](http://127.0.0.1:18161/).

```bash
python3 -m analytics.dashboard --comparison analytics/benchmarks/pump-v1.json --port 18161
```

The experiment uses 20 paired seeds for each of four six-hour scenarios. The chart shows the first seed. The table covers all 20 runs. The following equipment metrics pool the normal, gradual and sudden scenarios, totaling 21,600 evaluation minutes. A new alarm must start inside a fault interval to count as an event detection.

| Detector | Minute F1 | False positive rate | Gradual events detected | Sudden events detected |
| --- | ---: | ---: | ---: | ---: |
| Fixed limits | 83.84% | 0.25% | 20/20 | 58/60 |
| 12-minute moving mean | 83.42% | 2.68% | 20/20 | 37/60 |
| Isolation Forest | 80.52% | 0.36% | 20/20 | 24/60 |

The moving mean covered the most minutes of gradual degradation (78.57% recall). Fixed limits detected more short faults. In the separate communication experiment, three consecutive missed readings detected all 20 sustained outages with a two-minute delay from the first miss and no false starts. These results characterize synthetic injections. Field validation is still needed.

See the [experiment design and reproduction steps](analytics/README.md#pump-comparison) and [machine-readable results](analytics/benchmarks/pump-v1.json). The benchmark runs offline and cannot issue control commands.

## Concurrent ingestion benchmark

The benchmark launches a fresh, isolated cloud for each concurrency level, uploads one sample per authenticated HTTP request from each virtual node, and verifies all responses against the durable SQLite records and authorized paginated history. Its JSON report contains aggregate metrics and no credentials.

```bash
cloud/.venv/bin/python demo/benchmark.py \
  --nodes 1 8 32 64 --samples-per-node 150 --page-size 50
```

### Measured before-and-after results

| Concurrent nodes | Total samples | Throughput before (samples/s) | Throughput after (samples/s) | P95 before (ms) | P95 after (ms) |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 150 | 17.8 | 19.1 | 60 | 56 |
| 8 | 1,200 | 115.2 | 148.7 | 112 | 60 |
| 32 | 4,800 | 152.5 | 354.2 | 880 | 112 |
| 64 | 9,600 | 159.9 | 440.6 | 1,460 | 172 |

At 64 concurrent nodes, acknowledged ingestion throughput rose to **2.75× the baseline** and P95 request latency fell **88.2%**. Both runs verified all 15,750 samples via persisted-record and paginated-history checks, with no missing records, duplicates or acknowledgement mismatches. In a separate 32-node, 1,920-sample profiling experiment, the writer reduced telemetry transactions from 1,920 to 212, averaging 9.06 records per group.

Both ingestion routes share an in-process FIFO queue bounded to 256 pending requests. A dedicated writer owns the SQLite connection, collects up to 32 readings with a 2 ms coalescing wait, uses per-reading savepoints and returns successful responses after the group commits. Temporary storage unavailability and queue saturation produce HTTP 503. The benchmark measures a single upload attempt per sample. It excludes edge buffering and retries.

Measurements were taken on a single WSL host with 16 logical CPUs, one Uvicorn server thread, SQLite WAL, loopback HTTP/1.1 and one outstanding request per virtual node. The results characterize this local workload and environment; performance under production networking, mixed workloads or multi-host deployments needs separate testing.

- [Baseline report](demo/benchmark-results/baseline.json) and [optimized report](demo/benchmark-results/optimized.json)
- [Baseline write profile](demo/benchmark-results/profile-baseline.json) and [group-commit profile](demo/benchmark-results/profile-optimized.json)

## Source layout

| Directory | Responsibility |
| --- | --- |
| `cloud/app` | REST API, WebSocket streaming, authorization, group-commit persistence, alarms and commands |
| `cloud/bridge` | Optional BlueBird protocol adapter |
| `cloud/edge_outbox.py` | Edge-side SQLite queue, ordered delivery and receipt validation |
| `apps/monitor` | Bilingual monitoring and management pages |
| `apps/maintenance` | Bilingual equipment health and maintenance analytics dashboard |
| `sdk` | Python and TypeScript consumer SDKs and interoperability tests |
| `simulator` | Pump and bicycle gateways, ESP32-C3 firmware and serial gateway |
| `analytics` | Synthetic data, archive, cleaning, trend analysis and equipment health assessment |
| `consumers` | Independent alarm consumer |
| `demo` | Local launchers, ingestion benchmarks, benchmark reports, deployment smoke test and integration tests |
| `deployment` | Persistent container initialization, node provisioning and service launchers |
| `Dockerfile`, `compose.yaml` | Multi-stage runtime image and Compose services, networks and named volumes |
| `.github/workflows` | Standalone code/SDK tests and end-to-end Docker deployment verification |

## Verification

Install developer dependencies and build the browser SDK, then run the suite:

```bash
cloud/.venv/bin/python -m pip install -r cloud/requirements-dev.txt
npm --prefix sdk/typescript ci
npm --prefix sdk/typescript test
PYTHONPATH=.:cloud:sdk/python/src cloud/.venv/bin/python -m pytest -q -rs \
  cloud/tests sdk/python/tests sdk/tests simulator/tests demo/tests analytics/tests
```

GitHub Actions runs the same standalone tests. The BlueBird bridge and command worker tests require a separately authorized BlueBird SDK and are skipped when it is unavailable. The simulator, cloud, SDK interoperability and data pipeline tests use isolated resources.

With Docker Engine, Compose v2 and Node.js 22.12+, run the real deployment smoke test:

```bash
node demo/verify_deployment.cjs
```

The test uses its own randomly named Compose project, temporary ports and generated credentials. It builds the image, checks both edge gateways, browser login and authorization, WebSocket telemetry, device readback, alarm recovery and the maintenance report. It then recreates the containers, verifies persisted state and resumed live data, and removes only its test resources. The separate **Docker deployment** GitHub Actions workflow runs this check on pushes and pull requests.

## Protocol and project status

- [Version 1.0 protocol specification](docs/protocol-v1.md)
- [Python and TypeScript SDK usage](sdk/README.md)
- [Demo configuration and scenarios](demo/README.md)
- [Data archive, cleaning, maintenance analytics and dashboard](analytics/README.md)
- [Container deployment and persistence](docs/deployment.md)

The versioned edge-cloud protocol supports independent edge implementations. An optional adapter integrates with the separately supplied BlueBird edge runtime and SDK. This repository contains the independently developed cloud platform, adapter, SDKs, simulators and analytics code.

The Compose deployment has passed the automated end-to-end smoke test, including a fresh image build, authorization, live telemetry, simulated pump writes and readback, alarm lifecycle, and container recreation with persistent data and identities. Version **v1.0.0** is the first stable local prototype milestone. See the [changelog](CHANGELOG.md) and [releases](https://github.com/zhao2132/edge-cloud-platform/releases) for the version history. The current maintenance assessment is based on synthetic data and rule-based evidence, not a validated failure forecasting model. Live multi-site deployment, production security hardening and validation using real operating/failure data are future work.
