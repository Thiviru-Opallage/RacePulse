"""Environment configuration shared by the workflows and applications."""

import os
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    data_dir: Path = field(default_factory=lambda: Path(os.getenv("RACEPULSE_DATA_DIR", "data")))
    model_path: Path = field(
        default_factory=lambda: Path(os.getenv("RACEPULSE_MODEL_PATH", "artifacts/model.joblib"))
    )
    database_url: str | None = field(default_factory=lambda: os.getenv("DATABASE_URL"))
    redis_url: str | None = field(default_factory=lambda: os.getenv("REDIS_URL"))
    api_url: str | None = field(default_factory=lambda: os.getenv("RACEPULSE_API_URL"))
    tracking_uri: str | None = field(default_factory=lambda: os.getenv("MLFLOW_TRACKING_URI"))
