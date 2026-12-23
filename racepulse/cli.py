"""Command-line ingestion, scheduling, and model training."""

import argparse
import json
import logging
import os
import sys
from io import TextIOWrapper
from pathlib import Path

from racepulse.config import Settings
from racepulse.providers import ArchiveUnavailable


def main() -> None:
    parser = argparse.ArgumentParser(prog="racepulse", description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    ingest = subs.add_parser("ingest", help="Archive a completed race")
    ingest.add_argument("year", type=int)
    ingest.add_argument("event", help="Round number or FastF1 event name")
    ingest.add_argument("--no-telemetry", action="store_true")
    ingest.add_argument("--openf1-key", type=int)
    ingest.add_argument("--skip-openf1", action="store_true")
    ingest.add_argument("--openf1-only", action="store_true")
    ingest.add_argument("--coordinates", type=float, nargs=2, metavar=("LAT", "LON"))
    backfill = subs.add_parser("backfill", help="Ingest completed races missing from a season")
    backfill.add_argument("year", type=int)
    backfill.add_argument("--no-telemetry", action="store_true")
    schedule = subs.add_parser("schedule", help="Serve a Prefect backfill deployment")
    schedule.add_argument("year", type=int)
    schedule.add_argument("--cron", default="0 6 * * 1")
    schedule.add_argument("--no-telemetry", action="store_true")
    train = subs.add_parser(
        "train", help="Train, calibrate and evaluate against chronological race splits"
    )
    train.add_argument("sessions", nargs="*")
    train.add_argument("--demo", action="store_true")
    train.add_argument("--labels", type=Path)
    options = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = Settings()
    try:
        if options.command == "train":
            if bool(options.sessions) == options.demo:
                parser.error("Select archived race IDs or --demo")
            train_models(options, settings)
            return
        if home := os.getenv("PREFECT_HOME"):
            Path(home).mkdir(parents=True, exist_ok=True)
        from racepulse.pipeline import RaceRequest
        from racepulse.pipeline import backfill as run_backfill
        from racepulse.pipeline import ingest as run_ingest

        if options.command == "ingest":
            if (options.openf1_key is not None or options.openf1_only) and options.skip_openf1:
                parser.error("--skip-openf1 excludes --openf1-key and --openf1-only")
            coords = tuple(options.coordinates) if options.coordinates else None
            if coords and not (-90 <= coords[0] <= 90 and -180 <= coords[1] <= 180):
                parser.error("Coordinates must be valid latitude and longitude")
            request = RaceRequest(
                options.year,
                options.event,
                not options.no_telemetry,
                options.openf1_key,
                coords,
                not options.skip_openf1,
                options.openf1_only,
            )
            print(run_ingest(request))
        elif options.command == "backfill":
            print(run_backfill(options.year, telemetry=not options.no_telemetry))
        else:
            run_backfill.serve(
                name=f"historical-{options.year}",
                cron=options.cron,
                parameters={"year": options.year, "telemetry": not options.no_telemetry},
                global_limit=1,
            )
    except (ArchiveUnavailable, KeyError, ValueError) as exc:
        parser.exit(2, f"racepulse: {exc}\n")


def train_models(options, settings):
    from racepulse.demo import sample
    from racepulse.models import fit, load_labels, save, track
    from racepulse.storage import Postgres, repository

    if options.demo:
        sessions = [sample(number) for number in range(1, 5)]
    else:
        archive = repository(settings)
        try:
            sessions = [archive.read(identifier)[0] for identifier in options.sessions]
        finally:
            if isinstance(archive, Postgres):
                archive.pool.close()
    sessions.sort(key=lambda data: data.session.starts_at)
    bundle = fit(sessions, load_labels(options.labels))
    if settings.tracking_uri:
        if isinstance(sys.stdout, TextIOWrapper):
            sys.stdout.reconfigure(errors="backslashreplace")
        track(bundle, settings.tracking_uri, [data.session.id for data in sessions])
    path = (
        settings.model_path.with_name("demo-model.joblib") if options.demo else settings.model_path
    )
    save(bundle, path)
    print(json.dumps({"model": str(path), **bundle.metrics}, indent=2))


if __name__ == "__main__":
    main()
