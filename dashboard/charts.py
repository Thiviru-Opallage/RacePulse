"""Plotly circuit, timing and telemetry visualizations."""

import plotly.graph_objects as go
from plotly.subplots import make_subplots

from racepulse.domain import Snapshot
from racepulse.service import Engineering

INK = "#eef2ed"
MUTED = "#acb9b2"
GRID = "#2a3533"
ACCENT = "#d6f769"


def style(figure, height: int, **kwargs):
    figure.update_layout(
        height=height,
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color=MUTED, family="Segoe UI, sans-serif", size=11),
        hoverlabel=dict(bgcolor="#222b28", font_color=INK),
        margin=dict(l=42, r=22, t=20, b=38),
        **kwargs,
    )
    figure.update_xaxes(gridcolor=GRID, zeroline=False)
    figure.update_yaxes(gridcolor=GRID, zeroline=False)
    return figure


def circuit(view: Snapshot, selected: str):
    figure = go.Figure()
    if view.outline:
        x, y = zip(*view.outline, strict=True)
        for color, width in [("#384845", 15), ("#18211f", 10), ("#7b9187", 2)]:
            figure.add_scatter(
                x=x,
                y=y,
                mode="lines",
                line=dict(color=color, width=width),
                hoverinfo="skip",
                showlegend=False,
            )
        figure.add_scatter(
            x=[x[0]],
            y=[y[0]],
            mode="markers",
            marker=dict(symbol="square", size=9, color="#eef2ed"),
            hovertemplate="Circuit reference<extra></extra>",
            showlegend=False,
        )
    coordinates = [row for row in view.standings if row.x is not None and row.y is not None]
    for focused in (False, True):
        rows = [row for row in coordinates if (row.driver.code == selected) == focused]
        if rows:
            figure.add_scatter(
                x=[row.x for row in rows],
                y=[row.y for row in rows],
                mode="markers+text" if focused else "markers",
                text=[row.driver.code for row in rows],
                textposition="top center",
                textfont=dict(size=13, color=INK),
                marker=dict(
                    size=14 if focused else 8,
                    color=[row.driver.color for row in rows],
                    line=dict(color=INK if focused else "#101313", width=2 if focused else 1),
                ),
                customdata=[row.driver.name for row in rows],
                showlegend=False,
                hovertemplate="%{customdata}<extra></extra>",
            )
    if not view.outline and not coordinates:
        figure.add_annotation(
            text="Circuit samples are unavailable at this time.",
            x=0.5,
            y=0.5,
            xref="paper",
            yref="paper",
            showarrow=False,
        )
    style(figure, 346, showlegend=False)
    figure.update_layout(margin=dict(l=16, r=16, t=15, b=15))
    figure.update_xaxes(showticklabels=False, nticks=10, fixedrange=True)
    figure.update_yaxes(
        showticklabels=False, nticks=7, scaleanchor="x", scaleratio=1, fixedrange=True
    )
    if view.outline:
        dx, dy = max(x) - min(x), max(y) - min(y)
        figure.update_xaxes(range=[min(x) - dx * 0.1, max(x) + dx * 0.1], constrain="domain")
        figure.update_yaxes(range=[min(y) - dy * 0.18, max(y) + dy * 0.18], constrain="domain")
    return figure


def pace(data: Engineering):
    figure = go.Figure()
    observed = [row for row in data.laps if row.seconds is not None]
    figure.add_scatter(
        x=[row.number for row in observed],
        y=[row.seconds for row in observed],
        mode="lines+markers",
        name="Recorded",
        line=dict(color="#84b4a5", width=2),
        marker=dict(size=6, color=["#84b4a5" if row.clean else "#edbc85" for row in observed]),
        hovertemplate="Lap %{x} · %{y:.3f} s<extra>Recorded</extra>",
    )
    prediction = data.prediction
    if observed and prediction.seconds is not None:
        interval = prediction.interval
        figure.add_scatter(
            x=[data.laps[-1].number + 1],
            y=[prediction.seconds],
            mode="markers",
            name="Forecast",
            marker=dict(size=11, color=ACCENT, symbol="diamond"),
            error_y=(
                dict(
                    type="data",
                    array=[max(0, interval[1] - prediction.seconds)],
                    arrayminus=[max(0, prediction.seconds - interval[0])],
                    color=ACCENT,
                )
                if interval
                else None
            ),
            hovertemplate="Lap %{x} · %{y:.3f} s<extra>Forecast</extra>",
        )
    style(figure, 330, legend=dict(orientation="h", x=0, y=1.16))
    figure.update_xaxes(title="Lap number", dtick=1 if len(observed) < 12 else None)
    figure.update_yaxes(title="Lap time (s)")
    return figure


def telemetry(data: Engineering, cursor: float):
    figure = make_subplots(rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.10)
    x = [point.t - cursor for point in data.telemetry]
    for name, field, color, row in [
        ("Speed", "speed", ACCENT, 1),
        ("Throttle", "throttle", "#84b4a5", 2),
        ("Brake", "brake", "#edbc85", 2),
    ]:
        values = [getattr(point, field) for point in data.telemetry]
        if field == "brake":
            values = [None if value is None else 100 * int(value) for value in values]
        figure.add_scatter(
            x=x,
            y=values,
            mode="lines",
            name=name,
            line=dict(color=color, width=2, shape="hv" if field == "brake" else "linear"),
            row=row,
            col=1,
        )
    style(figure, 395, legend=dict(orientation="h", x=0, y=1.12), hovermode="x unified")
    figure.update_xaxes(range=[-120, 0])
    figure.update_xaxes(title="Seconds before replay cursor", row=2, col=1)
    figure.update_yaxes(title="Speed (km/h)", row=1, col=1)
    figure.update_yaxes(title="Input (%)", row=2, col=1, range=[-5, 105])
    return figure
