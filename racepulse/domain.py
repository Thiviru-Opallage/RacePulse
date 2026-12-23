"""Validated, source-attributed race data. Event times are seconds from the session origin."""

from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

Seconds = Annotated[float, Field(ge=0)]
Positive = Annotated[float, Field(gt=0)]
DriverCode = Annotated[str, Field(pattern=r"^[A-Z0-9]{2,4}$")]
Compound = Literal["SOFT", "MEDIUM", "HARD", "INTERMEDIATE", "WET", "UNKNOWN"]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Driver(Record):
    code: DriverCode
    number: int = Field(ge=1)
    name: str
    team: str
    color: str = Field(pattern=r"^#[0-9a-fA-F]{6}$")


class Session(Record):
    id: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=100)
    name: str
    circuit: str
    country: str
    year: int = Field(ge=1950, le=2100)
    round: int = Field(ge=1)
    starts_at: AwareDatetime
    duration: Positive
    scheduled_laps: int | None = Field(default=None, ge=1)
    source: Literal["Synthetic", "FastF1", "OpenF1"]
    clock_aligned: bool = True
    drivers: list[Driver] = Field(min_length=1)

    @property
    def synthetic(self) -> bool:
        return self.source == "Synthetic"


class Event(Record):
    t: Seconds
    source: str


class Lap(Event):
    driver: DriverCode
    number: int = Field(ge=1)
    seconds: Positive | None = None
    sectors: tuple[Positive | None, Positive | None, Positive | None] = (None, None, None)
    compound: Compound = "UNKNOWN"
    tyre_age: int | None = Field(default=None, ge=0)
    stint: int | None = Field(default=None, ge=1)
    position: int | None = Field(default=None, ge=1)
    clean: bool = False
    pitted: bool = False


class Position(Event):
    driver: DriverCode
    position: int | None = Field(default=None, ge=1)
    x: float | None = None
    y: float | None = None
    gap: float | None = None
    laps_down: int | None = Field(default=None, ge=1)


class Telemetry(Event):
    driver: DriverCode
    speed: float | None = Field(default=None, ge=0)
    throttle: float | None = Field(default=None, ge=0, le=100)
    brake: bool | None = None
    rpm: float | None = Field(default=None, ge=0)
    gear: int | None = Field(default=None, ge=0)


class Weather(Event):
    air: float | None = None
    track: float | None = None
    humidity: float | None = Field(default=None, ge=0, le=100)
    wind: float | None = Field(default=None, ge=0)
    rain: bool | None = None
    retrospective: bool = False


class Pit(Event):
    driver: DriverCode
    lap: int = Field(ge=1)
    seconds: Positive | None = None


class Flag(Event):
    status: str


class SessionData(Record):
    session: Session
    laps: list[Lap]
    positions: list[Position] = Field(default_factory=list)
    telemetry: list[Telemetry] = Field(default_factory=list)
    weather: list[Weather] = Field(default_factory=list)
    pits: list[Pit] = Field(default_factory=list)
    flags: list[Flag] = Field(default_factory=list)
    outline: list[tuple[float, float]] = Field(default_factory=list)
    outline_available_at: Seconds = 0

    @model_validator(mode="after")
    def validate_events(self):
        drivers = {driver.code for driver in self.session.drivers}
        if len(drivers) != len(self.session.drivers):
            raise ValueError("Driver codes must be unique")
        seen_laps = {(lap.driver, lap.number) for lap in self.laps}
        if len(seen_laps) != len(self.laps):
            raise ValueError("Completed laps must be unique per driver")
        for name in EVENT_TYPES:
            for event in getattr(self, name):
                if event.t > self.session.duration:
                    raise ValueError(f"{name} event exceeds session duration")
                if hasattr(event, "driver") and event.driver not in drivers:
                    raise ValueError(f"{name} references an unknown driver")
        if self.outline and self.outline_available_at > self.session.duration:
            raise ValueError("Circuit outline exceeds session duration")
        return self


EVENT_TYPES = {
    "laps": Lap,
    "positions": Position,
    "telemetry": Telemetry,
    "weather": Weather,
    "pits": Pit,
    "flags": Flag,
}


class Standing(Record):
    driver: Driver
    position: int | None
    gap: float | None
    laps_down: int | None
    last: Lap | None
    best: float | None
    x: float | None
    y: float | None


class Snapshot(Record):
    t: Seconds
    lap: int
    flag: Flag | None
    weather: Weather | None
    standings: list[Standing]
    pits: list[Pit]
    outline: list[tuple[float, float]]
