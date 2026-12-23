# RacePulse

RacePulse is a historical Formula 1 race engineering command centre. Seek or play a race, follow a driver on the circuit, compare sector times and tyre age, and inspect the measurements and assumptions behind a strategy assessment.

## Start the dashboard

The bundled Bahrain demonstration runs offline. Its circuit schematic, timings, telemetry and model training data are synthetic. Driver names identify the demonstration roster.

### Docker Compose

```sh
docker compose up --build -d --wait
```

| Service | Local address |
| --- | --- |
| RacePulse dashboard | [localhost:8501](http://localhost:8501) |
| Interactive API reference | [localhost:8000/docs](http://localhost:8000/docs) |
| Prefect | [localhost:4200](http://localhost:4200) |
| MLflow | [localhost:5000](http://localhost:5000) |

Compose publishes web interfaces on loopback. PostgreSQL and Redis stay on the internal network. The archive, model bundle and orchestration state use separate named volumes. Use `docker compose logs -f api dashboard` to inspect startup and `docker compose down` to stop the stack while retaining its volumes.

### Python

Python 3.11–3.13 is supported by the project metadata. The container and CI use 3.12. Create and activate a virtual environment, then run these commands from the repository root.

```sh
python -m venv .venv
python -m pip install -e ".[pipeline,dev]"
python -m streamlit run dashboard/app.py
```

Activate with `.venv\Scripts\Activate.ps1` in PowerShell or `source .venv/bin/activate` on Bash before installing. For the offline viewer alone, install with `python -m pip install -e .`. Run `python -m uvicorn racepulse.api:app` in a separate terminal to expose the API locally. Set `RACEPULSE_API_URL=http://127.0.0.1:8000` before launching Streamlit to use that service. Without this variable the dashboard calls the same Python service in-process.

## Archive a race

```sh
docker compose exec api racepulse ingest 2024 1 --coordinates 26.0325 50.5106
docker compose exec api racepulse ingest 2024 2
docker compose exec api racepulse ingest 2024 3
```

Omit the `docker compose exec api` prefix to run in a local virtual environment. Use a FastF1 event name or round number. FastF1 retrieves lap and sector timing, tyre history, track status, weather, pit transitions and sampled car channels. OpenF1 supplies timestamped positions and intervals on matched races from 2023 onward. If FastF1 timing is unavailable, RacePulse can import the OpenF1 archive directly. Use `--openf1-only` to choose that adapter or `--openf1-key` to request a specific session. RacePulse checks the year, race type, country and clock before matching it. If on-track weather is absent and coordinates are provided, Open-Meteo can supply labeled retrospective weather context. [FastF1 source and reference](https://github.com/theOehrly/Fast-F1) · [OpenF1 API](https://openf1.org/) · [Open-Meteo Historical Weather API](https://open-meteo.com/en/docs/historical-weather-api)

Use `--no-telemetry` for a smaller timing import. With FastF1 this estimates the session origin from the schedule and race-start offset, so enrichment from other providers is skipped. Direct OpenF1 imports retain the provider's UTC clock. The dashboard tolerates unavailable sectors, GPS, gaps, weather and other optional channels. Local ingestion with a standalone Prefect instance can use a writable `PREFECT_HOME`.

```sh
docker compose exec api racepulse backfill 2024
docker compose --profile scheduled up -d
```

The Prefect scheduler profile serves a weekly backfill on Mondays at 06:00 UTC. Configure its season with `RACEPULSE_SEASON` in `.env`. A backfill processes completed races that are absent from the archive. Use explicit ingestion to refresh an existing race. Each refresh atomically replaces the session and events, gives the archive a new revision, and bypasses Redis entries from the old revision. Live functionality is disabled. The ingest command accepts completed archival sessions.

## Train and evaluate

```sh
docker compose exec api racepulse train 2024-round-01 2024-round-02 2024-round-03
docker compose exec api racepulse train --demo
```

- **Forecast.** LightGBM estimates the next eligible, consecutive same-stint lap time relative to prior clean pace. Features use only completed laps and weather available at the cursor. A rolling same-stint median provides the fallback. The next lap forecast assumes a continuing stint under comparable conditions.
- **Validation.** Entire races are sorted by date. Earlier races train the estimators, the penultimate race calibrates the prediction range and anomaly threshold, and the newest race is held out. Reports include MAE, RMSE, median-baseline errors, prediction interval width and empirical holdout coverage. The 90% calibration target is an empirical target, and adjacent laps are correlated. Generalization to new circuits, seasons or conditions requires validation on representative races.
- **Anomalies.** Isolation Forest flags uncommon combinations of pace changes and sampled telemetry. Pit-affected and non-green laps are excluded from scoring. Outlier alerts request engineering review of context. For labeled evaluation, pass `--labels labels.csv` with headers `session_id,driver,lap,is_anomaly` and binary labels. Precision, recall and F1 use only labeled holdout laps. Average precision requires examples of both classes.
- **Tyres and strategy.** A recent clean same-stint slope estimates observed pace deterioration. Traffic, fuel burn and track evolution can influence the slope. The scenario compares accumulated trend loss with an operator-set pit-loss assumption. Available evidence, conditions, assumptions and the one-lap prediction range are shown in the dashboard. The strategy output is an aid for review.
- **Model versions.** Set `MLFLOW_TRACKING_URI` to record the split, features, metrics and registered estimators. Training writes an atomic local inference bundle. For a real race the service uses that bundle only if its source matches and calibration ended before the race. Use locally trusted artifacts with compatible Python and package versions. [MLflow model tracking](https://mlflow.org/docs/latest/api_reference/python_api/mlflow.sklearn.html)

In one OpenF1 validation run, RacePulse trained on the 2024 Bahrain GP, calibrated on the Saudi Arabian GP, and evaluated on 206 eligible laps at the Australian GP. To reproduce the source split, import all three races with `--openf1-only` and then run the training command above.

| Holdout result | LightGBM | Recent pace baseline |
| --- | ---: | ---: |
| MAE | 0.441 s | 0.849 s |
| RMSE | 0.551 s | 2.303 s |

The prediction range averaged 3.179 s wide and covered all 206 eligible holdout laps in that run. The archive had no anomaly labels for scoring.

## Replay and API

Every record has an observation time measured in seconds from the session's UTC origin. The engine indexes each stream by observation time. Seeking backward restores the same point-in-time view. It exposes completed laps at their end timestamps, pit duration after exit, and only the latest weather, track status and position samples already available at the cursor. Stale coordinates and intervals expire. FastF1 circuit outlines derived from a completed lap become available when that lap closes. Archived providers may revise data or omit original publication latency, so replay uses the recorded observation times.

| Route | Purpose |
| --- | --- |
| `GET /healthz`, `GET /readyz` | Process and archive checks |
| `GET /v1/sessions` | Session catalog |
| `GET /v1/sessions/{id}` | Session metadata, UTC origin and drivers |
| `GET /v1/sessions/{id}/snapshot?t=1800` | Current order, track flag, weather, map and completed pits |
| `GET /v1/sessions/{id}/drivers/{code}/engineering?t=1800` | Driver laps, telemetry, prediction, strategy and alerts |

```sh
curl "http://127.0.0.1:8000/v1/sessions/demo-bahrain-2025/drivers/NOR/engineering?t=1800&pit_loss=21&horizon=8"
```

Engineering also accepts `pace_threshold`, `tyre_threshold`, `anomaly_enabled` and `degradation_threshold`. The generated OpenAPI spec is available at `/openapi.json`. Out-of-range cursors return 422, and unknown sessions or drivers return 404. Strategy parameters and source-specific missing values are included as typed fields in the response.

## Configuration and verification

| Variable | Purpose |
| --- | --- |
| `RACEPULSE_DATA_DIR` | FastF1 disk cache and local JSON archive, default `data` |
| `RACEPULSE_MODEL_PATH` | Active bundle file, default `artifacts/model.joblib` |
| `DATABASE_URL` | PostgreSQL connection URI. File storage is used when this is unset |
| `REDIS_URL` | Optional cache for frequently requested snapshots |
| `RACEPULSE_API_URL` | Dashboard's FastAPI base URL |
| `PREFECT_API_URL` | Prefect server used by flows and the scheduler |
| `MLFLOW_TRACKING_URI` | MLflow tracking and model registry endpoint |

```sh
python -m ruff check .
python -m ruff format --check .
python -m pytest -q
docker compose config --quiet
python tests/browser_smoke.py --slow
```

The browser check expects Chrome and a running dashboard. It exercises seeking, playback and all four workspaces at desktop and mobile widths, with captures and layout-shift observations written under `artifacts/browser`. CI runs automated replay causality, data validation, provider, training and API checks. Export `RACEPULSE_TEST_DATABASE_URL` and `RACEPULSE_TEST_REDIS_URL` pointing at disposable test services to exercise archive transactions, invalidation and cache behavior.

Compose is configured for a private, single-host deployment. Before shared deployment, configure authentication and TLS at the ingress, isolate service credentials and model artifacts, and configure persistent backups and retention. PostgreSQL is the archive of record. Redis is disposable. Use the respective source terms when ingesting or redistributing data. RacePulse is an independent project.
