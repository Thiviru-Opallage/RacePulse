"""RacePulse Streamlit command centre."""

import logging
from datetime import timedelta
from html import escape
from math import ceil
from pathlib import Path
from time import monotonic

import httpx
import streamlit as st

from dashboard.charts import circuit, pace, telemetry
from racepulse.config import Settings
from racepulse.demo import DEMO_CLOCK
from racepulse.domain import Session, Snapshot
from racepulse.service import AlertSettings, Engineering, Service

st.set_page_config(
    page_title="RacePulse · Replay Command Centre", layout="wide", initial_sidebar_state="collapsed"
)
st.html(Path(__file__).with_name("theme.css"))

CHART_OPTIONS = {"displayModeBar": False, "scrollZoom": False}
VIEWS = ("Overview", "Driver analysis", "Strategy", "Weather & pits")


class ApiClient:
    def __init__(self, url):
        self.client = httpx.Client(base_url=url.rstrip("/"), timeout=45)

    def read(self, endpoint, params=None):
        response = self.client.get(endpoint, params=params)
        response.raise_for_status()
        return response.json()

    def catalog(self):
        return [Session.model_validate(row) for row in self.read("/v1/sessions")]

    def snapshot(self, session_id, t):
        return Snapshot.model_validate(self.read(f"/v1/sessions/{session_id}/snapshot", {"t": t}))

    def engineering(self, session_id, t, driver, config):
        return Engineering.model_validate(
            self.read(
                f"/v1/sessions/{session_id}/drivers/{driver}/engineering",
                {"t": t, **config.model_dump()},
            )
        )


@st.cache_resource(show_spinner=False)
def client():
    settings = Settings()
    return ApiClient(settings.api_url) if settings.api_url else Service(settings)


@st.cache_data(ttl=20, show_spinner=False)
def catalog():
    return client().catalog()


def clock(t):
    hours, remainder = divmod(int(t), 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def lap_time(t):
    if t is None:
        return "—"
    minutes, milliseconds = divmod(round(t * 1000), 60000)
    return f"{minutes}:{milliseconds // 1000:02d}.{milliseconds % 1000:03d}"


def measurement(value, unit="", digits=1):
    return f"{value:.{digits}f}{unit}" if value is not None else "—"


def pill(lap):
    if lap is None:
        return '<span class="rp-dash">—</span>'
    compound = lap.compound
    return (
        f'<span class="rp-tyre {compound.lower()}" title="{compound.title()}">{compound[0]}</span>'
    )


def section(title, detail=""):
    st.html(f'<div class="rp-section"><h2>{escape(title)}</h2><span>{escape(detail)}</span></div>')


def metric(label, value, note, tone=""):
    return (
        f'<div class="rp-metric {tone}"><span>{escape(label)}</span>'
        f"<strong>{escape(value)}</strong><small>{escape(note)}</small></div>"
    )


def order(view, selected):
    rows = []
    for row in view.standings:
        driver = row.driver
        lap = row.last
        if row.laps_down:
            gap = f"+{row.laps_down}L"
        elif row.gap is not None:
            gap = "Leader" if row.position == 1 else f"+{row.gap:.1f}"
        else:
            gap = "—"
        age = lap.tyre_age if lap and lap.tyre_age is not None else "—"
        rows.append(
            f'<tr class="{"is-current" if selected == driver.code else ""}">'
            f"<td>{row.position if row.position is not None else '—'}</td>"
            f'<th scope="row"><span class="rp-team" style="--team:{driver.color}"></span>'
            f'<span title="{escape(driver.name)} · {escape(driver.team)}">{escape(driver.code)}</span></th>'
            f"<td>{gap}</td><td>{lap_time(lap.seconds if lap else None)}</td>"
            f'<td class="rp-tyre-cell">{pill(lap)} {age}</td></tr>'
        )
    st.html(
        '<div class="rp-order" role="region" aria-label="Scrollable race classification" tabindex="0">'
        '<table class="rp-table"><thead><tr><th scope="col">Pos</th><th scope="col">Driver</th>'
        '<th scope="col">Gap (s)</th><th scope="col">Last lap</th><th scope="col">Tyre / age</th>'
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>"
    )


def sector_strip(data):
    latest = data.laps[-1] if data.laps else None
    current = latest.sectors if latest else (None, None, None)
    best = [
        min(
            (row.sectors[i] for row in data.laps if row.clean and row.sectors[i] is not None),
            default=None,
        )
        for i in range(3)
    ]
    st.html(
        '<div class="rp-sectors">'
        + "".join(
            f"<div><span>Sector {i + 1}</span><strong>{measurement(value, ' s', 3)}</strong>"
            f"<small>Best {measurement(personal, ' s', 3)}</small></div>"
            for i, (value, personal) in enumerate(zip(current, best, strict=True))
        )
        + "</div>"
    )


def strategy_panel(data):
    strategy = data.strategy
    section("Strategy assessment", f"{strategy.horizon} lap scenario")
    st.html(
        f'<div class="rp-strategy"><strong>{escape(strategy.action)}</strong>'
        f"<span>Projected loss {measurement(strategy.projected_stay_loss, ' s')} "
        f"· assumed pit loss {measurement(strategy.pit_loss, ' s')}</span></div>"
    )
    for evidence in strategy.evidence:
        st.write(evidence)
    interval = strategy.prediction_interval
    if interval:
        st.caption(f"Next-lap forecast range {lap_time(interval[0])} to {lap_time(interval[1])}.")
    with st.expander("Scenario assumptions"):
        for assumption in strategy.assumptions:
            st.write(assumption)


def alert_panel(data):
    section("Engineering alerts", f"{len(data.alerts)} active")
    if not data.alerts:
        st.html(
            '<div class="rp-alert"><span>Clear</span><div>No active alerts at this time.</div></div>'
        )
    for alert in data.alerts:
        st.html(
            f'<div class="rp-alert"><span>{escape(alert.severity)}</span>'
            f"<div><strong>{escape(alert.title)}</strong><br>{escape(alert.detail)}</div></div>"
        )


def weather_panel(view):
    weather = view.weather
    section("Weather", weather.source if weather else "Awaiting observations")
    if weather:
        rain = "Wet" if weather.rain else "Dry" if weather.rain is not None else "Unknown"
        st.html(
            '<div class="rp-metrics rp-weather">'
            + "".join(
                (
                    metric(
                        "Air", measurement(weather.air, "°C"), f"Observed at {clock(weather.t)}"
                    ),
                    metric("Track", measurement(weather.track, "°C"), rain),
                    metric("Humidity", measurement(weather.humidity, "%", 0), "Relative humidity"),
                    metric("Wind", measurement(weather.wind, " m/s"), "Wind speed"),
                )
            )
            + "</div>"
        )
        if weather.retrospective:
            st.caption(
                "Historical reanalysis used for context. Excluded from live-style decisions."
            )
    else:
        st.info("Weather observations will appear when the replay reaches the first source sample.")


def pits_panel(view):
    section("Pit activity", f"{len(view.pits)} completed visits")
    if not view.pits:
        st.info("Pit visits appear after pit exit has been observed.")
        return
    st.dataframe(
        [
            {
                "Time": clock(pit.t),
                "Driver": pit.driver,
                "Lap": pit.lap,
                "Pit lane (s)": measurement(pit.seconds, digits=3),
                "Source": pit.source,
            }
            for pit in reversed(view.pits)
        ],
        hide_index=True,
        width="stretch",
        height=260,
    )


def overview(view, data, session, driver):
    selected = next(row for row in view.standings if row.driver.code == driver)
    leader = next((row for row in view.standings if row.position == 1), None)
    weather = view.weather
    forecast = data.prediction
    range_text = (
        f"{lap_time(forecast.interval[0])} – {lap_time(forecast.interval[1])}"
        if forecast.interval
        else forecast.method
    )
    st.html(
        '<div class="rp-metrics">'
        + "".join(
            (
                metric(
                    "Completed laps",
                    f"{view.lap:02d}"
                    + (f" / {session.scheduled_laps}" if session.scheduled_laps else ""),
                    view.flag.status if view.flag else "Awaiting track status",
                    "is-accent",
                ),
                metric(
                    "Race leader",
                    leader.driver.code if leader else "—",
                    leader.driver.name if leader else "Awaiting timing",
                ),
                metric(
                    "Track temperature",
                    measurement(weather.track if weather else None, "°C"),
                    f"Air {measurement(weather.air, '°C')}"
                    if weather and weather.air is not None
                    else "Awaiting weather",
                ),
                metric(f"{driver} next lap", lap_time(forecast.seconds), range_text),
            )
        )
        + "</div>"
    )
    left, right = st.columns([1.27, 1], gap="medium")
    with left, st.container(border=True, key="rp_map"):
        section("Circuit position", "Schematic" if session.synthetic else session.circuit)
        st.plotly_chart(circuit(view, driver), config=CHART_OPTIONS, key="map", theme=None)
        label = (
            selected.driver.name if selected.x is not None else "Awaiting selected driver position"
        )
        role = (
            "Synthetic position samples" if session.synthetic else "Last observed position samples"
        )
        st.html(
            f'<div class="rp-map-foot"><span>{escape(role)}</span><strong>{escape(label)}</strong></div>'
        )
    with right, st.container(border=True):
        section("Running order", f"{len(view.standings)} drivers")
        order(view, driver)
        st.html(
            '<div class="rp-map-foot"><span>Gap to leader</span><span>Tyre age in laps</span></div>'
        )
    left, right = st.columns([1.27, 1], gap="medium")
    with left, st.container(border=True):
        section(
            f"{driver} sector timing",
            f"Lap {selected.last.number}" if selected.last else "Awaiting laps",
        )
        sector_strip(data)
    with right, st.container(border=True):
        alert_panel(data)


def analysis_view(data, view, driver):
    left, right = st.columns([1.35, 1], gap="medium")
    with left, st.container(border=True, key="rp_pace"):
        section(f"{driver} lap pace", data.prediction.method)
        st.plotly_chart(pace(data), config=CHART_OPTIONS, theme=None, key="pace")
    with right, st.container(border=True):
        section("Sector timing", "Last completed lap")
        sector_strip(data)
        st.caption("Best sectors use recorded clean laps through this replay cursor.")
        delta = data.prediction.delta
        slope = data.prediction.degradation
        if delta is not None:
            st.write(f"Predicted delta against recent clean pace **{delta:+.3f} s**")
        if slope is not None:
            st.write(f"Observed same-stint trend **{slope:+.3f} s/lap**")
        if data.prediction.anomaly_score is not None:
            st.caption(
                f"Isolation Forest score {data.prediction.anomaly_score:.3f} · "
                f"review threshold {data.prediction.anomaly_threshold:.3f}"
            )
    with st.container(border=True, key="rp_telemetry"):
        section("Driver telemetry", "Previous 120 seconds")
        if data.telemetry:
            st.plotly_chart(
                telemetry(data, view.t), config=CHART_OPTIONS, theme=None, key="telemetry"
            )
            with st.expander("Telemetry samples"):
                st.dataframe(
                    [
                        {
                            "Time": clock(row.t),
                            "Speed (km/h)": row.speed,
                            "Throttle (%)": row.throttle,
                            "Brake": row.brake,
                            "RPM": row.rpm,
                            "Gear": row.gear,
                        }
                        for row in reversed(data.telemetry)
                    ],
                    hide_index=True,
                    width="stretch",
                    height=260,
                )
        else:
            st.info("Telemetry is unavailable for this driver and time window.")


def context_controls(sessions, selected):
    with st.container(key="rp_context"):
        event, focus, options = st.columns([1.3, 1.3, 0.7])
        with event:
            st.selectbox(
                "Race session",
                list(sessions),
                key="race_choice",
                format_func=lambda key: (
                    f"{sessions[key].name.replace('Grand Prix', 'GP')} · {sessions[key].year}"
                ),
            )
        if st.session_state.get("race") != selected.id:
            st.session_state.update(
                race=selected.id,
                cursor=min(DEMO_CLOCK, ceil(selected.duration)) if selected.synthetic else 0,
                playing=False,
                last_tick=monotonic(),
            )
        driver_options = {driver.code: driver.name for driver in selected.drivers}
        with focus:
            driver = st.selectbox(
                "Focus driver",
                driver_options,
                format_func=lambda code: f"{code} · {driver_options[code]}",
            )
        with options, st.popover("Settings", width="stretch"):
            speed = st.selectbox(
                "Playback speed", (1, 4, 8, 16, 32), index=2, format_func=lambda value: f"{value}×"
            )
            pace_threshold = st.number_input("Pace loss alert (s)", 0.1, 30.0, 2.0, 0.1)
            tyre_threshold = st.number_input("Tyre age alert (laps)", 1, 100, 22)
            anomaly = st.toggle("Pace and telemetry outliers", value=True)
            pit_loss = st.number_input("Assumed pit loss (s)", 1.0, 90.0, 21.0, 0.5)
            horizon = st.number_input("Strategy horizon (laps)", 1, 20, 8)
            degradation = st.number_input("Degradation trigger (s/lap)", 0.0, 5.0, 0.10, 0.01)
    return (
        driver,
        speed,
        AlertSettings(
            pace_threshold=pace_threshold,
            tyre_threshold=tyre_threshold,
            anomaly_enabled=anomaly,
            pit_loss=pit_loss,
            horizon=horizon,
            degradation_threshold=degradation,
        ),
    )


def playing(value):
    st.session_state.playing = value
    st.session_state.last_tick = monotonic()


def seek(step, limit):
    st.session_state.cursor = min(limit, max(0, st.session_state.cursor + step))
    playing(False)


def seek_to_selected_time():
    st.session_state.cursor = st.session_state.seek_time
    playing(False)


def transport(limit):
    active = st.session_state.playing
    st.session_state.seek_time = st.session_state.cursor
    with st.container(border=True, key="rp_controls"):
        previous, toggle, slider, following = st.columns([1, 1.25, 6, 1])
        with previous:
            st.button("−30 s", width="stretch", on_click=seek, args=(-30, limit))
        with toggle:
            st.button(
                "Pause" if active else "Play",
                width="stretch",
                type="primary",
                disabled=not active and st.session_state.cursor >= limit,
                on_click=playing,
                args=(not active,),
            )
        with slider:
            st.slider(
                "Replay time (seconds)",
                0,
                limit,
                key="seek_time",
                label_visibility="collapsed",
                on_change=seek_to_selected_time,
                disabled=active,
            )
        with following:
            st.button("+30 s", width="stretch", on_click=seek, args=(30, limit))


def main():
    try:
        sessions = catalog()
    except Exception:
        logging.exception("Could not load the race archive")
        st.error(
            "The archive could not be loaded. Check the replay API or database and reload this page."
        )
        return
    sessions_by_id = {item.id: item for item in sessions}
    current_choice = st.session_state.get("race_choice")
    if current_choice not in sessions_by_id:
        current_choice = sessions[0].id
        if "race_choice" in st.session_state:
            st.session_state.race_choice = current_choice
    session = sessions_by_id[current_choice]
    source = "Synthetic demonstration" if session.synthetic else "Historical archive"
    st.html(
        '<div class="rp-brand"><i aria-hidden="true"></i><span>Race<strong>Pulse</strong></span></div>'
        f'<header class="rp-heading"><div><h1>{escape(session.name)}</h1>'
        f"<p>{escape(session.circuit)} <span>·</span> {session.year} season <span>·</span> Round {session.round:02d}</p></div>"
        f'<span class="rp-source">{source}</span></header>'
    )
    driver, speed, config = context_controls(sessions_by_id, session)
    view_name = (
        st.segmented_control("Workspace", VIEWS, default="Overview", label_visibility="collapsed")
        or VIEWS[0]
    )
    limit = max(1, ceil(session.duration))
    transport(limit)

    @st.fragment(run_every=1.0 if st.session_state.playing else None)
    def live_cursor():
        if st.session_state.playing:
            now = monotonic()
            elapsed = int((now - st.session_state.last_tick) * speed)
            if elapsed > 0:
                st.session_state.cursor = min(limit, st.session_state.cursor + elapsed)
                st.session_state.last_tick += elapsed / speed
            if st.session_state.cursor == limit:
                playing(False)
                st.rerun()
        t = min(session.duration, st.session_state.cursor)
        utc = session.starts_at + timedelta(seconds=t)
        time_label = "UTC" if session.clock_aligned else "UTC (estimated)"
        st.html(
            f'<div class="rp-time"><strong>{clock(t)}</strong><span>Replay clock</span>'
            f'<span class="rp-utc">{utc:%H:%M:%S} {time_label}</span></div>'
        )
        try:
            view = client().snapshot(session.id, t)
            if view_name == "Weather & pits":
                with st.container(border=True):
                    weather_panel(view)
                with st.container(border=True):
                    pits_panel(view)
                return
            data = client().engineering(session.id, t, driver, config)
        except Exception:
            logging.exception("Could not load replay data for %s", session.id)
            st.error(
                "Race data could not be loaded at this time. Try another replay position or reload."
            )
            return
        if view_name == "Overview":
            overview(view, data, session, driver)
        elif view_name == "Driver analysis":
            analysis_view(data, view, driver)
        else:
            with st.container(border=True):
                strategy_panel(data)
            with st.container(border=True):
                alert_panel(data)

    live_cursor()


main()
