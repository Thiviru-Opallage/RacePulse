"""Transparent rules for engineering review and pit scenario comparison."""

from racepulse.domain import Record, Snapshot, Standing
from racepulse.models import Prediction


class Strategy(Record):
    action: str
    evidence: list[str]
    assumptions: list[str]
    projected_stay_loss: float | None = None
    pit_loss: float
    horizon: int
    prediction_interval: tuple[float, float] | None = None


class Alert(Record):
    severity: str
    title: str
    detail: str


def advise(
    snapshot: Snapshot,
    standing: Standing,
    prediction: Prediction,
    pit_loss: float,
    horizon: int,
    degradation_threshold: float,
) -> Strategy:
    lap = standing.last
    slope = prediction.degradation
    evidence = []
    assumptions = [
        "Pit loss is an incremental time assumption supplied by the operator.",
        "Staying out extends the observed same-stint pace trend linearly.",
        "The pit scenario assumes the pace trend resets immediately; warm-up, traffic and race rules are excluded.",
        "The forecast range applies to one eligible lap and does not bound the multi-lap comparison.",
    ]
    if lap:
        age = "unknown" if lap.tyre_age is None else f"{lap.tyre_age} laps"
        evidence.append(f"{lap.compound.title()} compound · tyre age {age}.")
    if slope is not None:
        evidence.append(
            f"Observed pace trend {slope:+.2f} s/lap across {prediction.reference_laps} clean laps."
        )
    trend_loss = max(0, slope) * horizon * (horizon + 1) / 2 if slope is not None else None
    flag = snapshot.flag.status if snapshot.flag else "Unknown"
    rain = (
        snapshot.weather.rain if snapshot.weather and not snapshot.weather.retrospective else None
    )
    if prediction.method == "Race complete":
        action = "Race complete"
    elif flag != "Green" or rain is not False:
        action = "Review conditions"
        evidence.append(
            f"Track status: {flag}. Dry conditions and a green track are required for the comparison."
        )
    elif trend_loss is None or not lap or not lap.clean:
        action = "Gather clean laps"
    elif not prediction.interval:
        action = "Monitor pace"
        evidence.append("A calibrated model range is unavailable for this race.")
    elif slope >= degradation_threshold and trend_loss > pit_loss:
        action = "Review pit option"
        evidence.append(
            f"Projected stay-out trend loss {trend_loss:.1f} s exceeds {pit_loss:.1f} s assumed pit loss."
        )
    else:
        action = "Stay out and monitor"
        evidence.append(
            f"Projected stay-out trend loss is {trend_loss:.1f} s at the selected horizon."
        )
    return Strategy(
        action=action,
        evidence=evidence,
        assumptions=assumptions,
        horizon=horizon,
        pit_loss=pit_loss,
        projected_stay_loss=round(trend_loss, 2) if trend_loss is not None else None,
        prediction_interval=prediction.interval,
    )


def alerts(
    snapshot: Snapshot,
    standing: Standing,
    prediction: Prediction,
    pace_threshold: float,
    tyre_threshold: int,
    anomaly_enabled: bool,
) -> list[Alert]:
    active = []
    if snapshot.flag and snapshot.flag.status != "Green":
        active.append(
            Alert(severity="Track", title=snapshot.flag.status, detail=snapshot.flag.source)
        )
    lap = standing.last
    if lap and lap.tyre_age is not None and lap.tyre_age >= tyre_threshold:
        active.append(
            Alert(
                severity="Tyres",
                title="Tyre age threshold reached",
                detail=f"{lap.tyre_age} laps on {lap.compound.lower()} tyres",
            )
        )
    if lap and lap.clean and lap.seconds is not None and standing.best is not None:
        delta = lap.seconds - standing.best
        if delta >= pace_threshold:
            active.append(
                Alert(
                    severity="Pace",
                    title="Pace loss against session best",
                    detail=f"{standing.driver.code} is {delta:+.2f} s on the last clean lap.",
                )
            )
    if anomaly_enabled and prediction.anomaly_detected:
        active.append(
            Alert(
                severity="Review",
                title="Unusual pace or telemetry pattern",
                detail="Isolation Forest flagged an outlier. Review traffic, conditions and telemetry.",
            )
        )
    return active
