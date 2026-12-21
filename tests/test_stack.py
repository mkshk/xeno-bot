"""Static checks on the docker stack, so `docker compose up` works on first try.

These never start containers. The `docker compose config` test runs only when
the docker CLI is available.
"""
from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from app.models.registry import ModelRegistry
from app.setup_models import missing_downloads

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
SERVICES = COMPOSE["services"]
LONG_RUNNING = {name: svc for name, svc in SERVICES.items() if "setup" not in svc.get("profiles", [])}
SECRET_VARS = ("POSTGRES_PASSWORD", "JWT_SECRET", "S3_ACCESS_KEY", "S3_SECRET_KEY")
DUMMY_ENV = {
    "XENO_DATA_DIR": "/srv/xeno-data",
    "POSTGRES_PASSWORD": "p",
    "JWT_SECRET": "j",
    "S3_ACCESS_KEY": "a",
    "S3_SECRET_KEY": "s",
}


def _healthcheck_cmd(svc: dict) -> str:
    test = svc["healthcheck"]["test"]
    return " ".join(test) if isinstance(test, list) else test


def test_expected_services_present():
    assert {"postgres", "ollama", "comfyui", "seaweedfs", "ocr", "api"} <= set(LONG_RUNNING)
    assert {"ollama-models", "comfyui-models"} <= set(SERVICES) - set(LONG_RUNNING)


@pytest.mark.parametrize("name", sorted(LONG_RUNNING))
def test_long_running_services_are_supervised(name):
    svc = LONG_RUNNING[name]
    assert svc.get("restart") == "unless-stopped"
    assert "healthcheck" in svc, f"{name} has no healthcheck"
    assert svc.get("logging", {}).get("options", {}).get("max-size"), f"{name} logs are not rotated"


def test_no_named_volumes_all_state_under_data_dir():
    assert "volumes" not in COMPOSE, "state must live in XENO_DATA_DIR bind mounts, not named volumes"
    for name, svc in SERVICES.items():
        for mount in svc.get("volumes", []):
            source = mount.split(":", 1)[0]
            assert source.startswith("${XENO_DATA_DIR") or source.startswith("./"), f"{name}: {mount}"
            if source.startswith("./"):
                assert (ROOT / source).exists(), f"{name} mounts missing path {source}"


def test_ollama_and_models_share_one_directory():
    mounts = [m for m in SERVICES["ollama"]["volumes"]]
    assert mounts == ["${XENO_DATA_DIR}/ollama:/root/.ollama"]
    assert not (ROOT / "docker-compose.ollama.yml").exists(), "a second ollama container would race on the models dir"


def test_ollama_healthcheck_uses_binary_in_image():
    cmd = _healthcheck_cmd(SERVICES["ollama"])
    assert "curl" not in cmd and "wget" not in cmd, "ollama/ollama ships neither curl nor wget"
    assert "ollama" in cmd


@pytest.mark.parametrize("name", ["api", "comfyui", "ocr"])
def test_curl_healthchecks_have_curl_installed(name):
    svc = SERVICES[name]
    if "curl" not in _healthcheck_cmd(svc):
        pytest.skip("no curl in healthcheck")
    dockerfile = ROOT / svc["build"]["dockerfile"]
    assert re.search(r"apt-get install[^\n]*(\\\n[^\n]*)*\bcurl\b", dockerfile.read_text()), f"{dockerfile} lacks curl"


def test_gpu_services_reserve_nvidia_devices():
    for name in ("ollama", "comfyui"):
        devices = SERVICES[name]["deploy"]["resources"]["reservations"]["devices"]
        assert devices[0]["driver"] == "nvidia" and "gpu" in devices[0]["capabilities"]


def test_secrets_have_no_baked_in_defaults():
    text = (ROOT / "docker-compose.yml").read_text()
    for var in SECRET_VARS:
        assert not re.search(r"\$\{" + var + r":-", text), f"{var} has a hard-coded fallback in compose"
    example = dict(
        line.split("=", 1) for line in (ROOT / ".env.example").read_text().splitlines() if re.match(r"^[A-Z_]+=", line)
    )
    for var in SECRET_VARS:
        assert example.get(var, "") == "", f".env.example must not ship a real {var}"


def test_every_required_compose_variable_is_documented():
    text = (ROOT / "docker-compose.yml").read_text()
    example = (ROOT / ".env.example").read_text()
    for var in set(re.findall(r"\$\{([A-Z_][A-Z0-9_]*)", text)):
        assert re.search(rf"^{var}=", example, re.M), f"{var} used in compose but missing from .env.example"


def test_api_waits_for_stateful_dependencies_only():
    deps = SERVICES["api"]["depends_on"]
    for name in ("postgres", "seaweedfs", "ollama"):
        assert deps[name]["condition"] == "service_healthy"
    for name in ("comfyui", "ocr"):
        assert deps[name]["condition"] == "service_started", f"{name} warm-up must not block the UI"


def test_seaweedfs_entrypoint_uses_only_valid_flags():
    # Flags verified against `weed server -h` for chrislusf/seaweedfs:3.80.
    valid = {
        "ip", "ip.bind", "dir", "master.dir", "master.volumeSizeLimitMB", "volume.max",
        "filer", "s3", "s3.port", "s3.config", "logtostderr",
    }
    script = (ROOT / "docker" / "seaweedfs" / "entrypoint.sh").read_text()
    flags = set(re.findall(r"\s-([a-zA-Z][\w.]*)(?:=|\s|\\)", script.split("exec weed", 1)[1]))
    assert flags <= valid, f"unknown weed flags: {flags - valid}"
    assert "S3_SECRET_KEY" in script and "xeno-secret-key" not in script


def test_ocr_image_installs_multipart():
    service = (ROOT / "services" / "ocr" / "main.py").read_text()
    dockerfile = (ROOT / "docker" / "ocr" / "Dockerfile").read_text()
    if "UploadFile" in service or "File(" in service:
        assert "python-multipart" in dockerfile


def test_dockerfile_copy_sources_are_committed():
    dockerfile = (ROOT / "Dockerfile").read_text()
    ignored = subprocess.run(
        ["git", "check-ignore", "--no-index", *[m for m in re.findall(r"^COPY (\S+)", dockerfile, re.M)]],
        cwd=ROOT, capture_output=True, text=True,
    ).stdout.split()
    assert ignored == [], f"Dockerfile copies gitignored paths: {ignored}"
    alembic = (ROOT / "alembic.ini").read_text()
    url = re.search(r"^sqlalchemy.url\s*=\s*(\S+)", alembic, re.M).group(1)
    assert "@" not in url, "alembic.ini must not embed DB credentials"


# Third-party import name -> distribution that provides it.
_DIST_FOR = {"jwt": "pyjwt", "yaml": "pyyaml", "pynvml": "nvidia-ml-py", "botocore": "boto3", "pydantic_settings": "pydantic-settings"}


def _third_party_imports(*dirs: str) -> set[str]:
    import sys

    stdlib = set(sys.stdlib_module_names)
    found: set[str] = set()
    for d in dirs:
        for path in (ROOT / d).rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    names = [node.module]
                else:
                    continue
                found |= {n.split(".")[0] for n in names}
    return {n for n in found if n not in stdlib and n not in {"app", "__future__"}}


def test_requirements_cover_every_api_import():
    reqs = {
        re.split(r"[=<>\[ ]", line.strip(), maxsplit=1)[0].lower()
        for line in (ROOT / "requirements.txt").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    }
    missing = {m for m in _third_party_imports("app", "migrations") if _DIST_FOR.get(m, m).lower() not in reqs}
    assert not missing, f"imported but not in requirements.txt: {missing}"


def test_api_image_does_not_ship_model_runtimes():
    reqs = (ROOT / "requirements.txt").read_text().lower()
    for heavy in ("torch", "diffusers", "transformers", "accelerate"):
        assert not re.search(rf"^{heavy}\b", reqs, re.M), f"{heavy} belongs in the ComfyUI image, not the API"
    assert not re.search(r"^pynvml\b", reqs, re.M), "pynvml conflicts with nvidia-ml-py"


def test_registry_is_consistent():
    registry = ModelRegistry(ROOT / "config" / "models.yaml")
    ids = {m.id for m in registry.list()}
    for spec in registry.list():
        if spec.fallback:
            assert spec.fallback in ids, f"{spec.id} falls back to unknown {spec.fallback}"
        for wf in (spec.workflow, spec.img2img_workflow):
            if wf:
                assert (ROOT / "config" / "workflows" / f"{wf}.json").exists(), f"{spec.id}: missing workflow {wf}"
    for cap in {m.capability for m in registry.list()}:
        assert sum(m.default for m in registry.list(cap)) == 1, f"{cap} needs exactly one default"
    assert missing_downloads(registry) == set()


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker CLI not installed")
def test_docker_compose_config_validates(tmp_path):
    env = {**os.environ, **DUMMY_ENV}
    for files in (["docker-compose.yml"], ["docker-compose.yml", "docker-compose.dev.yml"]):
        args = ["docker", "compose", "--env-file", os.devnull, "--profile", "setup"]
        for f in files:
            args += ["-f", f]
        result = subprocess.run([*args, "config", "-q"], cwd=ROOT, env=env, capture_output=True, text=True)
        if "docker: 'compose' is not a docker command" in result.stderr:
            pytest.skip("docker compose plugin not installed")
        assert result.returncode == 0, result.stderr


def test_comfyui_headless_filter_keeps_runtime_deps():
    dockerfile = (ROOT / "docker" / "comfyui" / "Dockerfile").read_text()
    pattern = re.search(r"grep -viE '([^']+)'", dockerfile).group(1)
    regex = re.compile(pattern, re.I)
    sample = [
        "comfyui-frontend-package==1.61.21", "comfyui-workflow-templates==0.11.135", "comfyui-embedded-docs==0.5.20",
        "torch", "torchvision", "torchaudio>=2.0", "torchsde", "comfy-kitchen==0.2.44", "comfy-aimdo==0.6.2",
    ]
    kept = [line for line in sample if not regex.search(line)]
    assert kept == ["torchsde", "comfy-kitchen==0.2.44", "comfy-aimdo==0.6.2"]


def test_every_service_joins_the_stack_network():
    # A service without `networks` makes compose create a stray <project>_default network.
    for name, svc in SERVICES.items():
        assert "xeno-net" in svc.get("networks", []), f"{name} is not on xeno-net"


@pytest.mark.skipif(not os.environ.get("XENO_CHECK_URLS"), reason="set XENO_CHECK_URLS=1 to check download URLs (network)")
def test_comfyui_manifest_urls_resolve():
    import urllib.request

    manifest = yaml.safe_load((ROOT / "config" / "comfyui_models.yaml").read_text())
    dead = []
    for entry in manifest["models"]:
        req = urllib.request.Request(entry["url"], method="HEAD", headers={"User-Agent": "xeno-manifest-check/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                if resp.status >= 400:
                    dead.append(f"{entry['target']}: HTTP {resp.status}")
        except Exception as exc:  # noqa: BLE001
            dead.append(f"{entry['target']}: {exc}")
    assert not dead, "dead download URLs: " + "; ".join(dead)


def test_frontend_never_points_media_tags_at_protected_urls():
    # <img>/<video> cannot send the bearer token, so /api/files URLs assigned to
    # .src always 401. They must go through setMediaSrc (fetch + blob URL).
    js = (ROOT / "frontend" / "app.js").read_text()
    for line in js.splitlines():
        if re.search(r"\.src\s*=", line):
            assert re.search(r"\.src\s*=\s*(objectUrl|previewUrl)\b", line), f"direct media src: {line.strip()}"
    assert "function setMediaSrc" in js and "Authorization: `Bearer ${state.token}`" in js
