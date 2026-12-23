import os

import pytest
from fastapi.testclient import TestClient

from racepulse.api import create_app
from racepulse.config import Settings
from racepulse.demo import DEMO_ID, sample
from racepulse.service import Service
from racepulse.storage import Files


def test_file_archive_atomic_replace(tmp_path):
    archive = Files(tmp_path)
    first = sample(1, include_streams=False)
    archive.put(first)
    assert archive.read(first.session.id)[0] == first
    revision = archive.revision(first.session.id)
    second = first.model_copy(update={"weather": []})
    archive.put(second)
    assert archive.read(first.session.id)[0] == second
    assert archive.revision(first.session.id) != revision
    assert archive.list() == [first.session]
    with pytest.raises(KeyError):
        archive.read("../invalid")


def test_api_contract_and_input_errors(tmp_path):
    settings = Settings(data_dir=tmp_path, database_url=None, redis_url=None)
    with TestClient(create_app(settings)) as client:
        assert client.get("/healthz").json()["mode"] == "historical"
        assert client.get("/readyz").status_code == 200
        assert client.get("/v1/sessions").json()[0]["id"] == DEMO_ID
        route = f"/v1/sessions/{DEMO_ID}"
        view = client.get(f"{route}/snapshot", params={"t": 1800}).json()
        assert view["lap"] > 0
        assert all(row["last"]["t"] <= 1800 for row in view["standings"] if row["last"])
        response = client.get(
            f"{route}/drivers/NOR/engineering", params={"t": 1800, "pit_loss": 25.5, "horizon": 7}
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["prediction"]["interval"]
        assert data["strategy"]["pit_loss"] == 25.5
        assert data["strategy"]["horizon"] == 7
        assert all(row["t"] <= 1800 for row in data["telemetry"])
        assert client.get(f"{route}/snapshot", params={"t": 100000}).status_code == 422
        assert client.get(f"{route}/snapshot", params={"t": "nan"}).status_code == 422
        assert client.get(f"{route}/drivers/XYZ/engineering", params={"t": 0}).status_code == 404
        assert (
            client.get(
                f"{route}/drivers/NOR/engineering", params={"t": 0, "tyre_threshold": 0}
            ).status_code
            == 422
        )
        assert client.get("/v1/sessions/missing").status_code == 404
        assert client.get("/openapi.json").status_code == 200


def test_postgres_replace_and_redis_cache(tmp_path):
    url = os.getenv("RACEPULSE_TEST_DATABASE_URL")
    redis = os.getenv("RACEPULSE_TEST_REDIS_URL")
    if not url or not redis:
        pytest.skip("PostgreSQL and Redis integration endpoints are not configured")
    service = Service(Settings(data_dir=tmp_path, database_url=url, redis_url=redis))
    data = sample(1, include_streams=False)
    archive = service.archive
    try:
        archive.initialize()
        archive.put(data)
        archive.put(data)
        assert archive.read(data.session.id)[0].session == data.session
        assert service.snapshot(data.session.id, 1800) == service.snapshot(data.session.id, 1800)
        assert next(service.redis.scan_iter(f"racepulse:v1:{data.session.id}:*"), None)
        archive.put(data.model_copy(update={"weather": []}))
        assert service.snapshot(data.session.id, 1800).weather is None
    finally:
        service.close()
