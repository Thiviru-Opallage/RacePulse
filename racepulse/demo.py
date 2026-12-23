"""Deterministic, explicitly synthetic sessions for offline use and verification."""

from bisect import bisect_right
from datetime import UTC, datetime
from functools import lru_cache
from math import cos, pi
from random import Random

from racepulse.domain import (
    Driver,
    Flag,
    Lap,
    Pit,
    Position,
    Session,
    SessionData,
    Telemetry,
    Weather,
)

DEMO_ID = "demo-bahrain-2025"
DEMO_CLOCK = 30 * 60
DRIVERS = (
    ("NOR", 4, "Lando Norris", "McLaren", "#ff9b50"),
    ("PIA", 81, "Oscar Piastri", "McLaren", "#ff9b50"),
    ("VER", 1, "Max Verstappen", "Red Bull Racing", "#7797ff"),
    ("LEC", 16, "Charles Leclerc", "Ferrari", "#ff5969"),
    ("RUS", 63, "George Russell", "Mercedes", "#55e1ce"),
    ("HAM", 44, "Lewis Hamilton", "Ferrari", "#ff5969"),
    ("ANT", 12, "Kimi Antonelli", "Mercedes", "#55e1ce"),
    ("ALO", 14, "Fernando Alonso", "Aston Martin", "#56c5a0"),
    ("SAI", 55, "Carlos Sainz", "Williams", "#70aaff"),
    ("GAS", 10, "Pierre Gasly", "Alpine", "#f592c7"),
    ("HUL", 27, "Nico Hülkenberg", "Kick Sauber", "#89e471"),
    ("OCO", 31, "Esteban Ocon", "Haas", "#d5d9dd"),
    ("TSU", 22, "Yuki Tsunoda", "Red Bull Racing", "#7797ff"),
    ("ALB", 23, "Alexander Albon", "Williams", "#70aaff"),
    ("STR", 18, "Lance Stroll", "Aston Martin", "#56c5a0"),
    ("BEA", 87, "Oliver Bearman", "Haas", "#d5d9dd"),
    ("HAD", 6, "Isack Hadjar", "Racing Bulls", "#a1baff"),
    ("LAW", 30, "Liam Lawson", "Racing Bulls", "#a1baff"),
    ("DOO", 7, "Jack Doohan", "Alpine", "#f592c7"),
    ("BOR", 5, "Gabriel Bortoleto", "Kick Sauber", "#89e471"),
)

# Original schematic for the synthetic session. Real session geometry comes from source samples.
OUTLINE = [
    (0.3, 0.5),
    (0.8, 0.54),
    (0.92, 0.62),
    (0.89, 0.72),
    (0.68, 0.79),
    (0.47, 0.73),
    (0.37, 0.68),
    (0.25, 0.77),
    (0.18, 0.76),
    (0.12, 0.65),
    (0.11, 0.55),
    (0.17, 0.48),
    (0.25, 0.43),
    (0.37, 0.41),
    (0.48, 0.31),
    (0.56, 0.22),
    (0.52, 0.13),
    (0.42, 0.13),
    (0.34, 0.2),
    (0.23, 0.21),
    (0.16, 0.27),
    (0.17, 0.35),
    (0.25, 0.42),
    (0.3, 0.5),
]


@lru_cache(maxsize=6)
def sample(round_number: int = 4, include_streams: bool = True) -> SessionData:
    rng = Random(1340 + round_number)
    drivers = [
        Driver(code=code, number=number, name=name, team=team, color=color)
        for code, number, name, team, color in DRIVERS
    ]
    laps, pits, positions, telemetry = [], [], [], []
    finishes = {}
    for rank, driver in enumerate(drivers, 1):
        now = (rank - 1) * 0.35
        finish = [now]
        compound, stint, age = ("SOFT" if rank % 5 == 0 else "MEDIUM"), 1, 0
        out_lap = False
        for number in range(1, 58):
            age += 1
            pitted = number in {15 + rank % 6, 36 + rank % 8}
            neutral = number in (31, 32)
            pace_event = rank == 4 and number in (21, 22)
            duration = (
                93.2
                + (rank - 1) * 0.16
                + round_number * 0.19
                - 0.072 * number
                + 0.085 * age
                + 0.004 * age**2
                + rng.gauss(0, 0.38)
                + (19.8 if pitted else 0)
                + (10 if neutral else 0)
                + (3.9 if pace_event else 0)
            )
            now += duration
            finish.append(now)
            laps.append(
                Lap(
                    t=now,
                    source="Synthetic",
                    driver=driver.code,
                    number=number,
                    seconds=duration,
                    sectors=(duration * 0.30, duration * 0.38, duration * 0.32),
                    compound=compound,
                    tyre_age=age,
                    stint=stint,
                    position=rank,
                    clean=not (pitted or out_lap or neutral or number == 1),
                    pitted=pitted or out_lap,
                )
            )
            if pitted:
                pits.append(
                    Pit(t=now, source="Synthetic", driver=driver.code, lap=number, seconds=20.1)
                )
                compound, stint, age = ("HARD" if stint == 1 else "MEDIUM"), stint + 1, 0
            out_lap = pitted
        finishes[driver.code] = finish

    duration = max(points[-1] for points in finishes.values())
    if include_streams:
        for t in range(0, int(duration) + 1, 4):
            car_states = []
            for driver in drivers:
                finish = finishes[driver.code]
                lap = max(0, bisect_right(finish, t) - 1)
                if t > finish[-1] + 12:
                    continue
                progress = (
                    max(0, (t - finish[lap]) / (finish[lap + 1] - finish[lap])) if lap < 57 else 0
                )
                car_states.append((driver, lap, progress, finish[lap]))
            car_states.sort(key=lambda car: (-(car[1] + car[2]), car[3], car[0].number))
            for rank, (driver, lap, progress, _) in enumerate(car_states, 1):
                index, part = divmod(progress * (len(OUTLINE) - 1), 1)
                a, b = OUTLINE[int(index)], OUTLINE[int(index) + 1]
                lead = car_states[0]
                distance = max(0, lead[1] + lead[2] - lap - progress)
                down = int(distance)
                gap = distance * 94 if not down else None
                positions.append(
                    Position(
                        t=t,
                        source="Synthetic",
                        driver=driver.code,
                        position=rank,
                        gap=gap,
                        laps_down=down or None,
                        x=a[0] + part * (b[0] - a[0]),
                        y=a[1] + part * (b[1] - a[1]),
                    )
                )
                cycle = (1 + cos(progress * pi * 8)) / 2
                speed = 96 + 218 * cycle + rng.uniform(-5, 5)
                telemetry.append(
                    Telemetry(
                        t=t,
                        source="Synthetic",
                        driver=driver.code,
                        speed=round(speed, 1),
                        throttle=round(20 + 80 * cycle, 1),
                        brake=cycle < 0.19,
                        rpm=round(7450 + 4200 * cycle),
                        gear=min(8, int(speed / 38)),
                    )
                )
    starts = datetime(2025, 4, 3 * round_number, 15, tzinfo=UTC)
    return SessionData(
        session=Session(
            id=DEMO_ID if round_number == 4 else f"demo-round-{round_number}",
            name="Bahrain Grand Prix" if round_number == 4 else f"Demo Grand Prix {round_number}",
            circuit="Bahrain International Circuit",
            country="Bahrain",
            year=2025,
            round=round_number,
            starts_at=starts,
            duration=duration,
            scheduled_laps=57,
            source="Synthetic",
            drivers=drivers,
        ),
        laps=laps,
        positions=positions,
        telemetry=telemetry,
        pits=pits,
        outline=OUTLINE,
        weather=[
            Weather(
                t=t,
                source="Synthetic",
                air=round(28.8 - t / 3900, 1),
                track=round(42.3 - t / 1400, 1),
                humidity=37 + t // 1000,
                wind=3.2,
                rain=False,
            )
            for t in range(0, int(duration), 60)
        ],
        flags=[
            Flag(t=0, source="Synthetic", status="Green"),
            Flag(t=finishes["NOR"][30], source="Synthetic", status="Safety car"),
            Flag(t=finishes["NOR"][32], source="Synthetic", status="Green"),
        ],
    )
