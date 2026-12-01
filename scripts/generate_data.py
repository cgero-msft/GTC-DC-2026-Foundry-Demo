"""Generate the Phase 1 synthetic dataset without runtime dependencies or network access."""

from __future__ import annotations

import argparse
import csv
import io
import json
import random
import sys
from datetime import date, timedelta
from pathlib import Path

# Direct execution and lazy imports under ``python -I -S`` use this checkout's schema.
_PROJECT_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _PROJECT_SRC not in sys.path:
    sys.path.insert(0, _PROJECT_SRC)

from mcp_servers.common.seed_schema import LOCATIONS, SEED_COLUMNS

DEFAULT_DEMO_DATE = date(2026, 11, 18)
_E42_START = date(2026, 8, 11)
_DISCLAIMER = "Synthetic manual for demonstration only. Not engineering guidance."
_NOTES = (
    "Coupling looked slightly off; no laser tool on truck.",
    "Seal faces scored. Flush line clear.",
    "Recommend alignment check next visit.",
    "Vibration higher than last visit.",
)

type Cell = str | int | float | list[str] | None
type Row = dict[str, Cell]

_PUMP_MANUAL = """# P-300 Service Manual

## 7.1 Fault E08 — Low suction pressure

1. Lock out and tag out the pump motor per site procedure SP-12 and verify zero energy.
2. Have qualified personnel inspect the isolated suction path using the site-approved procedure.
3. Keep the pump isolated until the cause is resolved and site-authorized return-to-service checks are complete.

## 7.2 Fault E17 — Bearing over-temperature

1. Lock out and tag out the pump motor per site procedure SP-12 and verify zero energy.
2. Allow components to cool and have qualified personnel inspect the bearings using the site-approved procedure.
3. Keep the pump isolated if the condition is unresolved; escalate to the responsible maintenance engineer.

## 7.3 Fault E31 — Motor overcurrent

1. Lock out and tag out the pump motor per site procedure SP-12 and verify zero energy.
2. Refer electrical inspection and testing to qualified electrical personnel using the site-approved procedure.
3. Do not bypass protective devices or restart until the cause is resolved and restart is authorized.

## 7.4 Fault E42 — Mechanical seal leak

Cause: seal chamber pressure below 1.0 bar for more than 60 s. Required kit: SK-P300-02 (mechanical seal kit).

1. Lock out and tag out the pump motor per site procedure SP-12 and verify zero energy.
2. Close suction valve V-1 and discharge valve V-2; relieve casing pressure through drain valve V-3.
3. Inspect the seal flush line for blockage and clear it if needed.
4. Replace the mechanical seal with kit SK-P300-02; torque the gland bolts to 18 N·m in a cross pattern.
5. Check shaft alignment with a laser tool; tolerance is 0.05 mm. Misalignment is the leading cause of repeat E42 faults (see §9.2).
6. Remove the lockout, prime the pump, run for 15 minutes, and confirm seal chamber pressure between 1.2 and 1.8 bar.

## 9.2 Repeat seal failures

If E42 recurs within 30 days, suspect shaft misalignment first, then bearing wear (check E17 history), then dry running. Perform laser alignment before replacing the seal again.

## 9.3 Vibration limits

Alert above 4.5 mm/s RMS and plan maintenance within 7 days. Shut down above 7.1 mm/s RMS. Rising vibration together with repeat E42 faults indicates misalignment.
"""

_FAN_MANUAL = """# T-200 Fan Manual

## 5.2 Fault F2 — Fan stall

1. Lock out and tag out the fan motor per site procedure and verify zero energy.
2. Have qualified personnel inspect the isolated fan and motor using the site-approved procedure.
3. Keep the fan isolated until the fault is resolved and return to service is authorized.
"""

_YAW_MANUAL = """# YD-12 Yaw Drive Manual

## 6.1 Fault Y5 — Yaw brake fault

1. Lock out and tag out the yaw drive per site procedure, secure against movement, and verify zero energy.
2. Have qualified personnel inspect the isolated brake using the site-approved procedure.
3. Keep the drive isolated until the fault is resolved and return to service is authorized.
"""


def _assets() -> list[Row]:
    # Installation dates are fixed synthetic fixtures; SPEC does not prescribe them.
    return [
        dict(zip(SEED_COLUMNS["assets"], values, strict=True))
        for values in (
            (
                "PMP-001",
                "Pump 1",
                "HydroFlow P-300",
                LOCATIONS[0],
                "2020-03-16",
                "P-300 Service Manual",
            ),
            (
                "PMP-002",
                "Pump 2",
                "HydroFlow P-300",
                LOCATIONS[0],
                "2020-03-23",
                "P-300 Service Manual",
            ),
            (
                "PMP-003",
                "Pump 3",
                "HydroFlow P-300",
                LOCATIONS[0],
                "2020-04-06",
                "P-300 Service Manual",
            ),
            (
                "FAN-201",
                "Transformer cooling fan 1",
                "AeroCool T-200",
                LOCATIONS[0],
                "2021-06-14",
                "T-200 Fan Manual",
            ),
            (
                "YAW-W12",
                "Turbine 12 yaw drive",
                "Contoso YD-12",
                LOCATIONS[1],
                "2022-09-12",
                "YD-12 Yaw Drive Manual",
            ),
        )
    ]


def _workorders(seed: int, demo_date: date) -> list[Row]:
    orders: list[Row] = []
    for index, offset in enumerate(range(0, max(0, (demo_date - _E42_START).days), 14)):
        orders.append(
            {
                "wo_id": f"WO-E42-{index + 1:03d}",
                "asset_id": "PMP-003",
                "date": (_E42_START + timedelta(days=offset)).isoformat(),
                "fault_code": "E42",
                "summary": "seal replaced with SK-P300-02",
                "tech_notes": _NOTES[index % len(_NOTES)],
                "parts_used": ["SK-P300-02"],
                "status": "closed",
            }
        )

    rng = random.Random(seed)
    pump_repairs = (
        (
            "E08",
            "Low suction pressure inspected",
            "Suction path checked under the site-approved procedure.",
            [],
        ),
        (
            "E17",
            "Bearing set replaced",
            "Bearing condition reviewed before authorized return to service.",
            ["BRG-6205-P300"],
        ),
        (
            "E31",
            "Motor overcurrent investigated",
            "Electrical checks completed by qualified personnel.",
            [],
        ),
    )
    other_assets = ("PMP-001", "PMP-002", "FAN-201", "YAW-W12")
    for index in range(20):
        asset_id = other_assets[index % len(other_assets)]
        if asset_id.startswith("PMP-"):
            fault, summary, notes, parts = rng.choice(pump_repairs)
        elif asset_id == "FAN-201":
            fault, summary, notes, parts = (
                "F2",
                "Fan motor replaced",
                "Fan stall resolved under the site-approved procedure.",
                ["MTR-T200"],
            )
        else:
            fault, summary, notes, parts = (
                "Y5",
                "Yaw brake pads replaced",
                "Brake inspection completed under the site-approved procedure.",
                ["BRK-YD12-P"],
            )
        ordinal = rng.randint(max(1, demo_date.toordinal() - 180), demo_date.toordinal() - 1)
        orders.append(
            {
                "wo_id": f"WO-OTHER-{index + 1:03d}",
                "asset_id": asset_id,
                "date": date.fromordinal(ordinal).isoformat(),
                "fault_code": fault,
                "summary": summary,
                "tech_notes": notes,
                "parts_used": parts,
                "status": "closed",
            }
        )
    return orders


def _tables(seed: int, demo_date: date) -> dict[str, list[Row]]:
    part_values = (
        ("SK-P300-02", "Mechanical seal kit, P-300", "P-300", "412.00", (0, 1, 0, 4)),
        ("BRG-6205-P300", "Bearing set, P-300", "P-300", "86.00", (2, 0, 0, 6)),
        ("CPL-P300-IN", "Coupling insert, P-300", "P-300", "65.00", (1, 0, 0, 3)),
        ("MTR-T200", "Fan motor, T-200", "T-200", "1240.00", (0, 0, 1, 0)),
        ("BRK-YD12-P", "Yaw brake pad set, YD-12", "YD-12", "530.00", (0, 0, 0, 2)),
    )
    parts: list[Row] = [
        dict(zip(SEED_COLUMNS["parts"], values[:4], strict=True)) for values in part_values
    ]
    stock: list[Row] = [
        {"part_number": part[0], "location": location, "qty": qty}
        for part in part_values
        for location, qty in zip(
            ("TRUCK-12", "TRUCK-15", "DEPOT-A", "DEPOT-B"),
            part[4],
            strict=True,
        )
    ]
    crew: list[Row] = [
        {
            "tech_id": tech_id,
            "tech": name,
            "skills": skills,
            "site": LOCATIONS[location],
            "location_id": location,
            "shift_start": 0,
            "shift_end": 540,
        }
        for tech_id, name, skills, location in (
            ("dana", "Dana Whitfield", ["mechanical", "laser-alignment"], 0),
            ("mei", "Mei Chen", ["mechanical"], 0),
            ("luis", "Luis Ortega", ["electrical"], 1),
        )
    ]
    tomorrow = (demo_date + timedelta(days=1)).isoformat()
    jobs: list[Row] = [
        {
            "job_id": job_id,
            "asset_id": asset_id,
            "work": work,
            "site": LOCATIONS[location],
            "location_id": location,
            "date": tomorrow,
            "minutes": minutes,
            "required_skill": skill,
            "earliest": earliest,
            "latest": latest,
            "initial_tech": tech,
            "initial_start": start,
        }
        for job_id, asset_id, work, location, minutes, skill, earliest, latest, tech, start in (
            (
                "J-501",
                "PMP-003",
                "PMP-003 seal replacement and laser alignment",
                0,
                120,
                "laser-alignment",
                0,
                240,
                None,
                None,
            ),
            (
                "J-502",
                "YAW-W12",
                "YAW-W12 brake inspection",
                1,
                180,
                "mechanical",
                0,
                540,
                "dana",
                0,
            ),
            ("J-503", "FAN-201", "FAN-201 motor check", 0, 90, "electrical", 120, 480, "luis", 120),
            (
                "J-504",
                "PMP-001",
                "PMP-001 quarterly inspection",
                0,
                60,
                "mechanical",
                0,
                540,
                "mei",
                60,
            ),
        )
    ]
    travel: list[Row] = [
        {"from_id": source, "to_id": target, "minutes": minutes}
        for source, row in enumerate(((0, 60, 20), (60, 0, 50), (20, 50, 0)))
        for target, minutes in enumerate(row)
    ]
    vibration: list[Row] = [
        {"asset_id": "PMP-003", "month": f"2026-{month:02d}", "avg": avg, "unit": "mm/s RMS"}
        for month, avg in enumerate((3.3, 3.4, 3.4, 3.9, 4.4, 4.4), start=6)
    ]
    return {
        "assets": _assets(),
        "workorders": _workorders(seed, demo_date),
        "parts": parts,
        "stock": stock,
        "crew": crew,
        "jobs": jobs,
        "travel": travel,
        "vibration": vibration,
    }


def _csv_bytes(table: str, rows: list[Row]) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=SEED_COLUMNS[table], lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow(
            {
                key: json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                if isinstance(value, list)
                else value
                for key, value in row.items()
            }
        )
    return stream.getvalue().encode("utf-8")


def _preflight(root: Path, artifacts: dict[Path, bytes]) -> list[tuple[Path, bytes]]:
    pending = []
    for relative, content in artifacts.items():
        target = root / relative
        if not target.resolve().is_relative_to(root):
            raise ValueError(f"Output target escapes the explicit output root: {target}")
        for parent in (target.parent, *target.parent.parents):
            if (parent.exists() or parent.is_symlink()) and not parent.is_dir():
                raise FileExistsError(f"Output directory is not a directory: {parent}")
            if parent == root:
                break
        if target.exists() or target.is_symlink():
            if not target.is_file() or target.read_bytes() != content:
                raise FileExistsError(f"Refusing to overwrite differing target: {target}")
        else:
            pending.append((target, content))
    return pending


def generate_data(
    *,
    seed: int = 42,
    demo_date: date = DEFAULT_DEMO_DATE,
    output_dir: Path,
) -> Path:
    """Return the resolved output root after generating seed CSVs and three manuals.

    All target paths are checked before any directory/file creation. Existing identical
    files are untouched; differing targets raise FileExistsError, never overwrite.
    The demo date must have a representable preceding day and following day.
    """
    if demo_date == date.max:
        raise ValueError("demo_date must precede date.max so tomorrow is representable")
    if demo_date == date.min:
        raise ValueError("demo_date must follow date.min so work orders can precede it")
    root = Path(output_dir).resolve()
    tables = _tables(seed, demo_date)
    artifacts = {
        Path("seed") / f"{table}.csv": _csv_bytes(table, tables[table]) for table in SEED_COLUMNS
    }
    for filename, manual in (
        ("P-300.md", _PUMP_MANUAL),
        ("T-200.md", _FAN_MANUAL),
        ("YD-12.md", _YAW_MANUAL),
    ):
        artifacts[Path("manuals") / filename] = f"{manual.rstrip()}\n\n{_DISCLAIMER}\n".encode()
    pending = _preflight(root, artifacts)
    for target, content in pending:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as handle:
            handle.write(content)
    return root


def _iso_date(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("expected a valid YYYY-MM-DD date") from error
    if parsed.isoformat() != value:
        raise argparse.ArgumentTypeError("expected a valid YYYY-MM-DD date")
    return parsed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--demo-date", type=_iso_date, default=DEFAULT_DEMO_DATE)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        root = generate_data(seed=args.seed, demo_date=args.demo_date, output_dir=args.output_dir)
    except (OSError, ValueError) as error:
        parser.exit(2, f"error: {error}\n")
    print(f"Synthetic data ready: {root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
