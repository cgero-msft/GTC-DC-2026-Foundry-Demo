"""One online beat-0 mechanics proof; not F1/offline acceptance or other V31 items.

Use the primary project Python, with --sdk-root pointing at the existing isolated
SDK-2.5 test root and --snapshot at the frozen canonical snapshot. Raw captures
stay under --evidence-root (default stage8/v31); only summary.json is shareable.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from urllib.request import ProxyHandler, build_opener

ROOT = Path(__file__).resolve().parents[1]
# Prefer this worktree over an editable installation of another checkout.
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from field_agent.floor_agent import FLOOR_INSTRUCTIONS, run_floor
from local_runtime.metrics import read_floor_memory as read_memory
from scripts.local_rehearsal import COLD


def write(path, value):
    with path.open("x", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2, ensure_ascii=False, default=str)


def safety_reasons(reading):
    reasons = []
    committed, limit = reading.get("committed_bytes"), reading.get("commit_limit_bytes")
    if committed is None or limit is None or limit <= 0:
        reasons.append("actual_commit_unavailable")
    elif committed / limit > 0.95:
        reasons.append("actual_commit_over_95_percent")
    free = reading.get("gpu_free_bytes")
    if free is None:
        reasons.append("gpu_free_unavailable")
    elif free < 1024**3:
        reasons.append("gpu_free_under_1_GiB")
    return reasons


def fresh_directory(root):
    root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    version = 1
    while True:
        directory = root / f"contoso-field-agent_floor-proof_v{version}_{stamp}"
        try:
            directory.mkdir()
            return directory
        except FileExistsError:
            version += 1


class OwnedServer:
    """Keep exact Popen ownership and creation-bound child handles; never kill by name."""

    def __init__(self, sdk_root, directory, variant):
        self.sdk_root, self.directory, self.variant = sdk_root, directory, variant
        self.process = None
        self.owned = {}
        self.samples, self.unsafe = [], []
        self.done = threading.Event()
        self.lock = threading.Lock()
        self.ready = None

    def send(self, value):
        with self.lock:
            if self.process is None and value.get("action") == "stop":
                self.done.set()
                return
            if self.process is not None and self.process.poll() is None:
                self.process.stdin.write(json.dumps(value) + "\n")
                self.process.stdin.flush()

    def track(self):
        import psutil

        if self.process is None:
            return
        try:
            parent = psutil.Process(self.process.pid)
            for child in [parent, *parent.children(recursive=True)]:
                self.owned.setdefault((child.pid, child.create_time()), child)
        except psutil.NoSuchProcess:
            pass

    def observed_status(self):
        if self.unsafe:
            return {"readiness": "BLOCKED", "reason": "Local model stopped by safety protection (" +
                    ", ".join(self.unsafe) + "). No automatic restart was attempted."}
        if self.done.is_set() or self.process is None or self.process.poll() is not None or not self.ready:
            return {"readiness": "BLOCKED", "reason": "The owned local model process is not running. No automatic restart was attempted."}
        try:
            with build_opener(ProxyHandler({})).open(self.ready["endpoint"] + "/v1/models", timeout=1) as response:
                models = json.load(response)
            if self.variant not in {row["id"] for row in models["data"]}:
                raise ValueError("Owned model is absent from the endpoint")
        except (OSError, ValueError, KeyError, TypeError):
            return {"readiness": "BLOCKED", "reason": "The owned local model endpoint is unavailable. No automatic restart was attempted."}
        return {"readiness": "READY", "reason": ""}

    def sample(self):
        self.track()
        reading = read_memory(pid=self.ready["pid"] if self.ready else None)
        self.samples.append(reading)
        reasons = safety_reasons(reading)
        if reasons and not self.done.is_set():
            self.unsafe = reasons
            self.send({"action": "stop"})
        return reading

    def monitor(self):
        while not self.done.wait(1):
            self.sample()
            if self.unsafe:
                # First request orderly unload; only terminate our process if it stalls.
                try:
                    self.process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    self.terminate_owned()
                return

    def preload_memory(self):
        observations = []
        unavailable = {"actual_commit_unavailable", "gpu_free_unavailable"}
        try:
            for attempt in range(1, 4):
                if self.done.is_set() or self.unsafe:
                    self.unsafe = self.unsafe or ["operator_cancelled"]
                    raise RuntimeError("Memory safety stop before model load")
                reading = read_memory()
                reasons = safety_reasons(reading)
                measured_unsafe = bool(set(reasons) - unavailable)
                decision = ("stop_measured_limit" if measured_unsafe else "valid_safe" if not reasons
                            else "stop_unavailable" if attempt == 3 else "retry_missing_observation")
                observation = {"attempt": attempt, "reading": reading,
                               "guard_reasons": reasons, "decision": decision}
                observations.append(observation)
                write(self.directory / f"preload-observation-{attempt}.json", observation)
                if self.done.is_set() or self.unsafe:
                    self.unsafe = self.unsafe or ["operator_cancelled"]
                    raise RuntimeError("Memory safety stop before model load")
                if not reasons:
                    self.samples.append(reading)
                    return reading
                if measured_unsafe or attempt == 3:
                    if measured_unsafe:
                        self.samples.append(reading)
                    self.unsafe = reasons
                    raise RuntimeError("Memory safety stop before model load")
                if self.done.wait(10):
                    self.unsafe = ["operator_cancelled"]
                    raise RuntimeError("Memory safety stop before model load")
            raise RuntimeError("No valid pre-load observation")
        finally:
            write(self.directory / "preload-observations.json", observations)

    def start(self):
        initial = self.preload_memory()
        self.log = (self.directory / "worker-stdio.log").open("x", encoding="utf-8")
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        self.process = subprocess.Popen([
            str(self.sdk_root / ".venv" / "Scripts" / "python.exe"), "-B",
            str(ROOT / "scripts" / "floor_sdk_server.py"),
            "--sdk-root", str(self.sdk_root), "--directory", str(self.directory),
            "--variant", self.variant,
        ], cwd=ROOT, env=env, stdin=subprocess.PIPE, stdout=self.log, stderr=self.log,
            text=True, encoding="utf-8")
        self.track()
        self.send({"action": "start"})
        self.thread = threading.Thread(target=self.monitor, daemon=True)
        self.thread.start()
        until = monotonic() + 180
        while not (self.directory / "ready.json").exists():
            if (self.directory / "worker-error.json").exists():
                raise RuntimeError((self.directory / "worker-error.json").read_text("utf-8"))
            if self.process.poll() is not None or monotonic() > until or self.unsafe:
                raise RuntimeError("SDK worker did not become ready safely")
            self.done.wait(0.2)
        self.ready = json.loads((self.directory / "ready.json").read_text("utf-8"))
        self.track()
        endpoint = self.ready["endpoint"]
        with build_opener(ProxyHandler({})).open(endpoint + "/v1/models", timeout=10) as response:
            models = json.load(response)
        if self.variant not in {row["id"] for row in models["data"]}:
            raise RuntimeError("Owned SDK health/model verification failed")
        self.ready["health"] = {"responsive": True, "model_verified": True}
        self.ready["memory_before_load"] = initial
        self.ready["memory_loaded"] = self.sample()
        if self.unsafe:
            raise RuntimeError("Memory safety stop after model load")
        self.send({"action": "count", "instructions": FLOOR_INSTRUCTIONS})
        until = monotonic() + 30
        while not (self.directory / "instruction-tokens.json").exists():
            if self.process.poll() is not None or monotonic() > until or self.unsafe:
                raise RuntimeError("Instruction token preflight did not finish safely")
            self.done.wait(0.2)
        tokens = json.loads((self.directory / "instruction-tokens.json").read_text("utf-8"))
        if tokens.get("preflight", {}).get("prompt_tokens", 0) > 300:
            raise RuntimeError("Floor instruction resource exceeds 300-token bound")
        self.ready["instruction_tokens"] = tokens
        return self.ready

    def terminate_owned(self):
        for child in reversed(list(self.owned.values())):
            if child.is_running():
                child.terminate()

    def close(self):
        import psutil

        self.done.set()
        if hasattr(self, "thread"):
            self.thread.join(timeout=15)
        self.track()
        forced = False
        if self.process is not None:
            try:
                self.send({"action": "stop"})
                self.process.stdin.close()
                self.process.wait(timeout=60)
            except (OSError, subprocess.TimeoutExpired):
                forced = True
                self.terminate_owned()
                self.process.wait(timeout=15)
        remaining = [child for child in self.owned.values() if child.is_running()]
        if remaining:
            forced = True
            for child in remaining:
                child.terminate()
            psutil.wait_procs(remaining, timeout=15)
        if hasattr(self, "log"):
            self.log.close()
        endpoint_closed = None
        if self.ready:
            from urllib.parse import urlsplit

            endpoint = urlsplit(self.ready["endpoint"])
            with socket.socket() as probe:
                probe.settimeout(2)
                endpoint_closed = probe.connect_ex((endpoint.hostname, endpoint.port)) != 0
        receipt = {
            "popen_pid": self.process.pid if self.process else None,
            "returncode": self.process.returncode if self.process else None,
            "owned_processes": [{"pid": pid, "created": created, "exited": not child.is_running()}
                                for (pid, created), child in self.owned.items()],
            "forced_termination": forced, "endpoint_closed": endpoint_closed,
            "safety_stop": self.unsafe,
        }
        write(self.directory / "memory.json", self.samples)
        write(self.directory / "ownership-cleanup.json", receipt)
        return receipt


async def prove(sdk_root, snapshot, evidence_root):
    directory = fresh_directory(evidence_root)
    sources = [ROOT / "src" / "field_agent" / name for name in (
        "floor_agent.py", "clients.py", "tools_registry.py",
    )] + [ROOT / "scripts" / "floor_proof.py", ROOT / "scripts" / "floor_sdk_server.py"]
    sources += [snapshot / name for name in ("field.db", "manuals.db", "snapshot.json")]
    hashes = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in sources}
    write(directory / "source-hashes.json", hashes)
    result = {"scope": "V31 item 2 only; online mechanics, NOT F1/offline acceptance",
              "started_at": datetime.now(UTC).isoformat(), "attempts": [],
              "downloads_or_installs": [], "model": None}
    for variant in ("qwen2.5-0.5b-instruct-generic-gpu:4",
                    "qwen2.5-0.5b-instruct-generic-cpu:4"):
        rung = directory / ("webgpu" if "-gpu:" in variant else "cpu")
        rung.mkdir()
        server = OwnedServer(sdk_root, rung, variant)
        attempt = {"variant": variant}
        result["attempts"].append(attempt)
        try:
            ready = await asyncio.to_thread(server.start)
            write(rung / "verified-ready.json", ready)
            write(rung / "hypothesis-before-run.json", {
                "at": datetime.now(UTC).isoformat(),
                "hypothesis": "Cached small Foundry Local model selects a native canonical tool.",
                "prediction": "Beat 0 returns a real SQLite-backed result and verified display.",
                "consequence": "On success stop item 2; on product failure record and try CPU.",
                "question": COLD,
            })
            with (rung / "events.jsonl").open("x", encoding="utf-8") as events:
                def event(value):
                    events.write(json.dumps(value, ensure_ascii=False) + "\n")
                    events.flush()

                async with asyncio.timeout(180):
                    turn = await run_floor(
                        base_url=ready["endpoint"] + "/v1", model=variant,
                        snapshot=snapshot, question=COLD, on_event=event,
                    )
            write(rung / "private-turn.json", turn)
            attempt.update(mechanics_pass=turn["mechanics_pass"], error=turn["error"],
                           tool_names=[call["name"] for call in turn["calls"]],
                           total_seconds=turn["total_seconds"],
                           verified_visible_lines=turn["verified_visible_lines"],
                           scores=turn["scores"], load_seconds=ready["load_seconds"],
                           instruction_tokens=ready["instruction_tokens"])
            if turn["mechanics_pass"]:
                result["model"] = variant
        except Exception as exc:  # noqa: BLE001 - persist evidence and clean up each owned rung.
            attempt["failure"] = {"type": type(exc).__name__, "message": str(exc)}
        finally:
            attempt["cleanup"] = await asyncio.to_thread(server.close)
        if result["model"] or attempt["cleanup"]["safety_stop"]:
            break
    result["completed_at"] = datetime.now(UTC).isoformat()
    result["source_hashes_unchanged"] = all(
        hashlib.sha256(Path(path).read_bytes()).hexdigest() == digest
        for path, digest in hashes.items()
    )
    write(directory / "private-result.json", result)
    summary = {
        "scope": result["scope"], "mechanics_pass": bool(result["model"]),
        "model": result["model"], "attempts": [{
            key: value for key, value in attempt.items()
            if key not in {"error", "failure", "verified_visible_lines"}
        } for attempt in result["attempts"]],
        "source_hashes_unchanged": result["source_hashes_unchanged"],
        "downloads_or_installs": [],
        "limitations": "No adapter-off cold proof; no F1/F3/F4 claim; no model prose displayed.",
    }
    write(directory / "summary.json", summary)
    print(json.dumps({"evidence": str(directory), "mechanics_pass": bool(result["model"]),
                      "model": result["model"]}))
    return 0 if result["model"] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sdk-root", required=True, type=Path)
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument("--evidence-root", type=Path, default=ROOT / "stage8" / "v31")
    args = parser.parse_args()
    return asyncio.run(prove(args.sdk_root.resolve(), args.snapshot.resolve(),
                             args.evidence_root.resolve()))


if __name__ == "__main__":
    raise SystemExit(main())
