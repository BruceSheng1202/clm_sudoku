#!/usr/bin/env python3
"""Remote worker script uploaded to each Colab H100 VM (/content/remote_worker.py).

Handles:
  1. start_bootstrap / poll_bootstrap:
     - Verify H100 80GB GPU
     - Set up isolated /content/venv_vllm and /content/venv_harbor
     - Pin exact CLM (3c89408), ContextBench (d91c442), Harbor (0.16.1), and Qwen3.8-27B revision
     - Configure Modal credentials (~/.modal.toml)
     - Package sudoku_sketchpad tasks (t4, t30, t60, t100, seed 42) with timeout_sec=21600
     - Launch vLLM server (--max-model-len 65536, tool calling, qwen3 reasoning parser, --api-key)
     - Optionally launch cloudflared tunnel and verify public HTTPS Responses/Chat endpoints
  2. ensure_services:
     - Verify vLLM and cloudflared tunnel are healthy; restart tunnel if needed
  3. start_trial / poll_trial / kill_trial:
     - Launch Harbor trial (-e modal) in detached supervisor process
     - Monitor live context snapshots, delivered moves, CLM context edits, and Codex compactions
     - Run ContextBench/tools/audit_trial.py and bundle full artifacts into trial_bundle.tar.gz
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

CONTENT = Path("/content")
CONFIG_PATH = CONTENT / "worker_config.json"
BOOTSTRAP_LOG = CONTENT / "bootstrap.log"
BOOTSTRAP_STATUS = CONTENT / "bootstrap_status.json"
NODE_READY = CONTENT / "node_ready.json"
VLLM_LOG = CONTENT / "vllm.log"
VLLM_PID = CONTENT / "vllm.pid"
CF_LOG = CONTENT / "cloudflared.log"
CF_PID = CONTENT / "cloudflared.pid"
RUNS_DIR = CONTENT / "runs"


def now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def run_cmd(cmd: list[str] | str, *, cwd: Path | None = None, env: dict[str, str] | None = None,
            check: bool = True, timeout: int = 1800) -> subprocess.CompletedProcess:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    print(f"[{now_str()}] $ {cmd if isinstance(cmd, str) else shlex.join(cmd)}", flush=True)
    res = subprocess.run(
        cmd,
        shell=isinstance(cmd, str),
        cwd=str(cwd) if cwd else None,
        env=merged_env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
    )
    if res.stdout:
        print(res.stdout[-4000:], flush=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"Command failed (rc={res.returncode}): {cmd}\n{res.stdout[-3000:]}")
    return res


def pid_alive(pid_file: Path) -> bool:
    if not pid_file.is_file():
        return False
    try:
        pid = int(pid_file.read_text().strip())
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def kill_pid_file(pid_file: Path) -> None:
    if not pid_file.is_file():
        return
    try:
        pid = int(pid_file.read_text().strip())
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except Exception:
        try:
            pid = int(pid_file.read_text().strip())
            os.kill(pid, signal.SIGTERM)
        except Exception:
            pass
    pid_file.unlink(missing_ok=True)


def http_json(url: str, *, method: str = "GET", api_key: str | None = None,
              payload: dict[str, Any] | None = None, timeout: int = 60) -> tuple[int, Any]:
    headers = {"Accept": "application/json", "User-Agent": "clm-exp-worker/1.0"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(raw)
            except Exception:
                return resp.status, raw
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace") if e.fp else str(e)
        return e.code, body
    except Exception as e:
        return 0, str(e)


def start_vllm_process(cfg: dict[str, Any]) -> int:
    if pid_alive(VLLM_PID):
        code, _ = http_json("http://127.0.0.1:8000/v1/models", api_key=cfg["vllm_api_key"], timeout=10)
        if code == 200:
            return int(VLLM_PID.read_text().strip())
        kill_pid_file(VLLM_PID)

    env = os.environ.copy()
    env["HF_TOKEN"] = cfg["hf_token"]
    env["HUGGING_FACE_HUB_TOKEN"] = cfg["hf_token"]
    env["PYTHONPATH"] = f"{CB_EXT_DIR}:{env.get('PYTHONPATH', '')}".rstrip(":")
    env["VLLM_NO_USAGE_STATS"] = "1"

    cmd = [
        "/content/venv_vllm/bin/vllm",
        "serve",
        cfg["model_id"],
        "--revision", cfg["model_revision"],
        "--served-model-name", cfg["served_model_name"],
        "--host", "0.0.0.0",
        "--port", "8000",
        "--max-model-len", str(cfg.get("max_model_len", 65536)),
        "--enable-auto-tool-choice",
        "--tool-call-parser", cfg.get("tool_call_parser", "qwen3_coder"),
        "--reasoning-parser", cfg.get("reasoning_parser", "qwen3"),
        "--api-key", cfg["vllm_api_key"],
    ]
    print(f"[{now_str()}] Launching vLLM: {' '.join(cmd[:-1])} <REDACTED_KEY>", flush=True)
    log_fh = VLLM_LOG.open("a", encoding="utf-8")
    proc = subprocess.Popen(
        cmd,
        env=env,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    VLLM_PID.write_text(str(proc.pid))
    return proc.pid


def wait_for_vllm(cfg: dict[str, Any], timeout_sec: int = 1500) -> None:
    t0 = time.time()
    while time.time() - t0 < timeout_sec:
        if not pid_alive(VLLM_PID):
            tail = VLLM_LOG.read_text(encoding="utf-8", errors="replace")[-4000:] if VLLM_LOG.is_file() else ""
            raise RuntimeError(f"vLLM process exited unexpectedly!\n{tail}")
        code, body = http_json("http://127.0.0.1:8000/v1/models", api_key=cfg["vllm_api_key"], timeout=10)
        if code == 200 and isinstance(body, dict):
            print(f"[{now_str()}] vLLM is READY: {[m.get('id') for m in body.get('data', [])]}", flush=True)
            return
        elapsed = int(time.time() - t0)
        if elapsed % 30 < 6:
            tail_line = ""
            if VLLM_LOG.is_file():
                lines = [ln.strip() for ln in VLLM_LOG.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
                tail_line = lines[-1][:160] if lines else ""
            print(f"[{now_str()}] Waiting for vLLM ({elapsed}s)... {tail_line}", flush=True)
        time.sleep(5)
    raise TimeoutError("Timed out waiting for vLLM to become ready")


def ensure_cloudflared_binary() -> Path:
    bin_path = Path("/usr/local/bin/cloudflared")
    if bin_path.is_file() and os.access(bin_path, os.X_OK):
        return bin_path
    url = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64"
    run_cmd(["curl", "-fsSL", "-o", str(bin_path), url], timeout=180)
    bin_path.chmod(0o755)
    run_cmd([str(bin_path), "--version"], timeout=30)
    return bin_path


def start_or_check_tunnel(cfg: dict[str, Any]) -> str:
    # Check existing tunnel first
    if NODE_READY.is_file() and pid_alive(CF_PID):
        try:
            existing = json.loads(NODE_READY.read_text()).get("tunnel_url")
            if existing:
                code, _ = http_json(f"{existing}/v1/models", api_key=cfg["vllm_api_key"], timeout=15)
                if code == 200:
                    return existing
        except Exception:
            pass

    cf_bin = ensure_cloudflared_binary()
    # Generate an ephemeral SSH key for zero-auth reverse HTTPS tunnels (localhost.run / serveo / pinggy)
    ssh_key = Path("/tmp/tun_ed25519")
    if not ssh_key.is_file():
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(ssh_key)], check=False)

    url_re = re.compile(r"https://[a-z0-9]+-[a-z0-9-]+\.trycloudflare\.com")
    lhr_re = re.compile(r"https://[a-z0-9-]+\.lhr\.life")
    srv_re = re.compile(r"https://[a-z0-9-]+\.(?:serveo\.net|serveousercontent\.com)")
    png_re = re.compile(r"https://[a-z0-9-]+\.[a-z0-9.-]*pinggy\.[a-z]+")
    ssh_base = [
        "ssh", "-i", str(ssh_key), "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
        "-o", "BatchMode=yes", "-o", "ServerAliveInterval=30",
        "-o", "ConnectTimeout=15", "-T",
    ]
    last_err = "unknown"

    attempts_spec = [
        ("cf", [str(cf_bin), "tunnel", "--url", "http://127.0.0.1:8000", "--no-autoupdate"], url_re, 40),
        ("lhr", [*ssh_base, "-R", "80:127.0.0.1:8000", "nokey@localhost.run"], lhr_re, 35),
        ("serveo", [*ssh_base, "-R", "80:127.0.0.1:8000", "serveo.net"], srv_re, 35),
        ("pinggy", [*ssh_base, "-p", "443", "-R", "0:127.0.0.1:8000", "a.pinggy.io"], png_re, 35),
        ("cf_h2", [str(cf_bin), "tunnel", "--url", "http://127.0.0.1:8000", "--no-autoupdate", "--protocol", "http2"], url_re, 45),
    ]

    for attempt, (label, cmd, pat, wait_sec) in enumerate(attempts_spec, 1):
        kill_pid_file(CF_PID)
        CF_LOG.unlink(missing_ok=True)
        log_fh = CF_LOG.open("w", encoding="utf-8")
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        CF_PID.write_text(str(proc.pid))

        tunnel_url = None
        t0 = time.time()
        while time.time() - t0 < wait_sec:
            if CF_LOG.is_file():
                txt = CF_LOG.read_text(encoding="utf-8", errors="replace")
                for m in pat.finditer(txt):
                    cand = m.group(0)
                    if cand != "https://api.trycloudflare.com":
                        tunnel_url = cand
                        break
                if tunnel_url:
                    break
                if "Tunnelstore request failed" in txt and proc.poll() is not None:
                    break
            time.sleep(2)

        if not tunnel_url:
            tail = CF_LOG.read_text(encoding="utf-8", errors="replace")[-1200:] if CF_LOG.is_file() else ""
            last_err = f"attempt {attempt} ({label}): no tunnel URL:\n{tail}"
            time.sleep(3)
            continue

        # Wait for DNS + TLS + upstream readiness
        for _ in range(25):
            code, _ = http_json(f"{tunnel_url}/v1/models", api_key=cfg["vllm_api_key"], timeout=15)
            if code == 200:
                print(f"[{now_str()}] Tunnel verified (attempt {attempt}, {label}): {tunnel_url}", flush=True)
                return tunnel_url
            time.sleep(3)
        last_err = f"attempt {attempt} ({label}): {tunnel_url} did not return 200 on /v1/models"
        time.sleep(3)

    raise RuntimeError(f"Failed to establish verified tunnel after {len(attempts_spec)} tries: {last_err}")


def verify_model_endpoints(cfg: dict[str, Any], tunnel_url: str | None) -> dict[str, Any]:
    # 1. Verify Chat Completions thinking + tool calling
    chat_payload = {
        "model": cfg["served_model_name"],
        "messages": [
            {"role": "user", "content": "Use the bash tool to run `echo SMOKE_OK`."}
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "bash",
                    "description": "Run a bash command",
                    "parameters": {
                        "type": "object",
                        "properties": {"command": {"type": "string"}},
                        "required": ["command"],
                    },
                },
            }
        ],
        "max_tokens": 8192,
        "temperature": 0.0,
        "chat_template_kwargs": {"enable_thinking": True},
    }
    code, resp = http_json(
        "http://127.0.0.1:8000/v1/chat/completions",
        method="POST",
        api_key=cfg["vllm_api_key"],
        payload=chat_payload,
        timeout=180,
    )
    if code != 200 or not isinstance(resp, dict):
        raise RuntimeError(f"Chat completions check failed ({code}): {resp}")
    msg = (resp.get("choices") or [{}])[0].get("message") or {}
    tool_calls = msg.get("tool_calls") or []
    reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
    if not tool_calls:
        raise RuntimeError(f"Tool calling did not parse on chat/completions! Message: {msg}")

    out = {
        "chat_tool_calls_ok": True,
        "chat_reasoning_present": bool(reasoning),
        "chat_reasoning_chars": len(reasoning),
        "sample_tool_call": tool_calls[0],
    }

    # 2. If tunnel enabled, verify Responses API over tunnel (used by Codex CLI)
    if tunnel_url:
        resp_payload = {
            "model": cfg["served_model_name"],
            "input": "Reply with the single word READY.",
            "max_output_tokens": 4096,
        }
        rcode, rbody = http_json(
            f"{tunnel_url}/v1/responses",
            method="POST",
            api_key=cfg["vllm_api_key"],
            payload=resp_payload,
            timeout=180,
        )
        out["tunnel_responses_status"] = rcode
        if rcode != 200:
            raise RuntimeError(f"Tunnel /v1/responses check failed ({rcode}): {rbody}")

    return out


def patch_task_toml(task_dir: Path, timeout_sec: float = 21600.0, docker_image: str | None = None) -> None:
    toml_path = task_dir / "task.toml"
    txt = toml_path.read_text(encoding="utf-8")
    txt = re.sub(r"(?m)^timeout_sec\s*=\s*14400(?:\.0)?\s*$", f"timeout_sec = {timeout_sec}", txt)
    # Specifically ensure under [agent] timeout_sec is 21600.0
    txt = re.sub(
        r"(\[agent\]\s*\n\s*timeout_sec\s*=\s*)[0-9.]+",
        rf"\g<1>{timeout_sec}",
        txt,
    )
    if docker_image:
        txt = re.sub(
            r'(\[environment\]\s*\n\s*docker_image\s*=\s*)"[^"]+"',
            rf'\g<1>"{docker_image}"',
            txt,
        )
    toml_path.write_text(txt, encoding="utf-8")


def _fresh_clone(url: str, dest: Path, commit: str) -> None:
    """Clone + checkout pinned commit; wipe and retry if the directory is missing/corrupt."""
    for attempt in range(3):
        try:
            if dest.exists():
                ok = run_cmd(["git", "rev-parse", "--verify", f"{commit}^{{commit}}"], cwd=dest, check=False)
                if ok.returncode != 0:
                    run_cmd(["git", "fetch", "--all"], cwd=dest)
                run_cmd(["git", "checkout", "-f", commit], cwd=dest)
            else:
                run_cmd(["git", "clone", url, str(dest)])
                run_cmd(["git", "checkout", "-f", commit], cwd=dest)
            return
        except Exception:
            shutil.rmtree(dest, ignore_errors=True)
            if attempt == 2:
                raise
            time.sleep(3)


def bootstrap_foreground() -> None:
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    write_json_atomic(BOOTSTRAP_STATUS, {"state": "running", "step": "gpu_check", "started_at": now_str()})
    try:
        # 1. Verify A100 80GB (or H100 80GB) GPU
        smi = run_cmd(["nvidia-smi", "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader"]).stdout.strip()
        print(f"GPU detected: {smi}", flush=True)
        m_mib = re.search(r"(\d+)\s*MiB", smi)
        vram_mib = int(m_mib.group(1)) if m_mib else 0
        if ("A100" not in smi.upper() and "H100" not in smi.upper()) or vram_mib < 75000:
            raise RuntimeError(f"Expected 80GB A100/H100 GPU, got: {smi} ({vram_mib} MiB)")

        # Ensure uv is available for fast deterministic venv setup on the Colab VM
        uv_bin = shutil.which("uv")
        if not uv_bin:
            run_cmd([sys.executable, "-m", "pip", "install", "-q", "uv"])
            uv_bin = shutil.which("uv") or "/usr/local/bin/uv"

        # 2. Setup /content/venv_vllm
        write_json_atomic(BOOTSTRAP_STATUS, {"state": "running", "step": "install_vllm", "gpu": smi})
        if not Path("/content/venv_vllm/bin/python").exists():
            run_cmd([uv_bin, "venv", "/content/venv_vllm", "--python", "3.12"])
        vllm_spec = f"vllm=={cfg['vllm_version']}" if cfg.get("vllm_version") else "vllm"
        pkgs = [vllm_spec]
        if cfg.get("transformers_version"):
            pkgs.append(f"transformers=={cfg['transformers_version']}")
        run_cmd([uv_bin, "pip", "install", "--python", "/content/venv_vllm/bin/python", *pkgs], timeout=1800)

        ver_info = json.loads(run_cmd([
            "/content/venv_vllm/bin/python", "-c",
            "import json, vllm, transformers, torch; print(json.dumps({'vllm': vllm.__version__, 'transformers': transformers.__version__, 'torch': torch.__version__}))"
        ]).stdout.strip().splitlines()[-1])

        # 3. Clone & checkout exact commits: CLM @ 3c89408, ContextBench @ d91c442
        write_json_atomic(BOOTSTRAP_STATUS, {"state": "running", "step": "clone_and_harbor", "versions": ver_info})
        clm_dir = CONTENT / "context-language-models"
        _fresh_clone("https://github.com/facebookresearch/context-language-models.git", clm_dir, "3c89408")
        clm_sha = run_cmd(["git", "rev-parse", "--short=7", "HEAD"], cwd=clm_dir).stdout.strip()
        assert clm_sha == "3c89408", f"CLM SHA mismatch: {clm_sha}"

        cb_dir = CONTENT / "ContextBench"
        _fresh_clone("https://github.com/RulinShao/ContextBench.git", cb_dir, "d91c442")
        cb_sha = run_cmd(["git", "rev-parse", "--short=7", "HEAD"], cwd=cb_dir).stdout.strip()
        assert cb_sha == "d91c442", f"ContextBench SHA mismatch: {cb_sha}"

        # 4. Setup /content/venv_harbor with harbor==0.16.1 + modal
        if not Path("/content/venv_harbor/bin/python").exists():
            run_cmd([uv_bin, "venv", "/content/venv_harbor", "--python", "3.12"])
        run_cmd([
            uv_bin, "pip", "install", "--python", "/content/venv_harbor/bin/python",
            "-e", str(clm_dir),
            "-e", f"{cb_dir}[tokenizer,harbor]",
            "harbor==0.16.1",
            "modal",
        ], timeout=900)

        # Verify harbor==0.16.1 and CLM sudoku_sketchpad skill sha16 == 378c4e5d928af06f
        harbor_check = json.loads(run_cmd([
            "/content/venv_harbor/bin/python", "-c",
            "import importlib.metadata as m, json; "
            "from clm_contextbench.clm_stream import load_skill; "
            "import hashlib; "
            "p, txt = load_skill('sudoku_sketchpad', 'clm'); "
            "sha16 = hashlib.sha256(txt.encode()).hexdigest()[:16]; "
            "print(json.dumps({'harbor': m.version('harbor'), 'modal': m.version('modal'), 'skill_path': str(p), 'skill_sha16': sha16}))"
        ]).stdout.strip().splitlines()[-1])
        assert harbor_check["harbor"] == "0.16.1", f"Harbor version mismatch: {harbor_check}"
        assert harbor_check["skill_sha16"] == "378c4e5d928af06f", f"Skill SHA mismatch: {harbor_check}"

        # 5. Configure Modal credentials (~/.modal.toml) and verify Modal auth
        modal_toml = Path.home() / ".modal.toml"
        profile = cfg.get("modal_profile", "default")
        modal_toml.write_text(
            f"[{profile}]\n"
            f'token_id = "{cfg["modal_token_id"]}"\n'
            f'token_secret = "{cfg["modal_token_secret"]}"\n'
            f"active = true\n",
            encoding="utf-8",
        )
        modal_toml.chmod(0o600)

        # 6. Prepare sudoku_sketchpad tasks (t4, t30, t60, t100, seed42) with timeout_sec=21600
        cb_tasks = CONTENT / "cb_tasks"
        cb_tasks_node = CONTENT / "cb_tasks_node"
        shutil.rmtree(cb_tasks, ignore_errors=True)
        shutil.rmtree(cb_tasks_node, ignore_errors=True)
        cb_tasks.mkdir(parents=True)
        cb_tasks_node.mkdir(parents=True)
        for level in ("t4", "t30", "t60", "t100"):
            name = f"sudoku-sketchpad-{level}-seed42"
            src = cb_dir / "tasks" / name
            dst1 = cb_tasks / name
            dst2 = cb_tasks_node / name
            shutil.copytree(src, dst1)
            patch_task_toml(dst1, timeout_sec=21600.0, docker_image=None)
            shutil.copytree(src, dst2)
            patch_task_toml(dst2, timeout_sec=21600.0, docker_image="node:22-bookworm")

        # Inspect harbor trials start --help for exact CLI flags
        help_txt = run_cmd(["/content/venv_harbor/bin/harbor", "trials", "start", "--help"]).stdout

        # 7. Launch vLLM and wait for readiness
        write_json_atomic(BOOTSTRAP_STATUS, {"state": "running", "step": "start_vllm", "versions": ver_info})
        start_vllm_process(cfg)
        wait_for_vllm(cfg, timeout_sec=1800)

        # 8. Launch cloudflared tunnel if requested
        tunnel_url = None
        if cfg.get("with_tunnel"):
            write_json_atomic(BOOTSTRAP_STATUS, {"state": "running", "step": "start_tunnel", "versions": ver_info})
            tunnel_url = start_or_check_tunnel(cfg)

        # 9. Pre-smoke endpoint verification (tool calls + thinking + Responses API)
        write_json_atomic(BOOTSTRAP_STATUS, {"state": "running", "step": "verify_endpoints", "tunnel_url": tunnel_url})
        api_Verify = verify_model_endpoints(cfg, tunnel_url)

        ready_payload = {
            "state": "ready",
            "finished_at": now_str(),
            "gpu": smi,
            "clm_commit": clm_sha,
            "contextbench_commit": cb_sha,
            "vllm_version": ver_info["vllm"],
            "transformers_version": ver_info["transformers"],
            "torch_version": ver_info["torch"],
            "harbor_check": harbor_check,
            "tunnel_url": tunnel_url,
            "api_verify": api_Verify,
            "harbor_trials_help": help_txt,
        }
        write_json_atomic(NODE_READY, ready_payload)
        write_json_atomic(BOOTSTRAP_STATUS, ready_payload)
        print(f"[{now_str()}] BOOTSTRAP COMPLETE!", flush=True)

    except Exception as exc:
        err_payload = {
            "state": "error",
            "finished_at": now_str(),
            "error": f"{type(exc).__name__}: {exc}",
        }
        write_json_atomic(BOOTSTRAP_STATUS, err_payload)
        raise


BOOTSTRAP_PID = CONTENT / "bootstrap.pid"


def cmd_start_bootstrap() -> None:
    # Idempotent: a retried RPC must never spawn a second concurrent bootstrap.
    if pid_alive(BOOTSTRAP_PID):
        print(json.dumps({"started": True, "pid": int(BOOTSTRAP_PID.read_text().strip()), "already_running": True}))
        return
    if NODE_READY.is_file():
        print(json.dumps({"started": True, "already_ready": True}))
        return
    BOOTSTRAP_LOG.unlink(missing_ok=True)
    BOOTSTRAP_STATUS.unlink(missing_ok=True)
    log_fh = BOOTSTRAP_LOG.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "_bootstrap_fg"],
        stdout=log_fh,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    BOOTSTRAP_PID.write_text(str(proc.pid))
    print(json.dumps({"started": True, "pid": proc.pid}))


def cmd_poll_bootstrap() -> None:
    status = json.loads(BOOTSTRAP_STATUS.read_text(encoding="utf-8")) if BOOTSTRAP_STATUS.is_file() else {"state": "starting"}
    tail = ""
    if BOOTSTRAP_LOG.is_file():
        lines = BOOTSTRAP_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
        tail = "\n".join(lines[-20:])
    status["log_tail"] = tail
    print(json.dumps(status, ensure_ascii=False))


def cmd_ensure_services() -> None:
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    start_vllm_process(cfg)
    wait_for_vllm(cfg, timeout_sec=600)
    tunnel_url = None
    if cfg.get("with_tunnel"):
        tunnel_url = start_or_check_tunnel(cfg)
        if NODE_READY.is_file():
            nr = json.loads(NODE_READY.read_text(encoding="utf-8"))
            nr["tunnel_url"] = tunnel_url
            write_json_atomic(NODE_READY, nr)
    print(json.dumps({"ok": True, "tunnel_url": tunnel_url}))


def build_harbor_trial_cmd(
    help_txt: str,
    *,
    task_dir: str,
    agent: str,
    model_name: str,
    api_base: str,
    api_key: str,
    out_dir: str,
    extra_kwargs: list[str] | None = None,
) -> list[str]:
    cmd = [
        "/content/venv_harbor/bin/harbor",
        "trials",
        "start",
        "-p", task_dir,
        "-e", "modal",
        "-a", agent,
        "-m", f"openai/{model_name}",
        "--agent-kwarg", f"api_base={api_base}",
    ]
    for kw in extra_kwargs or []:
        cmd.extend(["--agent-kwarg", kw])

    # Output directory flag detection across Harbor CLI minor shapes
    if "--trials-dir" in help_txt:
        cmd.extend(["--trials-dir", out_dir])
    elif "--jobs-dir" in help_txt:
        cmd.extend(["--jobs-dir", out_dir])
    elif "--output-dir" in help_txt:
        cmd.extend(["--output-dir", out_dir])

    # Agent timeout override flag if present on CLI (also baked into task.toml = 21600.0)
    if "--agent-timeout-sec" in help_txt:
        cmd.extend(["--agent-timeout-sec", "21600"])
    elif "--agent-timeout" in help_txt:
        cmd.extend(["--agent-timeout", "21600"])

    # Pass OPENAI_API_KEY via --ae / --agent-env if supported by CLI (also set in os.environ)
    if "--ae " in help_txt or "--ae," in help_txt or "--agent-env" in help_txt:
        flag = "--ae" if ("--ae " in help_txt or "--ae," in help_txt) else "--agent-env"
        cmd.extend([flag, f"OPENAI_API_KEY={api_key}"])
        cmd.extend([flag, f"OPENAI_BASE_URL={api_base}"])

    return cmd


def find_trial_dir(out_dir: Path) -> Path | None:
    candidates: list[Path] = []
    for sub in out_dir.rglob("agent"):
        if sub.is_dir():
            candidates.append(sub.parent)
    if not candidates:
        for rj in out_dir.rglob("result.json"):
            candidates.append(rj.parent)
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0]


CB_EXT_DIR = CONTENT / "cb_ext"
CODEX_AGENT_ORIG = "contextbench.harbor.agents:CodexStream"
CODEX_AGENT_SYNC = "cb_modal_sync:CodexStreamModalSync"
CB_MODAL_SYNC_SRC = r'''
"""CodexStream for non-mounted Harbor environments (e.g. -e modal).

ContextBench's CodexStream reads /logs/agent/codex-turn-NNNN.jsonl and
/logs/agent/sessions/** from the *host* logs_dir right after each in-sandbox
command, which only works when /logs/agent is bind-mounted (Docker). On Modal
nothing is synced until the trial ends, so the thread id / tool calls / rollout
are never seen. This subclass downloads those files explicitly after each turn.
Behaviour (prompts, resume, compaction, snapshots, reminders) is otherwise unchanged.
"""
import json
import shlex
import shutil
from pathlib import Path

from contextbench.harbor.wrap import CodexStream


class CodexStreamModalSync(CodexStream):
    async def _turn(self, environment, prompt, n):
        await self._cb_put_text(environment, prompt, str(self._WORK / "prompt.txt"))
        model = (self.model_name or "").split("/")[-1]
        head = "codex exec"
        if self.thread_id:
            head = f"codex exec resume {shlex.quote(self.thread_id)}"
        log = f"/logs/agent/codex-turn-{n:04d}.jsonl"
        cmd = (
            "if [ -s ~/.nvm/nvm.sh ]; then . ~/.nvm/nvm.sh; fi; "
            f"{head} {self.COMPAT_FLAGS if self.cb_compat else ''} "
            "--dangerously-bypass-approvals-and-sandbox --skip-git-repo-check "
            f"--model {shlex.quote(model)} --json "
            f'-- "$(cat {self._WORK / "prompt.txt"})" 2>&1 </dev/null | tee {log}'
        )
        await environment.exec(cmd, env=self._env(), timeout_sec=self.cb_turn_timeout)
        path = self.logs_dir / Path(log).name
        try:
            await environment.download_file(log, path)
        except Exception as exc:  # keep going; parent logic treats missing as empty
            print(f"[cb_modal_sync] download {log} failed: {exc}", flush=True)
        events = []
        text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
        for ev in events:
            if ev.get("type") == "thread.started" and ev.get("thread_id"):
                self.thread_id = ev["thread_id"]
        return events

    async def _session_messages(self, environment):
        home = self._REMOTE_CODEX_HOME.as_posix()
        await environment.exec(
            f"rm -rf /logs/agent/sessions; cp -R {home}/sessions /logs/agent/sessions",
            env=self._env(), timeout_sec=120)
        local = self.logs_dir / "sessions"
        shutil.rmtree(local, ignore_errors=True)
        try:
            await environment.download_dir("/logs/agent/sessions", local)
        except Exception as exc:
            print(f"[cb_modal_sync] download sessions failed: {exc}", flush=True)
        return await super()._session_messages(environment)
'''


def ensure_cb_ext() -> None:
    CB_EXT_DIR.mkdir(parents=True, exist_ok=True)
    (CB_EXT_DIR / "cb_modal_sync.py").write_text(CB_MODAL_SYNC_SRC, encoding="utf-8")


def run_trial_foreground(run_id: str, task_dir: str, agent: str, api_base: str, extra_kwargs: list[str]) -> None:
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    if agent == CODEX_AGENT_ORIG:
        ensure_cb_ext()
        agent = CODEX_AGENT_SYNC
    run_root = RUNS_DIR / run_id
    out_dir = run_root / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    status_file = run_root / "status.json"
    harbor_log = run_root / "harbor.log"

    help_txt = ""
    if NODE_READY.is_file():
        help_txt = json.loads(NODE_READY.read_text(encoding="utf-8")).get("harbor_trials_help", "")
    if not help_txt:
        help_txt = run_cmd(["/content/venv_harbor/bin/harbor", "trials", "start", "--help"]).stdout

    cmd = build_harbor_trial_cmd(
        help_txt,
        task_dir=task_dir,
        agent=agent,
        model_name=cfg["served_model_name"],
        api_base=api_base,
        api_key=cfg["vllm_api_key"],
        out_dir=str(out_dir),
        extra_kwargs=extra_kwargs,
    )

    env = os.environ.copy()
    env["OPENAI_API_KEY"] = cfg["vllm_api_key"]
    env["OPENAI_BASE_URL"] = api_base
    env["OPENAI_API_BASE"] = api_base
    env["MODAL_TOKEN_ID"] = cfg["modal_token_id"]
    env["MODAL_TOKEN_SECRET"] = cfg["modal_token_secret"]
    env["HF_TOKEN"] = cfg["hf_token"]
    env["HUGGING_FACE_HUB_TOKEN"] = cfg["hf_token"]
    env["PYTHONPATH"] = f"{CB_EXT_DIR}:{env.get('PYTHONPATH', '')}".rstrip(":")

    t_start = time.time()
    write_json_atomic(status_file, {
        "run_id": run_id,
        "state": "running",
        "started_at": now_str(),
        "started_epoch": t_start,
        "agent": agent,
        "task_dir": task_dir,
        "cmd": [c if "API_KEY=" not in c else "OPENAI_API_KEY=<REDACTED>" for c in cmd],
    })

    with harbor_log.open("w", encoding="utf-8") as log_fh:
        proc = subprocess.Popen(
            cmd,
            cwd=str(out_dir),
            env=env,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        (run_root / "harbor_child.pid").write_text(str(proc.pid))
        rc = proc.wait()

    wall_sec = round(time.time() - t_start, 2)
    trial_dir = find_trial_dir(out_dir)

    audit_json_data = None
    if trial_dir is not None:
        audit_res = subprocess.run(
            ["/content/venv_harbor/bin/python", "/content/ContextBench/tools/audit_trial.py", str(trial_dir), "--json"],
            capture_output=True,
            text=True,
        )
        if audit_res.returncode == 0 and audit_res.stdout.strip():
            (run_root / "audit.json").write_text(audit_res.stdout, encoding="utf-8")
            try:
                audit_json_data = json.loads(audit_res.stdout)
            except Exception:
                pass
        audit_md_res = subprocess.run(
            ["/content/venv_harbor/bin/python", "/content/ContextBench/tools/audit_trial.py", str(trial_dir), "--title", run_id],
            capture_output=True,
            text=True,
        )
        if audit_md_res.returncode == 0 and audit_md_res.stdout.strip():
            (run_root / "audit.md").write_text(audit_md_res.stdout, encoding="utf-8")

    done_payload = {
        "run_id": run_id,
        "state": "done",
        "returncode": rc,
        "wall_sec": wall_sec,
        "finished_at": now_str(),
        "trial_dir": str(trial_dir) if trial_dir else None,
        "audit_summary": {
            "reward": (audit_json_data or {}).get("reward"),
            "terminated_by": (audit_json_data or {}).get("terminated_by"),
            "n_ops_delivered": (audit_json_data or {}).get("n_ops_delivered"),
            "n_ops_total": (audit_json_data or {}).get("n_ops_total"),
            "peak_tokens": (audit_json_data or {}).get("peak_tokens"),
            "flags": (audit_json_data or {}).get("flags"),
        } if isinstance(audit_json_data, dict) else None,
    }
    # Write final status BEFORE tarring so downloaded bundles preserve wall_sec & state="done"
    write_json_atomic(status_file, done_payload)

    # Create tar.gz bundle for fast atomic single-file download to Mac & Google Drive
    bundle_path = run_root / "trial_bundle.tar.gz"
    with tarfile.open(bundle_path, "w:gz") as tar:
        for item in run_root.iterdir():
            if item.name == "trial_bundle.tar.gz":
                continue
            tar.add(item, arcname=item.name)

    # Also copy to remote /content/drive/MyDrive if mounted
    remote_drive = Path("/content/drive/MyDrive/clm_sudoku_contextbench_exp")
    if Path("/content/drive/MyDrive").is_dir():
        try:
            dst = remote_drive / run_id
            dst.mkdir(parents=True, exist_ok=True)
            shutil.copy2(bundle_path, dst / "trial_bundle.tar.gz")
            if (run_root / "audit.md").is_file():
                shutil.copy2(run_root / "audit.md", dst / "audit.md")
        except Exception as e:
            print(f"Drive copy warning: {e}", flush=True)

    done_payload["bundle_path"] = str(bundle_path)
    done_payload["bundle_size_bytes"] = bundle_path.stat().st_size if bundle_path.is_file() else 0
    write_json_atomic(status_file, done_payload)


def cmd_start_trial(args: argparse.Namespace) -> None:
    run_root = RUNS_DIR / args.run_id
    # Idempotent: if a retried RPC arrives while this trial is running/done, never start a duplicate.
    if pid_alive(run_root / "supervisor.pid"):
        print(json.dumps({"started": True, "run_id": args.run_id, "already_running": True}))
        return
    st_file = run_root / "status.json"
    if st_file.is_file():
        try:
            if json.loads(st_file.read_text(encoding="utf-8")).get("state") == "done":
                print(json.dumps({"started": True, "run_id": args.run_id, "already_done": True}))
                return
        except Exception:
            pass
    shutil.rmtree(run_root, ignore_errors=True)
    run_root.mkdir(parents=True, exist_ok=True)
    sup_log = run_root / "supervisor.log"
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "_trial_fg",
        "--run-id", args.run_id,
        "--task-dir", args.task_dir,
        "--agent", args.agent,
        "--api-base", args.api_base,
    ]
    for kw in args.extra_kwarg or []:
        cmd.extend(["--extra-kwarg", kw])
    proc = subprocess.Popen(
        cmd,
        stdout=sup_log.open("w", encoding="utf-8"),
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    (run_root / "supervisor.pid").write_text(str(proc.pid))
    print(json.dumps({"started": True, "run_id": args.run_id, "supervisor_pid": proc.pid}))


def inspect_live_trial(run_root: Path) -> dict[str, Any]:
    out_dir = run_root / "out"
    trial_dir = find_trial_dir(out_dir) if out_dir.is_dir() else None
    info: dict[str, Any] = {
        "trial_dir": str(trial_dir) if trial_dir else None,
        "n_snapshots": 0,
        "moves_seen": 0,
        "max_move_version": 0,
        "peak_tokens": 0,
        "latest_tokens": 0,
        "clm_edit_notes": 0,
        "codex_compacted_records": 0,
        "codex_handoff_messages": 0,
    }
    if not trial_dir:
        return info

    agent_dir = trial_dir / "agent"
    snap_dir = agent_dir / "context_snapshots"
    move_re = re.compile(r"===\s*board\s+\d+\s+move\s+v(\d+)\s+\(")
    seen_moves: set[int] = set()
    edit_notes: set[str] = set()
    handoff_snaps = 0

    if snap_dir.is_dir():
        snaps = sorted(snap_dir.glob("turn-*.json"))
        info["n_snapshots"] = len(snaps)
        for sp in snaps:
            try:
                obj = json.loads(sp.read_text(encoding="utf-8"))
            except Exception:
                continue
            tok = int(obj.get("tokens") or 0)
            info["peak_tokens"] = max(info["peak_tokens"], tok)
            info["latest_tokens"] = tok
            msgs = obj.get("messages") or []
            snap_has_handoff = False
            for m in msgs:
                if not isinstance(m, dict):
                    continue
                content = m.get("content") or ""
                if isinstance(content, list):
                    content = "\n".join(str(x.get("text") or "") for x in content if isinstance(x, dict))
                content = str(content)
                for mm in move_re.finditer(content):
                    seen_moves.add(int(mm.group(1)))
                for em in re.finditer(r"\[LIVE_CTX_MAIN\.txt: edit applied[^\]]*\]", content):
                    edit_notes.add(em.group(0))
                if ("Another language model started to solve this problem" in content
                        or "Continue working on this task from where the previous agent left off" in content):
                    snap_has_handoff = True
            if snap_has_handoff:
                handoff_snaps += 1

    info["moves_seen"] = len(seen_moves)
    info["max_move_version"] = max(seen_moves) if seen_moves else 0
    info["clm_edit_notes"] = len(edit_notes)
    info["codex_handoff_messages"] = handoff_snaps

    # Check Codex rollout files for {"type": "compacted"} records
    sessions_dir = agent_dir / "sessions"
    if sessions_dir.is_dir():
        compacted_cnt = 0
        for rf in sessions_dir.rglob("rollout-*.jsonl"):
            try:
                for ln in rf.read_text(encoding="utf-8", errors="replace").splitlines():
                    if '"compacted"' in ln:
                        rec = json.loads(ln)
                        if rec.get("type") == "compacted":
                            compacted_cnt += 1
            except Exception:
                pass
        info["codex_compacted_records"] = compacted_cnt

    # Check reward if verifier already ran
    rew_file = trial_dir / "verifier" / "reward.json"
    if rew_file.is_file():
        try:
            info["verifier_reward"] = json.loads(rew_file.read_text(encoding="utf-8"))
        except Exception:
            pass
    stream_file = agent_dir / "interactive_stream.json"
    if stream_file.is_file():
        try:
            st = json.loads(stream_file.read_text(encoding="utf-8"))
            info["interactive_stream"] = {
                "terminated_by": st.get("terminated_by"),
                "n_ops_delivered": st.get("n_ops_delivered"),
                "n_ops_total": st.get("n_ops_total"),
            }
        except Exception:
            pass
    usage_file = agent_dir / "usage.json"
    if usage_file.is_file():
        try:
            ug = json.loads(usage_file.read_text(encoding="utf-8"))
            info["clm_usage"] = {
                "n_ctx_syncs": ug.get("n_ctx_syncs"),
                "n_ctx_syncs_real": ug.get("n_ctx_syncs_real"),
                "n_lm_calls": ug.get("n_lm_calls"),
                "n_bash": ug.get("n_bash"),
            }
        except Exception:
            pass

    return info


def cmd_poll_trial(args: argparse.Namespace) -> None:
    run_root = RUNS_DIR / args.run_id
    # Control flag (uploaded over HTTP): abort a broken trial so the orchestrator moves on.
    kill_flag = CONTENT / "control" / f"kill_{args.run_id}"
    if kill_flag.is_file():
        kill_pid_file(run_root / "harbor_child.pid")
        kill_flag.unlink(missing_ok=True)
        (run_root / "killed_by_control_flag").write_text(now_str())
    status_file = run_root / "status.json"
    status = json.loads(status_file.read_text(encoding="utf-8")) if status_file.is_file() else {"state": "unknown"}
    status["live"] = inspect_live_trial(run_root)
    harbor_log = run_root / "harbor.log"
    if harbor_log.is_file():
        lines = harbor_log.read_text(encoding="utf-8", errors="replace").splitlines()
        status["harbor_log_tail"] = "\n".join(lines[-20:])
    status["vllm_alive"] = pid_alive(VLLM_PID)
    status["tunnel_alive"] = pid_alive(CF_PID)
    print(json.dumps(status, ensure_ascii=False))


def cmd_kill_trial(args: argparse.Namespace) -> None:
    run_root = RUNS_DIR / args.run_id
    kill_pid_file(run_root / "harbor_child.pid")
    kill_pid_file(run_root / "supervisor.pid")
    print(json.dumps({"killed": args.run_id}))


def main() -> None:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("start_bootstrap")
    sub.add_parser("poll_bootstrap")
    sub.add_parser("_bootstrap_fg")
    sub.add_parser("ensure_services")

    st = sub.add_parser("start_trial")
    st.add_argument("--run-id", required=True)
    st.add_argument("--task-dir", required=True)
    st.add_argument("--agent", required=True)
    st.add_argument("--api-base", required=True)
    st.add_argument("--extra-kwarg", action="append", default=[])

    tfg = sub.add_parser("_trial_fg")
    tfg.add_argument("--run-id", required=True)
    tfg.add_argument("--task-dir", required=True)
    tfg.add_argument("--agent", required=True)
    tfg.add_argument("--api-base", required=True)
    tfg.add_argument("--extra-kwarg", action="append", default=[])

    pt = sub.add_parser("poll_trial")
    pt.add_argument("--run-id", required=True)

    kt = sub.add_parser("kill_trial")
    kt.add_argument("--run-id", required=True)

    args = p.parse_args()
    if args.cmd == "start_bootstrap":
        cmd_start_bootstrap()
    elif args.cmd == "poll_bootstrap":
        cmd_poll_bootstrap()
    elif args.cmd == "_bootstrap_fg":
        bootstrap_foreground()
    elif args.cmd == "ensure_services":
        cmd_ensure_services()
    elif args.cmd == "start_trial":
        cmd_start_trial(args)
    elif args.cmd == "_trial_fg":
        run_trial_foreground(args.run_id, args.task_dir, args.agent, args.api_base, args.extra_kwarg)
    elif args.cmd == "poll_trial":
        cmd_poll_trial(args)
    elif args.cmd == "kill_trial":
        cmd_kill_trial(args)


if __name__ == "__main__":
    main()
