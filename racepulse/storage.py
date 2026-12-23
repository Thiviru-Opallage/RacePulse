"""Atomic archive storage for PostgreSQL or a single-machine filesystem."""

import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from racepulse.config import Settings
from racepulse.domain import EVENT_TYPES, Session, SessionData

SESSION_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def validate_id(session_id: str) -> str:
    if len(session_id) > 100 or not SESSION_ID.fullmatch(session_id):
        raise KeyError(session_id)
    return session_id


class Files:
    def __init__(self, root: Path):
        self.root = root / "sessions"

    def path(self, session_id: str) -> Path:
        return self.root / f"{validate_id(session_id)}.json"

    def list(self) -> list[Session]:
        return [self.read(path.stem)[0].session for path in sorted(self.root.glob("*.json"))]

    def revision(self, session_id: str) -> str:
        try:
            stat = self.path(session_id).stat()
        except FileNotFoundError as exc:
            raise KeyError(session_id) from exc
        return f"{stat.st_mtime_ns}-{stat.st_size}"

    def read(self, session_id: str) -> tuple[SessionData, str]:
        try:
            with self.path(session_id).open("rb") as file:
                stat = os.fstat(file.fileno())
                return SessionData.model_validate_json(
                    file.read()
                ), f"{stat.st_mtime_ns}-{stat.st_size}"
        except FileNotFoundError as exc:
            raise KeyError(session_id) from exc

    def put(self, data: SessionData) -> None:
        destination = self.path(data.session.id)
        self.root.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=self.root, delete=False) as file:
            temporary = Path(file.name)
            file.write(data.model_dump_json().encode())
        try:
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)


SCHEMA = """
CREATE TABLE IF NOT EXISTS racepulse_session (
  id text PRIMARY KEY, revision uuid NOT NULL, metadata jsonb NOT NULL, circuit jsonb NOT NULL
);
CREATE TABLE IF NOT EXISTS racepulse_event (
  session_id text NOT NULL REFERENCES racepulse_session(id) ON DELETE CASCADE,
  kind text NOT NULL CHECK (kind IN ('laps','positions','telemetry','weather','pits','flags')),
  sequence integer NOT NULL, observed_at double precision NOT NULL CHECK (observed_at >= 0),
  driver text, payload jsonb NOT NULL,
  PRIMARY KEY (session_id, kind, sequence)
);
CREATE INDEX IF NOT EXISTS racepulse_event_cursor
ON racepulse_event (session_id, kind, observed_at, sequence);
"""


class Postgres:
    def __init__(self, url: str):
        from psycopg_pool import ConnectionPool

        self.pool = ConnectionPool(
            url,
            min_size=0,
            max_size=6,
            timeout=5,
            open=True,
            kwargs={"connect_timeout": 5},
        )

    def initialize(self) -> None:
        with self.pool.connection() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(140117)")
            conn.execute(SCHEMA)

    def list(self) -> list[Session]:
        with self.pool.connection() as conn:
            return [
                Session.model_validate(row[0])
                for row in conn.execute(
                    "SELECT metadata FROM racepulse_session ORDER BY metadata->>'starts_at' DESC"
                )
            ]

    def revision(self, session_id: str) -> str:
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT revision FROM racepulse_session WHERE id = %s", (validate_id(session_id),)
            ).fetchone()
        if row is None:
            raise KeyError(session_id)
        return str(row[0])

    def read(self, session_id: str) -> tuple[SessionData, str]:
        with self.pool.connection() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            row = conn.execute(
                "SELECT metadata, circuit, revision FROM racepulse_session WHERE id = %s",
                (validate_id(session_id),),
            ).fetchone()
            if row is None:
                raise KeyError(session_id)
            records = {kind: [] for kind in EVENT_TYPES}
            for kind, payload in conn.execute(
                "SELECT kind, payload FROM racepulse_event WHERE session_id = %s "
                "ORDER BY kind, observed_at, sequence",
                (session_id,),
            ):
                records[kind].append(payload)
        return SessionData.model_validate({"session": row[0], **row[1], **records}), str(row[2])

    def put(self, data: SessionData) -> None:
        from psycopg.types.json import Jsonb

        session_id = data.session.id
        circuit = {"outline": data.outline, "outline_available_at": data.outline_available_at}
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO racepulse_session (id, revision, metadata, circuit) VALUES (%s,%s,%s,%s) "
                "ON CONFLICT (id) DO UPDATE SET revision=EXCLUDED.revision, "
                "metadata=EXCLUDED.metadata, circuit=EXCLUDED.circuit",
                (session_id, uuid4(), Jsonb(data.session.model_dump(mode="json")), Jsonb(circuit)),
            )
            conn.execute("DELETE FROM racepulse_event WHERE session_id = %s", (session_id,))
            with conn.cursor().copy(
                "COPY racepulse_event (session_id, kind, sequence, observed_at, driver, payload) FROM STDIN"
            ) as copy:
                for kind in EVENT_TYPES:
                    for seq, event in enumerate(getattr(data, kind)):
                        copy.write_row(
                            (
                                session_id,
                                kind,
                                seq,
                                event.t,
                                getattr(event, "driver", None),
                                Jsonb(event.model_dump(mode="json")),
                            )
                        )


def repository(settings: Settings) -> Files | Postgres:
    return Postgres(settings.database_url) if settings.database_url else Files(settings.data_dir)
