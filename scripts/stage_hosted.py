"""Allowlisted hosted code package; no data, environment files, or release packets."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _safe(path: Path) -> None:
    if not path.is_relative_to(ROOT) or any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError("Hosted staging accepts only in-repository non-symlink paths")


def stage_hosted(*, apply: bool = False) -> dict:
    if type(apply) is not bool:
        raise ValueError("Hosted staging requires an explicit boolean")
    stage = ROOT / "build" / "hosted"
    _safe(stage)
    sources = {
        Path("main.py"): ROOT / "src" / "hosted" / "main.py",
        Path("requirements.txt"): ROOT / "src" / "hosted" / "requirements.txt",
    }
    for package in ("field_agent", "diagnosis_cache"):
        directory = ROOT / "src" / package
        _safe(directory)
        if not directory.is_dir():
            raise ValueError("Required hosted source package is absent")
        for source in sorted(directory.rglob("*.py")):
            if not any(part.startswith(".") or part == "__pycache__"
                       for part in source.relative_to(directory).parts):
                sources[Path(package) / source.relative_to(directory)] = source
    sources[Path("field_agent") / "instructions.md"] = ROOT / "src" / "field_agent" / "instructions.md"
    sources[Path("diagnosis_cache") / "demo_config.json"] = ROOT / "src" / "diagnosis_cache" / "demo_config.json"
    contents = {}
    digest = hashlib.sha256()
    for relative, source in sorted(sources.items()):
        _safe(source)
        data = source.read_bytes()
        contents[relative] = data
        digest.update(relative.as_posix().encode() + b"\0" + data + b"\0")
    if stage.exists():
        for path in stage.rglob("*"):
            _safe(path)
            if path.is_file() and path.relative_to(stage) not in sources:
                raise ValueError("Unexpected file in hosted stage; use a clean checkout, no deletion attempted")
    if apply:
        for relative, data in contents.items():
            destination = stage / relative
            _safe(destination)
            destination.parent.mkdir(parents=True, exist_ok=True)
            if not destination.exists() or destination.read_bytes() != data:
                destination.write_bytes(data)
        if any((stage / relative).read_bytes() != data for relative, data in contents.items()):
            raise ValueError("Hosted source changed during staging")
    return {"mode": "staged" if apply else "plan", "files": len(contents),
            "sha256": digest.hexdigest(), "directory": str(stage.relative_to(ROOT))}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Write the allowlisted hosted package")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(stage_hosted(apply=args.apply), sort_keys=True))
    except (OSError, ValueError):
        parser.exit(1, "Hosted staging failed; no data or secret files are allowed.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
