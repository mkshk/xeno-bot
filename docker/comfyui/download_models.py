#!/usr/bin/env python3
"""Download ComfyUI model files listed in config/comfyui_models.yaml.

Uses only the standard library so it can run in a small python image.
Supports resuming partial downloads and skips files that already exist.
"""
import argparse
import os
import sys
import urllib.request
from pathlib import Path


def parse_manifest(path: Path) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("- target:"):
            current = {"target": line.split(":", 1)[1].strip().strip("'\"")}
            entries.append(current)
        elif current is not None and line.startswith("url:"):
            current["url"] = line.split(":", 1)[1].strip().strip("'\"")
        elif current is not None and line.startswith("size_mb:"):
            current["size_mb"] = line.split(":", 1)[1].strip()
    return [e for e in entries if e.get("target") and e.get("url")]


def download(entry: dict[str, str], models_dir: Path, token: str | None) -> bool:
    target = models_dir / entry["target"]
    if target.exists() and target.stat().st_size > 1024 * 1024:
        print(f"[skip] {entry['target']} already present ({target.stat().st_size // (1024 * 1024)} MB)", flush=True)
        return True
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_suffix(target.suffix + ".part")
    existing = part.stat().st_size if part.exists() else 0
    headers = {"User-Agent": "xeno-model-downloader/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if existing > 0:
        headers["Range"] = f"bytes={existing}-"
    req = urllib.request.Request(entry["url"], headers=headers)
    print(f"[get ] {entry['target']} ({(entry.get('size_mb') or '?')} MB)", flush=True)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            mode = "ab" if (existing > 0 and resp.status == 206) else "wb"
            if mode == "wb":
                existing = 0
            total = int(resp.headers.get("Content-Length") or 0) + existing
            done = existing
            next_report = 0
            with open(part, mode) as out:
                while True:
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    done += len(chunk)
                    if total and done >= next_report:
                        pct = min(100, int(done * 100 / total))
                        print(f"       {entry['target']}: {pct}% ({done // (1024 * 1024)}/{total // (1024 * 1024)} MB)", flush=True)
                        next_report = done + max(total // 10, 1)
        part.replace(target)
        print(f"[done] {entry['target']}", flush=True)
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[fail] {entry['target']}: {exc}", file=sys.stderr, flush=True)
        return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", default="/manifest/comfyui_models.yaml")
    parser.add_argument("--models-dir", default="/models")
    parser.add_argument("--only", default="", help="Comma-separated substrings to filter targets")
    args = parser.parse_args()
    entries = parse_manifest(Path(args.manifest))
    only = [s.strip() for s in args.only.split(",") if s.strip()]
    if only:
        entries = [e for e in entries if any(o in e["target"] for o in only)]
    token = os.environ.get("HF_TOKEN") or None
    ok = True
    for entry in entries:
        ok = download(entry, Path(args.models_dir), token) and ok
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
