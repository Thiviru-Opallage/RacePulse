"""Read services shared by FastAPI and standalone Streamlit."""

import logging
from functools import lru_cache

from pydantic import Field

from racepulse.config import Settings
from racepulse.demo import DEMO_ID, sample
from racepulse.domain import Lap, Record, Session, Snapshot, Telemetry
from racepulse.models import Prediction, fit, load_bundle, predict
from racepulse.replay import Replay
from racepulse.storage import Postgres, repository
from racepulse.strategy import Alert, Strategy, advise, alerts

log = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def demo_model():
    return fit([sample(number) for number in range(1, 5)])


@lru_cache(maxsize=2)
def model_at(path, revision):
    return load_bundle(path)


class AlertSettings(Record):
    pace_threshold: float = Field(default=2.0, ge=0.1, le=30)
    tyre_threshold: int = Field(default=22, ge=1, le=100)
    anomaly_enabled: bool = True
    pit_loss: float = Field(default=21.0, ge=1, le=90)
    horizon: int = Field(default=8, ge=1, le=20)
    degradation_threshold: float = Field(default=0.10, ge=0, le=5)


class Engineering(Record):
    prediction: Prediction
    strategy: Strategy
    alerts: list[Alert]
    laps: list[Lap]
    telemetry: list[Telemetry]


class Service:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.archive = repository(settings)
        self.engines = lru_cache(maxsize=3)(self._engine)
        self.redis = None
        if settings.redis_url:
            from redis import Redis

            self.redis = Redis.from_url(
                settings.redis_url, socket_timeout=0.5, socket_connect_timeout=0.5
            )

    def _engine(self, session_id, revision):
        if session_id == DEMO_ID:
            return Replay(sample(4)), revision
        data, stored_revision = self.archive.read(session_id)
        return Replay(data), stored_revision

    def _get(self, session_id):
        revision = "demo-v1" if session_id == DEMO_ID else self.archive.revision(session_id)
        return self.engines(session_id, revision)

    def close(self):
        self.engines.cache_clear()
        if isinstance(self.archive, Postgres):
            self.archive.pool.close()
        if self.redis:
            self.redis.close()

    def catalog(self) -> list[Session]:
        return [sample(include_streams=False).session, *self.archive.list()]

    def session(self, session_id) -> Session:
        return self._get(session_id)[0].session

    def snapshot(self, session_id, t: float) -> Snapshot:
        replay, revision = self._get(session_id)
        replay.cursor(t)
        if self.redis is None:
            return replay.snapshot(t)
        from redis.exceptions import RedisError

        key = f"racepulse:v1:{session_id}:{revision}:{float(t).hex()}"
        try:
            cached = self.redis.get(key)
            if cached:
                return Snapshot.model_validate_json(cached)
        except (RedisError, ValueError) as exc:
            log.warning("Snapshot cache read unavailable: %s", exc)
        view = replay.snapshot(t)
        try:
            self.redis.setex(key, 180, view.model_dump_json())
        except RedisError as exc:
            log.warning("Snapshot cache write unavailable: %s", exc)
        return view

    def engineering(self, session_id, t: float, driver: str, config: AlertSettings) -> Engineering:
        replay, _ = self._get(session_id)
        view = replay.snapshot(t)
        standing = next((row for row in view.standings if row.driver.code == driver), None)
        if standing is None:
            raise KeyError(driver)
        try:
            if replay.session.synthetic:
                model = demo_model()
            else:
                path = self.settings.model_path
                model = model_at(path, path.stat().st_mtime_ns) if path.is_file() else None
        except Exception:
            log.exception("Model unavailable for %s; using causal baseline", session_id)
            model = None
        prediction = predict(replay, driver, t, model)
        return Engineering(
            prediction=prediction,
            strategy=advise(
                view,
                standing,
                prediction,
                config.pit_loss,
                config.horizon,
                config.degradation_threshold,
            ),
            alerts=alerts(
                view,
                standing,
                prediction,
                config.pace_threshold,
                config.tyre_threshold,
                config.anomaly_enabled,
            ),
            laps=replay.history(driver, t),
            telemetry=replay.samples(driver, t, 120),
        )
