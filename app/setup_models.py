"""Model provisioning CLI, run inside the API image.

    python -m app.setup_models ollama [--only qwen3:8b,bge-m3]
    python -m app.setup_models check

`ollama` pulls every Ollama model referenced by config/models.yaml through the
running Ollama server's HTTP API, so there is exactly one Ollama process that
owns the models directory. ComfyUI weights are downloaded separately by
docker/comfyui/download_models.py (see the `comfyui-models` compose service).
`check` verifies that every ComfyUI file the registry needs has a download
entry in config/comfyui_models.yaml.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Iterable

import httpx
import yaml

from app.core.config import settings
from app.models.registry import ModelRegistry

MANIFEST_PATH = Path(__file__).resolve().parents[1] / "config" / "comfyui_models.yaml"


def ollama_models(registry: ModelRegistry) -> list[str]:
    """Unique Ollama model tags the registry needs, in registry order."""
    seen: dict[str, None] = {}
    for spec in registry.list():
        if spec.backend == "ollama":
            seen.setdefault(spec.model or spec.id, None)
    return list(seen)


def comfyui_files(registry: ModelRegistry) -> set[str]:
    """Basenames of every ComfyUI weight file referenced by the registry."""
    return {name for spec in registry.list() if spec.backend == "comfyui" for name in spec.files.values()}


def manifest_files(manifest_path: Path = MANIFEST_PATH) -> set[str]:
    data = yaml.safe_load(manifest_path.read_text()) or {}
    return {Path(entry["target"]).name for entry in data.get("models", [])}


def missing_downloads(registry: ModelRegistry, manifest_path: Path = MANIFEST_PATH) -> set[str]:
    return comfyui_files(registry) - manifest_files(manifest_path)


def pull_ollama(
    models: Iterable[str],
    base_url: str | None = None,
    transport: httpx.BaseTransport | None = None,
    out=sys.stdout,
) -> list[str]:
    """Pull models through Ollama's /api/pull. Returns the models that failed."""
    failed: list[str] = []
    with httpx.Client(base_url=(base_url or settings.ollama_base_url).rstrip("/"), timeout=None, transport=transport) as client:
        for name in models:
            print(f"[pull] {name}", file=out, flush=True)
            last_status = ""
            error = ""
            try:
                with client.stream("POST", "/api/pull", json={"model": name, "stream": True}) as resp:
                    if resp.status_code >= 400:
                        resp.read()
                        error = f"HTTP {resp.status_code}: {resp.text[:200]}"
                    else:
                        for line in resp.iter_lines():
                            if not line.strip():
                                continue
                            event = json.loads(line)
                            if event.get("error"):
                                error = str(event["error"])
                                break
                            status = event.get("status", "")
                            if status and status != last_status:
                                print(f"       {name}: {status}", file=out, flush=True)
                                last_status = status
            except httpx.HTTPError as exc:
                error = str(exc)
            if error or last_status != "success":
                print(f"[fail] {name}: {error or 'pull ended with status ' + repr(last_status)}", file=out, flush=True)
                failed.append(name)
            else:
                print(f"[done] {name}", file=out, flush=True)
    return failed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.setup_models")
    sub = parser.add_subparsers(dest="command", required=True)
    pull = sub.add_parser("ollama", help="Pull the registry's Ollama models into the running Ollama server")
    pull.add_argument("--only", default="", help="Comma-separated model tags to pull instead of all")
    sub.add_parser("check", help="Verify every ComfyUI weight in the registry has a download entry")
    sub.add_parser("list", help="Print the Ollama tags the registry needs")
    args = parser.parse_args(argv)

    registry = ModelRegistry(Path(settings.models_config_path))
    if args.command == "list":
        print("\n".join(ollama_models(registry)))
        return 0
    if args.command == "check":
        missing = missing_downloads(registry)
        if missing:
            print("No download entry in config/comfyui_models.yaml for: " + ", ".join(sorted(missing)))
            return 1
        print("All ComfyUI model files have download entries.")
        return 0
    wanted = ollama_models(registry)
    only = [s.strip() for s in args.only.split(",") if s.strip()]
    if only:
        wanted = only
    failed = pull_ollama(wanted)
    if failed:
        print("Failed: " + ", ".join(failed))
        return 1
    print(f"Pulled {len(wanted)} Ollama model(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
