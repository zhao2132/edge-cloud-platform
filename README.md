# Edge Cloud Platform

[English](README.md) | [简体中文](README.zh-CN.md)

A protocol-driven industrial IoT platform built with FastAPI and SQLite that connects diverse edge devices through a common cloud API, supports authorized device control, and provides a reproducible data pipeline for maintenance analytics.

**Python · FastAPI · SQLite · WebSocket · TypeScript · JavaScript**

## Architecture

```mermaid
flowchart LR
    I["Industrial pump simulator"] <-->|"v1 telemetry / commands"| C["FastAPI cloud"]
    B["Bicycle gateway simulator"] -->|"v1 telemetry"| C
    E["BlueBird edge runtime"] <-->|"Optional SDK adapter"| C
    C <--> S[("SQLite")]
    C <-->|"REST / WebSocket"| M["Bilingual monitor and management"]
    C <-->|"Python / TypeScript SDK"| X["External consumers"]
    C -->|"Paged telemetry history"| A["Independent archive"]
    A --> D["Data cleaning"]
    D --> F[("Clean samples and diagnostics")]
    F --> T["Independent trend analysis"]
    T --> R[("Trend evidence and alerts")]
```

## Implemented capabilities

- **Device integration:** registered node identities, authenticated telemetry ingestion, heartbeat-based availability, a versioned protocol, and independent industrial and bicycle gateways.
- **Device control:** scoped write commands, unique command IDs, durable edge receipts, readback verification, and administrator review of unknown execution outcomes.
- **Consumer access:** live WebSocket subscriptions, history pagination with observation-time filters and stable cursors, Python and TypeScript SDKs, and revocable API keys restricted to nodes and points.
- **Web management:** Chinese/English language switching, live telemetry trends, configurable threshold alarms, role-based accounts, API key administration, and command review.
- **Data engineering:** deterministic synthetic pump telemetry, incremental archiving through the public SDK, configurable cleaning policies, and traceable cleaned samples, quality diagnostics, duplicate detection, and missing intervals.
- **Independent trend analysis:** observation-time sliding windows, historical baselines, configurable directional slope and deviation rules, minimum coverage, consecutive-window confirmation, and persisted, traceable analysis evidence for maintenance investigation. The analyzer reads a cleaning run without requiring a running cloud server.

The pump and bicycle simulators share the cloud protocol and storage while maintaining distinct node identities and units. The platform is a local, working prototype with simulated measurements and control targets.

## Run locally

Requirements: Python 3.11+ (CI uses 3.12), Node.js 22.12+ and npm. The demo uses temporary local databases and generated credentials.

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

To exercise the review workflow, add `--example-unknown` when starting the demo. This creates an intentionally unconfirmed receipt on the isolated simulated pump. An administrator can review its original outcome, record confirmation and a note, and release the point for subsequent commands.

Stop the demo with Ctrl+C. Temporary data and credentials are recreated each time.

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

## Source layout

| Directory | Responsibility |
| --- | --- |
| `cloud/app` | REST API, WebSocket streaming, authorization, persistence, alarms and commands |
| `cloud/bridge` | Optional BlueBird protocol adapter |
| `apps/monitor` | Bilingual monitoring and management pages |
| `sdk` | Python and TypeScript consumer SDKs and interoperability tests |
| `simulator` | Independent pump and bicycle edge implementations |
| `analytics` | Synthetic data, archive, cleaning and independent trend analysis programs |
| `consumers` | Independent alarm consumer |
| `demo` | Local launchers and end-to-end integration tests |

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

## Protocol and project status

- [Version 1.0 protocol specification](docs/protocol-v1.md)
- [Python and TypeScript SDK usage](sdk/README.md)
- [Demo configuration and scenarios](demo/README.md)
- [Data archive, cleaning and trend analysis pipeline](analytics/README.md)

The versioned edge-cloud protocol supports independent edge implementations. An optional adapter integrates with the separately supplied BlueBird edge runtime and SDK. This repository contains the independently developed cloud platform, adapter, SDKs, simulators and analytics code.

Next milestones: interpretable equipment health scoring, an independent bilingual maintenance analytics dashboard, larger concurrent ingestion benchmarks, and deployment packaging. Current maintenance data is synthetic. Failure forecasting and production-scale evaluation are future work.
