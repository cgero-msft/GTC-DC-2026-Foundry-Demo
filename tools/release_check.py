"""Check/export only source files; never include private state or dump a finding's value."""

from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
EXCLUDED = {".git", ".azure", ".runtime", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache", "build", "dist"}
DENIED_SUFFIXES = {".pem", ".key", ".pfx", ".p12", ".db", ".blob", ".wav", ".mp4", ".log", ".zip"}
IMAGE_DIRECTORY = ("docs", "images")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
EXTENSIONS = {".py", ".json", ".jsonl", ".yaml", ".yml", ".bicep", ".md", ".toml", ".txt", ".csv", ".html", ".css", ".js", ".cjs", ".ps1", ".sh", ".xml"}
PATTERNS = {
    "private_windows_home": re.compile(r"(?i)[a-z]:[\\/]+Users[\\/]+[^\s\\/'\"]+"),
    "private_unix_home": re.compile(r"/(?:Users|home)/[a-zA-Z0-9_.-]+/"),
    "private_key_material": re.compile(r"(?m)^-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    "github_token": re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})\b"),
    "jwt_token": re.compile(r"\beyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\b"),
    "literal_secret_assignment": re.compile(r"(?i)(?:api[_-]?key|client[_-]?secret|password|access[_-]?token)[\"']?\s*[:=]\s*[\"'][A-Za-z0-9_+/=-]{24,}[\"']"),
    "signed_url_secret": re.compile(r"(?i)[?&](?:sig|access_token|api-key)=[A-Za-z0-9%_+/=-]{24,}"),
    "bound_subscription_resource": re.compile(r"(?i)/subscriptions/(?!00000000-0000-0000-0000-0000000000[0-9a-f]{2}/)[0-9a-f]{8}-[0-9a-f-]{27}/"),
}


def included(path, root):
    relative = path.relative_to(root)
    if any(part in EXCLUDED or part.endswith(".egg-info") or part.startswith(".venv-") for part in relative.parts):
        return False
    return relative.parts[:2] not in {(".foundry", "results"), ("data", "cache")}


def source_files(root):
    def failed(error):
        raise error

    for current, directories, names in os.walk(root, followlinks=False, onerror=failed):
        directory = Path(current)
        keep = []
        for name in sorted(directories):
            path = directory / name
            if not included(path, root):
                continue
            if path.is_symlink() or path.is_junction():
                yield path
            else:
                keep.append(name)
        directories[:] = keep
        for name in sorted(names):
            path = directory / name
            if included(path, root):
                yield path


def scan(root):
    findings, files = [], []
    for path in source_files(root):
        name = path.relative_to(root).as_posix()
        if path.is_symlink() or path.is_junction():
            findings.append({"file": name, "kind": "linked_source"})
            continue
        files.append(path)
        if (path.name.startswith(".env") and path.name != ".env.example") or path.suffix.casefold() in DENIED_SUFFIXES:
            findings.append({"file": name, "kind": "private_or_generated_file"})
            continue
        if path.suffix.casefold() == ".png" and path.relative_to(root).parts[:2] == IMAGE_DIRECTORY:
            if not path.read_bytes().startswith(PNG_SIGNATURE):
                findings.append({"file": name, "kind": "unexpected_binary"})
            continue
        if path.suffix not in EXTENSIONS and path.name not in {"LICENSE", "Dockerfile", ".gitignore", ".gitattributes", ".dockerignore", ".env.example", ".agentignore"}:
            findings.append({"file": name, "kind": "unreviewed_file_type"})
            continue
        try:
            content = path.read_text("utf-8-sig")
        except UnicodeError:
            findings.append({"file": name, "kind": "unexpected_binary"})
            continue
        for kind, pattern in PATTERNS.items():
            for match in pattern.finditer(content):
                findings.append({"file": name, "line": content.count("\n", 0, match.start()) + 1, "kind": kind})
    return files, findings


def build_archive(root, destination):
    destination = destination.resolve()
    if not destination.is_relative_to(root / ".runtime"):
        raise ValueError("Release archives must be placed under this repository's ignored .runtime directory.")
    files, findings = scan(root)
    if findings:
        raise ValueError("Release check has findings; no archive was created.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("xb") as output, ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        for path in files:
            archive.write(path, path.relative_to(root).as_posix())
    with ZipFile(destination) as archive:
        if archive.testzip() is not None or any(any(part in EXCLUDED for part in Path(name).parts) for name in archive.namelist()):
            raise RuntimeError("Archive integrity/private-state exclusion failed; do not share it.")
    return len(files)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="Create a source-only ZIP under .runtime after a clean scan.")
    args = parser.parse_args(argv)
    files, findings = scan(ROOT)
    result = {"publishable_files": len(files), "findings": findings,
              "private_state_excluded": sorted(EXCLUDED),
              "scope": "Source-tree hygiene, not a guarantee against every possible secret format. Never git-add ignored state or credentials."}
    if args.archive and not findings:
        result["archive_files"] = build_archive(ROOT, args.archive)
        result["archive"] = str(args.archive)
    print(json.dumps(result, indent=2))
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
