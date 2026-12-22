"""Running untrusted Python in a Docker container: `code.python`.

The code never runs on the host. Each call starts a fresh container that:

- has no network (`--network none`) and no host directories mounted: data goes
  in on stdin as JSON and comes out on stdout;
- has a read-only root filesystem, a small writable `/tmp` (tmpfs), and runs
  as `nobody` with every capability dropped and `no-new-privileges`;
- is limited in memory (no swap), CPUs, processes, open files and wall time,
  and is killed and removed when the time is up;
- uses an image that must already be present (`--pull never`): AEL never
  downloads anything on its own.

The limits come from the trusted policy (`[sandbox]` in ael.toml), never from
the workflow. Docker's default seccomp profile applies. A container is not a
virtual machine: see docs/SECURITY.md for what this does and does not protect.
"""
from __future__ import annotations

import json
import re
import secrets
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from .runtime.errors import CapabilityError

KEYS = {"image", "memory", "cpus", "pids", "timeout", "max_output_bytes", "tmp_size", "docker"}
SIZE = re.compile(r"^[1-9][0-9]*[kmg]$")

# Runs inside the container as `python -I -c BOOT`. Reads {"code", "input", "nonce"} from stdin, runs the code
# with INPUT bound and its stdout captured, then writes one line: the nonce and a JSON envelope.
BOOT = r'''
import contextlib, io, json, sys, traceback
_d = json.loads(sys.stdin.read())
_n, _max = _d.pop("nonce"), _d.pop("max")
class _Capped(io.StringIO):
    cut = False
    def write(self, s):
        room = _max - self.tell()
        if len(s) > room:
            self.cut = True
            s = s[:max(room, 0)]
        return super().write(s)
_out = _Capped()
_g = {"__name__": "__main__", "INPUT": _d.get("input"), "RESULT": None}
_rc = 0
with contextlib.redirect_stdout(_out):
    try:
        exec(compile(_d["code"], "<code.python>", "exec"), _g)
    except SystemExit as _e:
        _rc = _e.code if isinstance(_e.code, int) else (0 if _e.code is None else 1)
    except BaseException:
        traceback.print_exc()
        _rc = 1
_res = _g.get("RESULT")
try:
    _text = json.dumps(_res, allow_nan=False)
    if len(_text) > _max:
        raise ValueError(f"it is {len(_text)} characters, more than sandbox.max_output_bytes ({_max})")
except (TypeError, ValueError) as _e:
    print(f"RESULT cannot be returned: {_e}", file=sys.stderr)
    _res, _rc = None, _rc or 1
sys.stdout.write("\n" + _n + json.dumps({"stdout": _out.getvalue(), "cut": _out.cut, "rc": _rc, "result": _res}))
'''


@dataclass(frozen=True)
class SandboxConfig:
    image: str = "python:3.12-slim"
    memory: str = "256m"
    cpus: float = 1.0
    pids: int = 64
    timeout_ms: int = 30_000
    max_output_bytes: int = 1_000_000
    tmp_size: str = "64m"
    docker: str = "docker"

    @classmethod
    def from_dict(cls, data: dict, where: str, duration: Callable[[Any, str], int]) -> "SandboxConfig":
        if not isinstance(data, dict):
            raise ValueError(f"{where}: [sandbox] must be a table")
        unknown = set(data) - KEYS
        if unknown:
            raise ValueError(f"{where}: unknown [sandbox] keys {', '.join(sorted(unknown))}")
        out: dict[str, Any] = {}
        for key in ("image", "docker"):
            if key in data:
                if not isinstance(data[key], str) or not data[key].strip():
                    raise ValueError(f"{where}: sandbox.{key} must be a non-empty string")
                out[key] = data[key]
        for key in ("memory", "tmp_size"):
            if key in data:
                if not isinstance(data[key], str) or not SIZE.match(data[key].lower()):
                    raise ValueError(f"{where}: sandbox.{key} must be a size such as \"256m\"")
                out[key] = data[key].lower()
        if "cpus" in data:
            if isinstance(data["cpus"], bool) or not isinstance(data["cpus"], (int, float)) or data["cpus"] <= 0:
                raise ValueError(f"{where}: sandbox.cpus must be a positive number")
            out["cpus"] = float(data["cpus"])
        for key in ("pids", "max_output_bytes"):
            if key in data:
                if isinstance(data[key], bool) or not isinstance(data[key], int) or data[key] < 1:
                    raise ValueError(f"{where}: sandbox.{key} must be a positive whole number")
                out[key] = data[key]
        if "timeout" in data:
            out["timeout_ms"] = duration(data["timeout"], "sandbox.timeout")
        return cls(**out)

    def describe(self) -> str:
        return (f"sandbox: {self.image}, no network, read-only root, memory {self.memory}, {self.cpus:g} cpu, "
                f"{self.pids} processes, {self.timeout_ms / 1000:g}s")


def command(config: SandboxConfig, name: str) -> list[str]:
    """The `docker run` command line. Nothing in it comes from the workflow."""
    return [
        config.docker, "run", "--rm", "-i", "--pull", "never",
        "--name", name, "--label", "ael=code.python",
        "--network", "none",
        "--read-only", "--tmpfs", f"/tmp:rw,nosuid,nodev,size={config.tmp_size}",
        "--user", "65534:65534", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--memory", config.memory, "--memory-swap", config.memory,
        "--cpus", f"{config.cpus:g}", "--pids-limit", str(config.pids),
        "--ulimit", "nofile=256:256", "--ulimit", "fsize=67108864:67108864",
        "--env", "PYTHONDONTWRITEBYTECODE=1", "--env", "HOME=/tmp", "--workdir", "/tmp",
        "--log-driver", "none",
        config.image, "python", "-I", "-c", BOOT,
    ]


def _cut(data: bytes, limit: int) -> tuple[str, bool]:
    text = data[:limit].decode("utf-8", "replace")
    return text, len(data) > limit


def run(config: SandboxConfig, code: str, value: Any, log: Callable[..., None] = lambda *a, **k: None,
        runner: Callable[..., Any] = subprocess.Popen) -> dict:
    """Run `code` with INPUT = `value`. Returns {stdout, stderr, result, exit_code, duration_ms, truncated}."""
    if shutil.which(config.docker) is None:
        raise CapabilityError(f"code.python needs Docker, and '{config.docker}' is not on PATH (sandbox.docker)",
                              type="SandboxUnavailable", retryable=False)
    nonce = "ael-result-" + secrets.token_hex(16)
    name = "ael-code-" + secrets.token_hex(6)
    try:
        payload = json.dumps({"code": code, "input": value, "nonce": nonce, "max": config.max_output_bytes},
                             allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise CapabilityError(f"input cannot be sent to the sandbox: it is not JSON ({exc})", type="InputError",
                              retryable=False) from None
    started = time.monotonic()
    proc = runner(command(config, name), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    limit = config.max_output_bytes
    # bounded buffers: the envelope is at the end of stdout (keep its tail); stderr keeps its head
    stdout_buf, stderr_buf = _Buffer(4 * limit + 4096, keep="tail"), _Buffer(limit + 1, keep="head")
    readers = [threading.Thread(target=b.drain, args=(f,), daemon=True)
               for b, f in ((stdout_buf, proc.stdout), (stderr_buf, proc.stderr))]
    for t in readers:
        t.start()
    try:
        proc.stdin.write(payload)
        proc.stdin.close()
    except (BrokenPipeError, OSError):
        pass  # the container is already gone: its stderr says why
    try:
        proc.wait(timeout=config.timeout_ms / 1000)
    except subprocess.TimeoutExpired:
        _kill(config, name)
        proc.kill()
        proc.wait()
        raise CapabilityError(f"the code ran longer than the sandbox allows ({config.timeout_ms} ms, "
                              "sandbox.timeout) and was killed", type="SandboxTimeout", retryable=False) from None
    finally:
        for t in readers:
            t.join(timeout=5)
    out, err = stdout_buf.value(), stderr_buf.value()
    duration = round((time.monotonic() - started) * 1000)
    marker = nonce.encode()
    at = out.rfind(marker)
    stderr, err_cut = _cut(err, config.max_output_bytes)
    if at < 0:
        if proc.returncode == 125 or b"No such image" in err or b"pull access denied" in err:
            hint = f" (docker pull {config.image})" if b"No such image" in err or b"not found" in err else ""
            raise CapabilityError(f"the sandbox did not start: {stderr.strip()[:500]}{hint}",
                                  type="SandboxUnavailable", retryable=False)
        killed = " It was probably killed for using more memory than allowed (sandbox.memory)." \
            if proc.returncode == 137 else ""
        raise CapabilityError(f"the code ended without a result (exit code {proc.returncode}).{killed} "
                              f"stderr: {stderr.strip()[-1000:]}", type="CodeFailed", retryable=False)
    try:
        envelope = json.loads(out[at + len(marker):].decode("utf-8"))
    except ValueError:
        raise CapabilityError("the sandbox's result could not be read (it was cut off or corrupted)",
                              type="CodeFailed", retryable=False) from None
    early = out[:at].rstrip(b"\n")  # written past sys.stdout (os.write, subprocesses): kept, after the rest
    stdout, out_cut = _cut(envelope["stdout"].encode("utf-8") + early, limit)
    result = {"stdout": stdout, "stderr": stderr, "result": envelope.get("result"), "exit_code": envelope["rc"],
              "duration_ms": duration, "truncated": out_cut or err_cut or envelope.get("cut", False)
              or stdout_buf.dropped > 0}
    log("sandbox", image=config.image, exit_code=envelope["rc"], duration_ms=duration)
    if envelope["rc"] != 0:
        raise CapabilityError(f"the code failed with exit code {envelope['rc']}: {stderr.strip()[-1000:]}",
                              type="CodeFailed", retryable=False)
    return result


class _Buffer:
    """Reads a pipe to the end, keeping at most `size` bytes (the first or the last), so output cannot fill memory."""

    def __init__(self, size: int, keep: str):
        self.size, self.keep = size, keep
        self.data = bytearray()
        self.dropped = 0

    def drain(self, pipe) -> None:
        while chunk := pipe.read(65536):
            self.data += chunk
            if len(self.data) > self.size:
                extra = len(self.data) - self.size
                self.dropped += extra
                if self.keep == "tail":
                    del self.data[:extra]
                else:
                    del self.data[self.size:]

    def value(self) -> bytes:
        return bytes(self.data)


def _kill(config: SandboxConfig, name: str) -> None:
    subprocess.run([config.docker, "rm", "-f", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   timeout=30, check=False)
