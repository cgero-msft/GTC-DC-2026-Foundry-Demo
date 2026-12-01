"""Repository-owned SDK 2.5 configuration, shared by preparation and owned workers."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
SDK_ROOT = ROOT / ".runtime" / "sdk"
CHAT_VARIANT = "qwen2.5-7b-instruct-generic-gpu:4"
SPEECH_VARIANT = "openai-whisper-small-generic-cpu:4"


def isolated_config(sdk, web_url=None, *, sdk_root=SDK_ROOT):
    root = Path(sdk_root).resolve()
    if not root.is_relative_to(ROOT) or any(p.is_symlink() or p.is_junction() for p in (root, *root.parents)):
        raise ValueError("SDK cache must be an unlinked directory inside this repository.")
    directories = {key: root / name for key, name in (
        ("app_data_dir", "sdk-data"), ("model_cache_dir", "model-cache"), ("logs_dir", "sdk-logs"))}
    for path in directories.values():
        path.mkdir(parents=True, exist_ok=True)
    if web_url:
        parsed = urlsplit(web_url)
        if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or not parsed.port or parsed.username or parsed.query:
            raise ValueError("SDK web service must bind an explicit loopback port.")
    config = sdk.Configuration(app_name="gtc-dc-foundry-demo", **{key: str(path) for key, path in directories.items()},
        web=sdk.Configuration.WebService(urls=web_url) if web_url else None,
        disable_nonessential_telemetry=True, use_shared_host=False)
    config.validate()
    return config


def model_row(model):
    runtime = model.info.runtime
    return {"id": model.id, "alias": model.alias,
            "ep": runtime.execution_provider if runtime else None,
            "device": str(runtime.device_type) if runtime else None,
            "fileSizeMb": model.info.file_size_mb,
            "supportsToolCalling": model.info.supports_tool_calling,
            "is_cached": model.is_cached, "is_loaded": model.is_loaded}
