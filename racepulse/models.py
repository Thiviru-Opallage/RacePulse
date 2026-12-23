"""Causal features, next-lap forecast, and race-separated validation."""

import csv
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise
from math import ceil, sqrt
from pathlib import Path
from statistics import median
from tempfile import NamedTemporaryFile
from typing import Any

import joblib
import numpy as np
import pandas as pd
from pydantic import Field

from racepulse.domain import Record, SessionData
from racepulse.replay import Replay

log = logging.getLogger(__name__)
FEATURES = (
    "baseline",
    "last_delta",
    "pace_slope",
    "tyre_age",
    "lap",
    "track",
    "rain",
    "soft",
    "medium",
    "hard",
    "wet",
)
ANOMALY = ("last_delta", "pace_slope", "speed_median", "speed_max", "throttle_median")
VERSION = 1


def values_at(replay: Replay, driver: str, t: float) -> dict[str, float] | None:
    history = replay.history(driver, t)
    if not history:
        return None
    lap = history[-1]
    clean = [row.seconds for row in history if row.clean and row.seconds is not None]
    if not clean:
        return None
    # Compare the current lap against its preceding clean-lap baseline when possible.
    prior = clean[:-1] if lap.clean and len(clean) > 1 else clean
    baseline = median(prior[-5:])
    same_stint = [
        row.seconds for row in history if row.clean and row.seconds and row.stint == lap.stint
    ]
    recent = same_stint[-5:]
    slope = float(np.polyfit(range(len(recent)), recent, 1)[0]) if len(recent) >= 3 else np.nan
    weather = replay.weather.last(t)
    if weather and weather.retrospective:
        weather = None
    samples = replay.samples(driver, lap.t, min(lap.seconds or 60, 60))
    speeds = [sample.speed for sample in samples if sample.speed is not None]
    throttle = [sample.throttle for sample in samples if sample.throttle is not None]
    return {
        "baseline": baseline,
        "fallback": median(recent) if recent else baseline,
        "last_delta": lap.seconds - baseline if lap.seconds else np.nan,
        "pace_slope": slope,
        "tyre_age": lap.tyre_age if lap.tyre_age is not None else np.nan,
        "lap": lap.number,
        "track": weather.track if weather and weather.track is not None else np.nan,
        "rain": float(weather.rain) if weather and weather.rain is not None else np.nan,
        "soft": float(lap.compound == "SOFT"),
        "medium": float(lap.compound == "MEDIUM"),
        "hard": float(lap.compound == "HARD"),
        "wet": float(lap.compound in ("WET", "INTERMEDIATE")),
        "speed_median": median(speeds) if speeds else np.nan,
        "speed_max": max(speeds, default=np.nan),
        "throttle_median": median(throttle) if throttle else np.nan,
    }


def event_rows(session: SessionData, labels: dict | None = None):
    replay = Replay(session)
    for driver, timeline in replay.laps.items():
        for index, lap in enumerate(timeline.events):
            observed = values_at(replay, driver, lap.t)
            if observed is None or not lap.clean:
                continue
            following = timeline.events[index + 1] if index + 1 < len(timeline.events) else None
            target = (
                following.seconds
                if following
                and following.clean
                and following.stint == lap.stint
                and following.number == lap.number + 1
                else None
            )
            yield {
                **observed,
                "target": target,
                "label": (labels or {}).get((session.session.id, driver, lap.number)),
            }


@dataclass
class Bundle:
    version: int
    source: str
    available_at: datetime
    regressor: Any
    anomaly: Any
    anomaly_threshold: float
    half_width: float
    metrics: dict


class Prediction(Record):
    method: str
    seconds: float | None = None
    delta: float | None = None
    interval: tuple[float, float] | None = None
    degradation: float | None = None
    anomaly_score: float | None = None
    anomaly_threshold: float | None = None
    anomaly_detected: bool = False
    reference_laps: int = Field(default=0, ge=0)


def predict(replay: Replay, driver: str, t: float, bundle: Bundle | None) -> Prediction:
    history = replay.history(driver, t)
    if t == replay.session.duration or (
        history
        and replay.session.scheduled_laps
        and history[-1].number >= replay.session.scheduled_laps
    ):
        return Prediction(method="Race complete")
    values = values_at(replay, driver, t)
    if values is None:
        return Prediction(method="Awaiting a clean lap")
    lap = history[-1]
    recent = [
        r.seconds for r in history if r.clean and r.seconds is not None and r.stint == lap.stint
    ][-5:]
    slope = values["pace_slope"] if np.isfinite(values["pace_slope"]) else None
    report = Prediction(
        method="Recent pace baseline",
        seconds=round(values["fallback"], 3),
        degradation=round(slope, 3) if slope is not None else None,
        reference_laps=len(recent),
    )
    report.delta = round(report.seconds - values["baseline"], 3)
    if (
        not lap.clean
        or not bundle
        or bundle.source != replay.session.source
        or bundle.available_at > replay.session.starts_at
    ):
        return report
    frame = pd.DataFrame([values])
    seconds = max(
        0.1, values["baseline"] + float(bundle.regressor.predict(frame[list(FEATURES)])[0])
    )
    report.method = "LightGBM · 90% calibration target"
    report.seconds = round(seconds, 3)
    report.delta = round(seconds - values["baseline"], 3)
    report.interval = (
        max(0, round(seconds - bundle.half_width, 3)),
        round(seconds + bundle.half_width, 3),
    )
    if lap.clean:
        score = float(-bundle.anomaly.score_samples(frame[list(ANOMALY)])[0])
        report.anomaly_score = round(score, 5)
        report.anomaly_threshold = round(bundle.anomaly_threshold, 5)
        report.anomaly_detected = score > bundle.anomaly_threshold
    return report


def load_labels(path: Path | None) -> dict:
    if path is None:
        return {}
    labels = {}
    with path.open(newline="", encoding="utf-8") as file:
        for row in csv.DictReader(file):
            label = int(row["is_anomaly"])
            if label not in (0, 1):
                raise ValueError("Anomaly labels must be 0 or 1")
            labels[row["session_id"], row["driver"], int(row["lap"])] = label
    return labels


def fit(sessions: list[SessionData], labels: dict | None = None) -> Bundle:
    from lightgbm import LGBMRegressor
    from sklearn.ensemble import IsolationForest
    from sklearn.impute import SimpleImputer
    from sklearn.metrics import (
        average_precision_score,
        f1_score,
        mean_absolute_error,
        mean_squared_error,
        precision_score,
        recall_score,
    )
    from sklearn.pipeline import make_pipeline

    ordered = sorted(sessions, key=lambda item: item.session.starts_at)
    ids = {data.session.id for data in ordered}
    sources = {data.session.source for data in ordered}
    if len(ordered) < 3 or len(ids) != len(ordered) or len(sources) != 1:
        raise ValueError("Training requires three or more distinct races of one source type")
    for before, after in pairwise(ordered):
        if (
            before.session.starts_at + timedelta(seconds=before.session.duration)
            > after.session.starts_at
        ):
            raise ValueError("Training races must not overlap in time")
    train = pd.DataFrame([row for data in ordered[:-2] for row in event_rows(data, labels)])
    calibration = pd.DataFrame(list(event_rows(ordered[-2], labels)))
    test = pd.DataFrame(list(event_rows(ordered[-1], labels)))
    if any(frame.empty or frame["target"].count() < 20 for frame in (train, calibration, test)):
        raise ValueError("Each split needs at least 20 eligible same-stint next-lap examples")

    regressor = LGBMRegressor(
        n_estimators=160,
        learning_rate=0.035,
        num_leaves=15,
        min_child_samples=25,
        random_state=42,
        n_jobs=2,
        verbosity=-1,
    )
    train_target = train.dropna(subset=["target"])
    regressor.fit(train_target[list(FEATURES)], train_target.target - train_target.baseline)
    flag_train = train.loc[train.label.fillna(-1).ne(1)] if labels else train
    if flag_train.empty:
        raise ValueError("Anomaly training requires examples outside confirmed anomaly labels")
    anomaly = make_pipeline(
        SimpleImputer(strategy="median", keep_empty_features=True),
        IsolationForest(n_estimators=120, random_state=42, n_jobs=1),
    )
    anomaly.fit(flag_train[list(ANOMALY)])
    anomaly_threshold = float(np.quantile(-anomaly.score_samples(calibration[list(ANOMALY)]), 0.97))

    def errors(frame):
        observed = frame.dropna(subset=["target"])
        forecast = observed.baseline + regressor.predict(observed[list(FEATURES)])
        return observed, forecast

    calibrating, forecast = errors(calibration)
    residuals = np.sort(np.abs(calibrating.target - forecast))
    rank = min(ceil(0.90 * (len(residuals) + 1)), len(residuals))
    width = float(residuals[rank - 1])
    heldout, forecast = errors(test)
    metrics = {
        "mae_s": float(mean_absolute_error(heldout.target, forecast)),
        "rmse_s": sqrt(mean_squared_error(heldout.target, forecast)),
        "baseline_mae_s": float(mean_absolute_error(heldout.target, heldout.fallback)),
        "baseline_rmse_s": sqrt(mean_squared_error(heldout.target, heldout.fallback)),
        "interval_coverage": float((np.abs(heldout.target - forecast) <= width).mean()),
        "interval_mean_width_s": 2 * width,
        "test_laps": len(heldout),
    }
    tagged = test.dropna(subset=["label"])
    metrics["anomaly_labeled_laps"] = len(tagged)
    if not tagged.empty:
        scores = -anomaly.score_samples(tagged[list(ANOMALY)])
        flags = scores > anomaly_threshold
        metrics.update(
            anomaly_precision=float(precision_score(tagged.label, flags, zero_division=0)),
            anomaly_recall=float(recall_score(tagged.label, flags, zero_division=0)),
            anomaly_f1=float(f1_score(tagged.label, flags, zero_division=0)),
        )
        if tagged.label.nunique() == 2:
            metrics["anomaly_average_precision"] = float(
                average_precision_score(tagged.label, scores)
            )
    calibration_session = ordered[-2].session
    return Bundle(
        version=VERSION,
        source=ordered[0].session.source,
        available_at=calibration_session.starts_at
        + timedelta(seconds=calibration_session.duration),
        regressor=regressor,
        anomaly=anomaly,
        anomaly_threshold=anomaly_threshold,
        half_width=width,
        metrics=metrics,
    )


def save(bundle: Bundle, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
    try:
        joblib.dump(bundle, temporary, compress=3)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def load_bundle(path: Path) -> Bundle | None:
    if not path.is_file():
        return None
    bundle = joblib.load(path)
    if not isinstance(bundle, Bundle) or bundle.version != VERSION:
        raise ValueError("Unsupported model bundle version")
    return bundle


def track(bundle: Bundle, uri: str, session_ids: list[str]) -> None:
    import mlflow
    import mlflow.lightgbm
    import mlflow.sklearn

    mlflow.set_tracking_uri(uri)
    mlflow.set_experiment("racepulse-lap-engineering")
    with mlflow.start_run():
        mlflow.log_params(
            {
                "schema_version": bundle.version,
                "data_source": bundle.source,
                "interval_target": 0.90,
                "anomaly_threshold": bundle.anomaly_threshold,
                "available_at": bundle.available_at.isoformat(),
            }
        )
        mlflow.log_dict(
            {
                "train": session_ids[:-2],
                "calibration": session_ids[-2],
                "holdout": session_ids[-1],
                "forecast_features": FEATURES,
                "anomaly_features": ANOMALY,
            },
            "data-split.json",
        )
        mlflow.log_metrics(bundle.metrics)
        mlflow.lightgbm.log_model(
            bundle.regressor, name="lap-delta", registered_model_name="racepulse-lap-delta"
        )
        mlflow.sklearn.log_model(
            bundle.anomaly,
            name="pace-anomaly",
            registered_model_name="racepulse-pace-anomaly",
            serialization_format="skops",
            # These are the concrete types emitted by the forest trained in this run.
            skops_trusted_types=["numpy.dtype", "sklearn.tree._tree.Tree"],
        )
