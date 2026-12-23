"""Retryable ingestion tasks and a deployment for periodic historical backfills."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx
from prefect import flow, get_run_logger, task

from racepulse.config import Settings
from racepulse.domain import SessionData
from racepulse.openf1 import import_race
from racepulse.providers import (
    ArchiveUnavailable,
    enrich_meteo,
    enrich_openf1,
    fastf1_race,
    utc_timestamp,
)
from racepulse.storage import Postgres, repository

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class RaceRequest:
    year: int
    event: str
    telemetry: bool = True
    openf1_key: int | None = None
    coordinates: tuple[float, float] | None = None
    openf1: bool = True
    openf1_only: bool = False


@task(retries=2, retry_delay_seconds=[5, 20], persist_result=False)
def extract(request: RaceRequest) -> SessionData:
    event = int(request.event) if request.event.isdecimal() else request.event
    settings = Settings()
    if request.openf1_only:
        return import_race(request, event)
    try:
        return fastf1_race(request.year, event, settings.data_dir / "fastf1", request.telemetry)
    except ArchiveUnavailable:
        if not request.openf1 or request.year < 2023:
            raise
        get_run_logger().warning("FastF1 timing unavailable. Trying the OpenF1 archive.")
        return import_race(request, event)


@task(persist_result=False)
def enrich(data: SessionData, request: RaceRequest) -> SessionData:
    with httpx.Client(timeout=25, transport=httpx.HTTPTransport(retries=2)) as client:
        if data.session.source == "FastF1":
            try:
                data = enrich_openf1(data, client, request.openf1_key, request.openf1)
            except (httpx.HTTPError, TypeError, ValueError, KeyError) as exc:
                if request.openf1_key is not None:
                    raise
                log.warning("OpenF1 enrichment skipped: %s", exc)
        if request.coordinates:
            try:
                data = enrich_meteo(data, client, *request.coordinates)
            except (httpx.HTTPError, TypeError, ValueError, KeyError) as exc:
                log.warning("Open-Meteo enrichment skipped: %s", exc)
    return data


@task(retries=2, retry_delay_seconds=[2, 8], persist_result=False)
def load(data: SessionData) -> str:
    archive = repository(Settings())
    try:
        if isinstance(archive, Postgres):
            archive.initialize()
        archive.put(data)
    finally:
        if isinstance(archive, Postgres):
            archive.pool.close()
    get_run_logger().info(
        "Archived %s with %d laps and %d samples",
        data.session.id,
        len(data.laps),
        len(data.telemetry),
    )
    return data.session.id


@flow(name="racepulse-ingest", persist_result=False, log_prints=True)
def ingest(request: RaceRequest) -> str:
    return load(enrich(extract(request), request))


@flow(name="racepulse-season-backfill", persist_result=False)
def backfill(year: int, telemetry: bool = True) -> list[str]:
    from datetime import timedelta

    import fastf1

    archive = repository(Settings())
    try:
        if isinstance(archive, Postgres):
            archive.initialize()
        archived = {session.id for session in archive.list()}
    finally:
        if isinstance(archive, Postgres):
            archive.pool.close()
    schedule = fastf1.get_event_schedule(year, include_testing=False)
    completed = []
    errors = []
    for _, event in schedule.iterrows():
        number = int(event["RoundNumber"])
        session_id = f"{year}-round-{number:02d}"
        cutoff = utc_timestamp(event.get_session_date("R", utc=True)) + timedelta(hours=6)
        if cutoff <= datetime.now(UTC) and session_id not in archived:
            try:
                completed.append(ingest(RaceRequest(year, str(number), telemetry=telemetry)))
            except Exception:  # noqa: BLE001 - continue independent races, then fail the backfill
                get_run_logger().exception("Could not ingest %s", session_id)
                errors.append(session_id)
    if errors:
        raise RuntimeError(f"Backfill incomplete for {', '.join(errors)}")
    return completed
