"""Standalone historical OpenF1 import for races without FastF1 lap timing."""

import logging
import re
from datetime import UTC, datetime, timedelta
from time import sleep

import httpx

from racepulse.domain import (
    Driver,
    Flag,
    Lap,
    Pit,
    Position,
    Session,
    SessionData,
    Telemetry,
    Weather,
)
from racepulse.providers import (
    COMPOUNDS,
    OPENF1,
    ArchiveUnavailable,
    at,
    enrich_openf1,
    get_json,
    numeric,
    positive,
    truth,
    utc_timestamp,
    whole,
)
from racepulse.replay import Timeline

log = logging.getLogger(__name__)
SOURCE = "OpenF1"


def flags_at(rows, origin):
    parsed = [(t, row) for row in rows if (t := at(row.get("date"), origin)) is not None]
    flags = []
    state = None
    neutral = None
    ending = False
    yellow = set()
    for t, row in sorted(parsed, key=lambda item: item[0]):
        if t < 0 or neutral == "Chequered":
            continue
        flag = str(row.get("flag") or "").upper()
        message = str(row.get("message") or "").upper()
        sector = row.get("sector")
        if "SAFETY CAR" in message and row.get("category") == "SafetyCar":
            if "DEPLOYED" in message:
                neutral = "Virtual safety car" if "VIRTUAL" in message else "Safety car"
                ending = False
            elif "ENDING" in message or "IN THIS LAP" in message:
                ending = True
        elif flag in {"YELLOW", "DOUBLE YELLOW"}:
            yellow.add(sector)
        elif flag in {"GREEN", "CLEAR"} and row.get("scope") == "Sector":
            yellow.discard(sector)
        elif flag == "CLEAR" and row.get("scope") == "Track":
            yellow.clear()
            if ending and neutral in {"Safety car", "Virtual safety car"}:
                neutral = None
                ending = False
            if neutral is None:
                state = "Green"
        elif flag == "GREEN" and row.get("scope") != "Driver":
            neutral = None
            ending = False
            if row.get("scope") == "Track":
                yellow.clear()
            state = "Green"
        elif flag == "RED":
            neutral = "Red"
        elif flag == "CHEQUERED":
            neutral = "Chequered"
        status = neutral or ("Yellow" if yellow else state)
        if status and (not flags or flags[-1].status != status):
            flags.append(Flag(t=t, source=SOURCE, status=status))
    return flags


def driver_list(rows):
    drivers = []
    for row in rows:
        code = str(row.get("name_acronym", ""))
        number = whole(row.get("driver_number"), 1)
        if number is None or not re.fullmatch(r"[A-Z0-9]{2,4}", code):
            continue
        color = str(row.get("team_colour", ""))
        color = color if re.fullmatch(r"[0-9a-fA-F]{6}", color) else "aab3c4"
        drivers.append(
            Driver(
                code=code,
                number=number,
                name=row.get("full_name") or code,
                team=row.get("team_name") or "Unknown",
                color=f"#{color}",
            )
        )
    return drivers


def import_laps(rows, codes, origin, flags, stints, pit_entries):
    timeline = Timeline(flags)
    for row in rows:
        driver = row.get("driver_number")
        code = codes.get(driver)
        number = whole(row.get("lap_number"), 1)
        total = positive(row.get("lap_duration"))
        start = at(row.get("date_start"), origin)
        if code is None or number is None or start is None or total is None or start < 0:
            continue
        exit_time = start + total
        current_stint = next(
            (stint for stint in stints.get(driver, []) if stint["lap_start"] <= number), {}
        )
        compound = current_stint.get("compound")
        initial_age = whole(current_stint.get("tyre_age_at_start"))
        start_flag = timeline.last(start)
        end_flag = timeline.last(exit_time)
        pitted = bool(
            truth(row.get("is_pit_out_lap"))
            or any(
                pit.get("lap_number") == number and start <= when <= exit_time
                for when, pit in pit_entries.get(driver, [])
            )
        )
        yield Lap(
            t=exit_time,
            source=SOURCE,
            driver=code,
            number=number,
            seconds=total,
            sectors=tuple(positive(row.get(f"duration_sector_{index}")) for index in (1, 2, 3)),
            compound=compound if compound in COMPOUNDS else "UNKNOWN",
            tyre_age=initial_age + number - current_stint["lap_start"] + 1
            if initial_age is not None
            else None,
            stint=whole(current_stint.get("stint_number"), 1),
            pitted=pitted,
            clean=bool(
                not pitted
                and number > 1
                and start_flag
                and start_flag.status == "Green"
                and end_flag is start_flag
            ),
        )


def raw_stream(rows, origin, duration):
    seen = set()
    for row in sorted(rows, key=lambda item: item.get("date") or ""):
        t = at(row.get("date"), origin)
        if t is not None and 0 <= t <= duration and int(t) not in seen:
            seen.add(int(t))
            yield t, row


def circuit_outline(laps, coordinates):
    for lap in sorted(laps, key=lambda item: item.t):
        if not lap.clean:
            continue
        points = [
            (p.x, p.y)
            for p in coordinates.get(lap.driver, [])
            if lap.t - lap.seconds <= p.t <= lap.t
        ]
        if len(points) >= 50:
            return [*points, points[0]], lap.t
    return [], 0


def openf1_race(year, round_number, name, country, scheduled, session_key, with_telemetry, client):
    if year < 2023:
        raise ArchiveUnavailable("OpenF1 historical timing begins in 2023")
    query = {"session_key": session_key} if session_key else {"year": year, "session_name": "Race"}
    matches = [
        row
        for row in get_json(client, f"{OPENF1}/sessions", query)
        if row.get("year") == year
        and row.get("session_name") == "Race"
        and str(row.get("country_name", "")).casefold() == country.casefold()
        and (offset := at(row.get("date_start"), scheduled)) is not None
        and abs(offset) <= 5400
        and not row.get("is_cancelled")
    ]
    if len(matches) != 1:
        raise ArchiveUnavailable("OpenF1 did not return an unambiguous race archive")
    race = matches[0]
    key = race["session_key"]
    origin = datetime.fromisoformat(race["date_start"]).astimezone(UTC)
    archived = datetime.fromisoformat(race["date_end"]).astimezone(UTC)
    if archived + timedelta(minutes=30) > datetime.now(UTC):
        raise ArchiveUnavailable("OpenF1 session is outside its public historical window")

    def channel(endpoint, *, driver=None, required=False):
        params = {"session_key": key}
        if driver is not None:
            params["driver_number"] = driver
        # OpenF1 limits anonymous clients to three requests per second.
        sleep(0.38)
        try:
            return get_json(client, f"{OPENF1}/{endpoint}", params)
        except httpx.HTTPError as exc:
            if required:
                raise ArchiveUnavailable(f"OpenF1 {endpoint} unavailable: {exc}") from exc
            log.warning("OpenF1 %s unavailable for %s: %s", endpoint, driver or key, exc)
            return []

    drivers = driver_list(channel("drivers", required=True))
    codes = {driver.number: driver.code for driver in drivers}
    flags = flags_at(channel("race_control"), origin)
    stints = {}
    for row in sorted(channel("stints"), key=lambda item: item.get("lap_start") or 0, reverse=True):
        if whole(row.get("lap_start"), 1):
            stints.setdefault(row["driver_number"], []).append(row)
    pit_entries, pits = {}, []
    for row in channel("pit"):
        t = at(row.get("date"), origin)
        driver = row.get("driver_number")
        if t is None or t < 0 or driver not in codes:
            continue
        pit_entries.setdefault(driver, []).append((t, row))
        lane = positive(row.get("lane_duration")) or positive(row.get("pit_duration"))
        lap = whole(row.get("lap_number"), 1)
        if lane and lap:
            pits.append(Pit(t=t + lane, source=SOURCE, driver=codes[driver], lap=lap, seconds=lane))
    laps = {
        (lap.driver, lap.number): lap
        for lap in import_laps(
            channel("laps", required=True),
            codes,
            origin,
            flags,
            stints,
            pit_entries,
        )
    }
    if not laps:
        raise ArchiveUnavailable("OpenF1 did not provide completed laps for this race")
    duration = max(lap.t for lap in laps.values())
    weather = [
        Weather(
            t=t,
            source=SOURCE,
            air=numeric(row.get("air_temperature")),
            track=numeric(row.get("track_temperature")),
            humidity=numeric(row.get("humidity")),
            wind=numeric(row.get("wind_speed")),
            rain=truth(row.get("rainfall")),
        )
        for t, row in raw_stream(channel("weather"), origin, duration)
    ]
    coords, telemetry = {}, []
    if with_telemetry:
        for number, code in codes.items():
            coords[code] = [
                Position(t=t, source=SOURCE, driver=code, x=x, y=y)
                for t, row in raw_stream(channel("location", driver=number), origin, duration)
                if (x := numeric(row.get("x"))) is not None
                and (y := numeric(row.get("y"))) is not None
            ]
            for t, row in raw_stream(channel("car_data", driver=number), origin, duration):
                throttle = whole(row.get("throttle"))
                brake = numeric(row.get("brake"))
                telemetry.append(
                    Telemetry(
                        t=t,
                        source=SOURCE,
                        driver=code,
                        speed=whole(row.get("speed")),
                        throttle=throttle if throttle is not None and throttle <= 100 else None,
                        brake=brake > 0 if brake is not None else None,
                        rpm=whole(row.get("rpm")),
                        gear=whole(row.get("n_gear")),
                    )
                )
    outline, outline_at = circuit_outline(laps.values(), coords)
    data = SessionData(
        session=Session(
            id=f"{year}-round-{round_number:02d}",
            year=year,
            round=round_number,
            name=name,
            circuit=race.get("circuit_short_name") or race.get("location") or country,
            country=country,
            starts_at=origin,
            duration=duration,
            source=SOURCE,
            drivers=drivers,
        ),
        laps=list(laps.values()),
        telemetry=telemetry,
        weather=weather,
        positions=[point for points in coords.values() for point in points],
        pits=[pit for pit in pits if pit.t <= duration],
        flags=[flag for flag in flags if flag.t <= duration],
        outline=outline,
        outline_available_at=outline_at,
    )
    return enrich_openf1(data, client, key)


def import_race(request, event):
    import fastf1

    schedule = fastf1.get_session(request.year, event, "R").event
    scheduled = utc_timestamp(schedule.get_session_date("R", utc=True))
    with httpx.Client(timeout=30, transport=httpx.HTTPTransport(retries=2)) as client:
        return openf1_race(
            request.year,
            int(schedule["RoundNumber"]),
            schedule["EventName"],
            schedule["Country"],
            scheduled,
            request.openf1_key,
            request.telemetry,
            client,
        )
