import math

import pytest

from racepulse.demo import sample
from racepulse.models import fit, predict, values_at
from racepulse.replay import Replay
from racepulse.service import demo_model
from racepulse.strategy import advise, alerts


def test_model_is_only_available_after_calibration_and_on_matching_source():
    bundle = demo_model()
    replay = Replay(sample())
    report = predict(replay, "NOR", 1800, bundle)
    assert report.interval[0] <= report.seconds <= report.interval[1]
    assert bundle.metrics["mae_s"] >= 0 and 0 <= bundle.metrics["interval_coverage"] <= 1
    assert bundle.metrics["anomaly_labeled_laps"] == 0
    prior = predict(Replay(sample(2)), "NOR", 1800, bundle)
    foreign = replay.data.model_copy(
        update={
            "session": replay.session.model_copy(update={"source": "FastF1"}),
        }
    )
    assert prior.method == "Recent pace baseline"
    assert predict(Replay(foreign), "NOR", 1800, bundle).interval is None


def test_training_rejects_duplicate_races_and_reports_label_metrics():
    first, second, last = (sample(number, include_streams=False) for number in (1, 2, 4))
    with pytest.raises(ValueError, match="distinct"):
        fit([first, first, last])
    labels = {(last.session.id, "LEC", 21): 1, (last.session.id, "NOR", 10): 0}
    result = fit([last, first, second], labels)
    assert result.metrics["anomaly_labeled_laps"] == 2
    assert 0 <= result.metrics["anomaly_average_precision"] <= 1


def test_retrospective_weather_is_excluded_and_flags_gate_strategy():
    replay = Replay(sample(include_streams=False))
    t = next(flag.t for flag in replay.data.flags if flag.status == "Safety car")
    view = replay.snapshot(t)
    row = next(row for row in view.standings if row.driver.code == "NOR")
    forecast = predict(replay, "NOR", t, None)
    strategy = advise(view, row, forecast, 21, 8, 0.10)
    assert strategy.action == "Review conditions"
    assert any(alert.title == "Safety car" for alert in alerts(view, row, forecast, 4, 22, True))
    retrospective = replay.data.model_copy(
        update={
            "weather": [
                weather.model_copy(update={"retrospective": True})
                for weather in replay.data.weather
            ],
        }
    )
    assert math.isnan(values_at(Replay(retrospective), "NOR", t)["track"])
