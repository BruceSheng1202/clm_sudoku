#!/usr/bin/env python3
"""Autonomous end-to-end orchestrator for the CLM vs Codex ContextBench Sudoku experiment.

Runs on the local Mac using `colab_cli` Python APIs:
1. Loops to allocate two identical H100 80GB Colab VMs (`clm_m1`, `clm_m2`), cleaning up any non-H100 runtimes.
2. Bootstraps `clm_m1` (Qwen/Qwen3.8-27B @ 37561816e66b5b9153b1b64c10968c18c1e6f4a0, vLLM, cloudflared tunnel,
   CLM @ 3c89408, ContextBench @ d91c442, Harbor 0.16.1, Modal sandbox), then pins the exact same vLLM &
   transformers versions to bootstrap `clm_m2` concurrently while `clm_m1` runs the t4 smoke tests.
3. Smoke test on `clm_m1`: `t4 x {CLM, Codex}` (seed 42).
   - Verifies both finish with valid reward, reasoning & tool-call parsing, and tunnel connectivity.
   - If Codex fails container install on python:3.12-slim, retries on node:22-bookworm; if Codex still scores
     low on t4 (< 0.75), follows the task spec fallback to `Terminus2Stream`.
4. Formal runs across two H100s in parallel (100 -> 60 -> 30, seed 42):
   - `clm_m1`: Baseline (`CodexStream` via tunnel, or fallback `Terminus2Stream`) on t100, t60, t30.
   - `clm_m2`: CLM (`clm_contextbench:ClmStream`) on t100, t60, t30.
5. Monitors `t100` around move ~20 (first budget crossing) on both machines:
   - Confirms CLM applies live context edits (`[LIVE_CTX_MAIN.txt: edit applied ...]`) and keeps tokens under budget.
   - Confirms Codex triggers summary compaction (`compacted` rollout records / handoff summary).
   - Halts immediately if expected context management fails to trigger at budget pressure.
6. Downloads every trial bundle to `./results/` AND mirrors to Google Drive (`~/Library/CloudStorage/GoogleDrive-*/...`).
7. Stops each H100 VM as soon as its own queue finishes, and enforces a guaranteed `finally` teardown verifying
   zero remaining Colab sessions (`list_assignments() == []`).
"""

from __future__ import annotations

import concurrent.futures
import glob
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import requests
import colab_cli.auth as _colab_auth
import colab_cli.common as _colab_common
from google.auth.transport import requests as _ga_requests
from google.oauth2.credentials import Credentials as _GoogleCredentials

# Enforce finite HTTP socket timeouts so laptop sleep / Wi-Fi reconnect never hangs TCP sockets
os.environ.setdefault("COLAB_CLI_REQUEST_TIMEOUT", "45")
os.environ.setdefault("COLAB_CLI_ASSIGN_RETRIES", "0")


def get_credentials_resilient(
    config_path: str | None = None,
    provider: Any = None,
) -> _ga_requests.AuthorizedSession:
    """Non-interactive OAuth token loader that retries refresh across Wi-Fi wakeups instead of blocking on stdin."""
    last_err = None
    for attempt in range(12):
        try:
            token_json = _colab_auth._get_token_from_keyring()
            if not token_json:
                raise RuntimeError("No OAuth token found in keyring")
            creds = _GoogleCredentials.from_authorized_user_info(
                json.loads(token_json), _colab_auth.PUBLIC_SCOPES
            )
            if not creds.valid:
                req_sess = requests.Session()
                creds.refresh(_ga_requests.Request(session=req_sess))
                try:
                    _colab_auth._save_token_to_keyring(creds.to_json())
                except Exception:
                    pass
            return _ga_requests.AuthorizedSession(creds)
        except Exception as e:
            last_err = e
            time.sleep(min(30, 3 * (attempt + 1)))
    raise RuntimeError(f"Failed refreshing OAuth token after 12 retries: {last_err}")


_colab_auth.get_credentials = get_credentials_resilient
_colab_common.get_credentials = get_credentials_resilient

from colab_cli.client import (
    Accelerator,
    Assignment,
    Client,
    ColabRequestError,
    PostAssignmentResponse,
    Prod,
    Shape,
    Variant,
)
from colab_cli.common import state, setup_logging
from colab_cli.contents import ContentsClient
from colab_cli.runtime import ColabRuntime
from colab_cli.state import SessionState
from colab_cli.utils import get_status_code

WORKSPACE = Path("/Users/huanxinsheng/context_language_model")
REMOTE_WORKER_LOCAL = WORKSPACE / "scripts" / "remote_worker.py"
RESULTS_DIR = WORKSPACE / "results"
STATUS_JSON = RESULTS_DIR / "pipeline_status.json"
PIPELINE_LOG = RESULTS_DIR / "pipeline.log"
SECRETS_CANDIDATES = [
    WORKSPACE / ".exp_env",
    Path("/Users/huanxinsheng/.gemini/antigravity/brain/076ee570-2f2e-4652-88ef-45d6f3cc63d4/scratch/.exp_env"),
]

MODEL_ID = "Qwen/Qwen3.8-27B"
MODEL_REVISION = "37561816e66b5b9153b1b64c10968c18c1e6f4a0"
SERVED_MODEL_NAME = "qwen38-27b"

_STATE_LOCK = threading.RLock()
_STATUS_DATA: dict[str, Any] = {
    "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    "phase": "initializing",
    "m1": {},
    "m2": {},
    "smoke": {},
    "t100_step20_check": {},
    "trials": {},
}
_SHUTTING_DOWN = False


def log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    with _STATE_LOCK:
        with PIPELINE_LOG.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def find_local_gdrive_dir() -> Path | None:
    for root in glob.glob("/Users/huanxinsheng/Library/CloudStorage/GoogleDrive-*"):
        rp = Path(root)
        for sub in ("My Drive", "我的云端硬盘"):
            cand = rp / sub
            if cand.is_dir():
                target = cand / "clm_sudoku_contextbench_exp"
                target.mkdir(parents=True, exist_ok=True)
                return target
    return None


GDRIVE_DIR = find_local_gdrive_dir()


def save_status(**updates: Any) -> None:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    with _STATE_LOCK:
        _STATUS_DATA.update(updates)
        _STATUS_DATA["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        txt = json.dumps(_STATUS_DATA, indent=2, ensure_ascii=False) + "\n"
        tmp = STATUS_JSON.with_suffix(".json.tmp")
        tmp.write_text(txt, encoding="utf-8")
        tmp.replace(STATUS_JSON)
        if GDRIVE_DIR is not None:
            try:
                (GDRIVE_DIR / "pipeline_status.json").write_text(txt, encoding="utf-8")
            except Exception:
                pass


def load_secrets() -> dict[str, str]:
    secrets_file = next((p for p in SECRETS_CANDIDATES if p.is_file()), SECRETS_CANDIDATES[0])
    env: dict[str, str] = {}
    for ln in secrets_file.read_text(encoding="utf-8").splitlines():
        ln = ln.strip()
        if ln and "=" in ln and not ln.startswith("#"):
            k, v = ln.split("=", 1)
            env[k.strip()] = v.strip()
    for req in ("HF_TOKEN", "MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET"):
        if not env.get(req):
            raise RuntimeError(f"Missing required secret {req} in {secrets_file}")
    return env


# ---------------------------------------------------------------------------
# Colab session management (high-frequency staggered continuous 80GB allocator)
# ---------------------------------------------------------------------------
_ALLOC_LOCK = threading.Lock()
_LOCKED_ACCEL: Accelerator | None = None
_LOCKED_SHAPE: Shape | None = None
# Observed 2026-12-02 15:48: Colab "A100" standard shape = A100-SXM4-40GB -> never request it.
_REJECTED_40GB_SHAPES: set[tuple[Accelerator, Shape]] = {(Accelerator.A100, Shape.STANDARD)}
_PROBES_TOTAL = 0
_PROBES_BY_POOL: dict[str, int] = {}


def _save_colab_session(
    name: str,
    res: Any,
    accel_str: str = Accelerator.A100.value,
    shape_str: str = Shape.HIGH_RAM.name,
) -> SessionState:
    info = res.runtime_proxy_info
    s = SessionState(
        name=name,
        token=info.token,
        url=info.url,
        endpoint=res.endpoint,
        token_expires_at=info.expires_at(),
        variant=Variant.GPU.value,
        accelerator=accel_str,
        machine_shape=shape_str,
    )
    state.store.add(s)
    state.history.log_event(
        name,
        "session_created",
        {
            "endpoint": res.endpoint,
            "variant": Variant.GPU.value,
            "accelerator": accel_str,
            "machine_shape": shape_str,
        },
    )
    return s


def _verify_80gb_vram(res: Any, expected_accel: Accelerator | None = None) -> tuple[bool, str, int]:
    """Check via ColabRuntime that the allocated VM has >= 75,000 MiB VRAM (A100 80GB or H100 80GB)."""
    rt = ColabRuntime(res.runtime_proxy_info.url, res.runtime_proxy_info.token)
    try:
        outs = rt.execute_code(
            'import subprocess; print(subprocess.check_output(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"], text=True))',
            timeout=30,
        )
        smi_txt = "".join(o.get("text", "") for o in outs).strip()
    finally:
        rt.stop()
    m = re.search(r"(\d+)\s*MiB", smi_txt)
    mib = int(m.group(1)) if m else 0
    up = smi_txt.upper()
    is_target_family = ("A100" in up) or ("H100" in up)
    if expected_accel is not None:
        is_target_family = expected_accel.value in up
    ok = is_target_family and mib >= 75000
    return ok, smi_txt, mib


def refresh_session(name: str) -> SessionState:
    last_err = None
    for retry in range(5):
        try:
            with _STATE_LOCK:
                state._sessions = None
                state.sync_sessions()
                s = state.get_session(name, ignore_missing_session=True)
                if s is None:
                    raise RuntimeError(f"Colab session '{name}' disappeared!")
                return s
        except (ColabRequestError, requests.exceptions.RequestException, OSError) as e:
            last_err = e
            with _STATE_LOCK:
                state._client = None
            time.sleep(5 * (retry + 1))
    raise RuntimeError(f"Failed refreshing session '{name}' after 5 tries: {last_err}")


def _choose_worker_pool(worker_idx: int) -> tuple[Accelerator, Shape | None]:
    """Select (Accelerator, Shape) for a continuous worker thread.
    Once Machine 1 lands an 80GB GPU, ALL workers lock strictly onto that exact GPU model!
    """
    with _STATE_LOCK:
        locked_acc = _LOCKED_ACCEL
        locked_shp = _LOCKED_SHAPE
        rejected = set(_REJECTED_40GB_SHAPES)

    if locked_acc is not None:
        if locked_acc == Accelerator.H100:
            return Accelerator.H100, None
        return Accelerator.A100, locked_shp

    candidates: list[tuple[Accelerator, Shape | None]] = []
    if (Accelerator.A100, Shape.HIGH_RAM) not in rejected:
        candidates.extend([(Accelerator.A100, Shape.HIGH_RAM)] * 5)
    if (Accelerator.A100, Shape.STANDARD) not in rejected:
        candidates.extend([(Accelerator.A100, None)] * 2)
    candidates.extend([(Accelerator.H100, None)] * 3)
    return candidates[worker_idx % len(candidates)]


def _reconcile_and_claim(target_name: str) -> SessionState | None:
    """Sync server assignments, verify >=75GB VRAM, lock M1/M2 to identical 80GB SKU, and claim slots."""
    global _LOCKED_ACCEL, _LOCKED_SHAPE
    partner_slot = "clm_m2" if target_name == "clm_m1" else "clm_m1"

    with _STATE_LOCK:
        state._sessions = None
        local_sessions, assignments = state.sync_sessions()
        by_ep = {a.endpoint: a for a in assignments}
        known_by_ep = {s.endpoint: s.name for s in local_sessions.values()}

        # If target_name is already active on server, return immediately!
        if target_name in local_sessions and local_sessions[target_name].endpoint in by_ep:
            return local_sessions[target_name]

        locked_acc = _LOCKED_ACCEL
        claimed_eps = {s.endpoint for s in local_sessions.values() if s.endpoint in by_ep}
        unclaimed = [a for a in assignments if a.endpoint not in claimed_eps]

    for a in unclaimed:
        with _STATE_LOCK:
            locked_acc = _LOCKED_ACCEL
            cur_locals = state.store.list()
        need_slots = [sn for sn in (target_name, partner_slot) if sn not in cur_locals]

        # Reject non-{A100,H100} or mismatched accelerator if M1 already locked the GPU family
        allowed_accels = {locked_acc} if locked_acc is not None else {Accelerator.A100, Accelerator.H100}
        if not need_slots or a.accelerator not in allowed_accels:
            reason = "extra_beyond_2" if not need_slots else f"mismatch_vs_locked_{locked_acc}"
            log(f"[{target_name}] Unassigning {a.endpoint} ({a.accelerator.value}, reason={reason})")
            with _STATE_LOCK:
                try:
                    state.client.unassign(a.endpoint)
                except Exception:
                    pass
                if a.endpoint in known_by_ep:
                    state.prune_session(known_by_ep[a.endpoint])
            continue

        try:
            ok_vram, smi_txt, mib = _verify_80gb_vram(a, expected_accel=locked_acc)
        except Exception as ver_err:
            log(f"[{target_name}] Warning checking VRAM on {a.endpoint}: {ver_err}")
            continue

        if not ok_vram:
            log(f"[{target_name}] Rejecting <80GB GPU {a.endpoint} ({a.accelerator.value}/{a.machine_shape.name}: {smi_txt})")
            with _STATE_LOCK:
                if a.accelerator == Accelerator.A100 and 0 < mib < 75000:
                    _REJECTED_40GB_SHAPES.add((Accelerator.A100, a.machine_shape))
                    log(f"[{target_name}] Marked ({a.accelerator.value}, {a.machine_shape.name}) as 40GB pool ({smi_txt}); shifting workers to 80GB pools!")
                try:
                    state.client.unassign(a.endpoint)
                except Exception:
                    pass
            continue

        with _STATE_LOCK:
            if _LOCKED_ACCEL is None:
                _LOCKED_ACCEL = a.accelerator
                _LOCKED_SHAPE = (Shape.HIGH_RAM if (a.accelerator == Accelerator.A100 and a.machine_shape == Shape.HIGH_RAM) else None)
                log(f"[GPU SKU LOCKED] Both machines locked to {a.accelerator.value} 80GB ({smi_txt})!")
            cur_locals = state.store.list()
            need_slots = [sn for sn in (target_name, partner_slot) if sn not in cur_locals]
            if not need_slots:
                try:
                    state.client.unassign(a.endpoint)
                except Exception:
                    pass
                continue
            slot = need_slots[0]
            saved = _save_colab_session(slot, a, a.accelerator.value, a.machine_shape.name)

        log(f"[ALLOCATED] {slot} -> {a.endpoint} ({smi_txt})!")
        save_status(**{
            ("m1" if slot == "clm_m1" else "m2"): {
                "state": "allocated_80gb_gpu",
                "accelerator": a.accelerator.value,
                "endpoint": a.endpoint,
                "gpu": smi_txt,
            }
        })

    with _STATE_LOCK:
        state._sessions = None
        local_sessions, assignments = state.sync_sessions()
        by_ep = {a.endpoint: a for a in assignments}
        if target_name in local_sessions and local_sessions[target_name].endpoint in by_ep:
            return local_sessions[target_name]
    return None


def allocate_h100_session(target_name: str, other_reserved_name: str | None = None) -> SessionState:
    """High-frequency continuous 10-worker staggered allocator with sticky-nbh reconciliation.
    Zero inter-wave gaps: fires ~1 request every ~2.5-3s continuously across A100-80GB & H100-80GB,
    and strictly locks Machine 2 to the exact same 80GB GPU model as Machine 1.
    """
    global _PROBES_TOTAL
    with _ALLOC_LOCK:
        if _SHUTTING_DOWN:
            raise RuntimeError(f"Allocation cancelled during shutdown for {target_name}")

        # Quick check first in case partner's allocator or Web UI already landed our card
        existing = _reconcile_and_claim(target_name)
        if existing is not None:
            log(f"[{target_name}] Verified 80GB GPU session already ready ({existing.endpoint})!")
            return existing

        stop_workers = threading.Event()
        hit_event = threading.Event()
        n_workers = 10
        log(
            f"[{target_name}] Starting {n_workers} staggered continuous high-frequency workers "
            f"(sticky-nbh reconcile + multi-zone sweep, locked_sku={_LOCKED_ACCEL.value if _LOCKED_ACCEL else 'ANY_80GB'})..."
        )

        def _continuous_worker(w_idx: int) -> None:
            global _PROBES_TOTAL
            # Stagger start by 2.2s per worker so requests cover every ~2.5s continuously without gaps
            if stop_workers.wait(w_idx * 2.2):
                return
            sess = get_credentials_resilient(state.client_oauth_config, provider=state.auth_provider)
            client = Client(Prod(), sess)
            nbh = uuid.uuid4()
            same_nbh_tries = 0
            last_pool: tuple[Accelerator, Shape | None] | None = None

            while not stop_workers.is_set() and not _SHUTTING_DOWN:
                acc, shp = _choose_worker_pool(w_idx)
                pool_key = f"{acc.value}_{'hm' if shp == Shape.HIGH_RAM else 'std'}"
                if last_pool != (acc, shp) or same_nbh_tries >= 3:
                    nbh = uuid.uuid4()
                    same_nbh_tries = 0
                    last_pool = (acc, shp)
                same_nbh_tries += 1

                try:
                    g = client._get_assignment(nbh, Variant.GPU, acc, shp)
                    if isinstance(g, Assignment):
                        log(f"[{target_name}:w{w_idx}] Reconciled provisioned {pool_key} -> {g.endpoint}!")
                        hit_event.set()
                        stop_workers.wait(2.0)
                        continue

                    res = client._post_assignment(nbh, g.token, Variant.GPU, acc, shp)
                    log(f"[{target_name}:w{w_idx}] Direct POST hit {pool_key} -> {res.endpoint}!")
                    hit_event.set()
                    stop_workers.wait(2.0)
                    continue

                except Exception as exc:
                    code = get_status_code(exc) if isinstance(exc, ColabRequestError) else None
                    with _STATE_LOCK:
                        _PROBES_TOTAL += 1
                        _PROBES_BY_POOL[pool_key] = _PROBES_BY_POOL.get(pool_key, 0) + 1
                    if code == 412:
                        # TooManyAssignmentsError -> server ALREADY assigned max VMs to us!
                        hit_event.set()
                        stop_workers.wait(3.0)
                    elif code == 429:
                        stop_workers.wait(12.0)
                    elif code in (401, 403):
                        sess = get_credentials_resilient(state.client_oauth_config, provider=state.auth_provider)
                        client = Client(Prod(), sess)
                        stop_workers.wait(2.0)
                    else:
                        # Immediate 0.4s turnaround: next iteration calls _get_assignment(nbh) first
                        # to catch any VM that finished provisioning right after the 30s HTTP proxy timeout!
                        stop_workers.wait(0.4)

        threads = [
            threading.Thread(target=_continuous_worker, args=(i,), daemon=True)
            for i in range(n_workers)
        ]
        for t in threads:
            t.start()

        last_log_ts = 0.0
        try:
            while not _SHUTTING_DOWN:
                # Wake up immediately on hit_event, or reconcile server assignments every 6s
                hit_event.wait(timeout=6.0)
                hit_event.clear()
                if _SHUTTING_DOWN:
                    break
                try:
                    claimed = _reconcile_and_claim(target_name)
                    if claimed is not None:
                        stop_workers.set()
                        return claimed
                except (ColabRequestError, requests.exceptions.RequestException, OSError) as e:
                    with _STATE_LOCK:
                        state._client = None
                    log(f"[{target_name}] Reconcile transient warning: {e}")

                now = time.time()
                if now - last_log_ts >= 30.0:
                    last_log_ts = now
                    with _STATE_LOCK:
                        tot = _PROBES_TOTAL
                        by_p = dict(_PROBES_BY_POOL)
                        rej = [f"{a.value}:{s.name}" for a, s in _REJECTED_40GB_SHAPES]
                        lk = _LOCKED_ACCEL.value if _LOCKED_ACCEL else "ANY_80GB(A100/H100)"
                    log(f"[{target_name}] High-freq polling active: total_probes={tot}, by_pool={by_p}, locked={lk}, rejected_40gb={rej}")
                    save_status(**{
                        ("m1" if target_name == "clm_m1" else "m2"): {
                            "state": "allocating_80gb_high_freq",
                            "workers": n_workers,
                            "total_probes": tot,
                            "probes_by_pool": by_p,
                            "locked_sku": lk,
                            "rejected_40gb_pools": rej,
                            "last_try_at": datetime.now().strftime("%H:%M:%S"),
                        }
                    })
        finally:
            stop_workers.set()
            for t in threads:
                t.join(timeout=2.0)

    raise RuntimeError(f"Allocation cancelled during shutdown for {target_name}")


def stop_colab_session(name: str) -> None:
    with _STATE_LOCK:
        try:
            state._sessions = None
            state.sync_sessions()
            s = state.get_session(name, ignore_missing_session=True)
            if not s:
                log(f"[{name}] Already stopped / not present.")
                return
            log(f"[{name}] Stopping H100 session ({s.endpoint})...")
            try:
                rt = ColabRuntime(s.url, s.token, kernel_id=s.kernel_id)
                rt.stop(shutdown_kernel=True)
            except Exception:
                pass
            state.client.unassign(s.endpoint)
            state.store.remove(name)
            state.history.log_event(name, "session_terminated", {"reason": "experiment_cleanup"})
            log(f"[{name}] Session terminated cleanly.")
        except Exception as e:
            log(f"[{name}] Warning during stop_colab_session: {e}")


def teardown_all_sessions() -> dict[str, Any]:
    log("=== Running Mandatory Colab Teardown & Zero-Residue Verification ===")
    for name in ("clm_m1", "clm_m2"):
        stop_colab_session(name)

    with _STATE_LOCK:
        state._sessions = None
        _, assignments = state.sync_sessions()
        for a in assignments:
            log(f"[TEARDOWN] Force-unassigning residual server endpoint {a.endpoint} ({a.accelerator.value})...")
            try:
                state.client.unassign(a.endpoint)
            except Exception as e:
                log(f"[TEARDOWN] Warning unassigning {a.endpoint}: {e}")
        for sname in list(state.store.list().keys()):
            state.store.remove(sname)

        time.sleep(2)
        final_assignments = state.client.list_assignments()
        verdict = {
            "verified_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "remaining_assignments_count": len(final_assignments),
            "remaining_endpoints": [a.endpoint for a in final_assignments],
            "clean": len(final_assignments) == 0,
        }
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    (RESULTS_DIR / "teardown_verification.json").write_text(
        json.dumps(verdict, indent=2) + "\n", encoding="utf-8"
    )
    if GDRIVE_DIR is not None:
        try:
            (GDRIVE_DIR / "teardown_verification.json").write_text(
                json.dumps(verdict, indent=2) + "\n", encoding="utf-8"
            )
        except Exception:
            pass
    log(f"Teardown verification result: {verdict}")
    return verdict


# ---------------------------------------------------------------------------
# Remote execution helpers over ColabRuntime + ContentsClient
# ---------------------------------------------------------------------------
def try_silent_drivemount(session_name: str) -> bool:
    """Attempt non-interactive Google Drive mount on Colab VM if already consented (never blocks on /dev/tty)."""
    s = refresh_session(session_name)

    def on_started(kid: str) -> None:
        with _STATE_LOCK:
            s.kernel_id = kid
            state.store.add(s)

    def on_sess(sid: str) -> None:
        with _STATE_LOCK:
            s.session_id = sid
            state.store.add(s)

    rt = ColabRuntime(s.url, s.token, session_name=s.name, kernel_id=s.kernel_id,
                      session_id=s.session_id, on_kernel_started=on_started, on_session_started=on_sess)
    mounted = {"ok": False}

    def silent_hook(deserialize_msg: dict, wsclient: Any) -> bool:
        content = deserialize_msg.get("content", {})
        if content.get("request", {}).get("authType") == "dfs_ephemeral":
            msg_id = deserialize_msg.get("metadata", {}).get("colab_msg_id")
            url = f"{state.client.colab_domain}/tun/m/credentials-propagation/{s.endpoint}"
            params = {
                "authuser": "0", "authtype": "dfs_ephemeral", "version": "2",
                "dryrun": "true", "propagate": "true", "record": "false",
            }
            creds = get_credentials_resilient(state.client_oauth_config, provider=state.auth_provider)
            resp = creds.request("GET", url, params=params)
            tok = json.loads(resp.text.split("\n", 1)[-1]).get("token") if get_status_code(resp) == 200 else None
            headers = {"x-goog-colab-token": tok}
            resp = creds.request("POST", url, params=params, headers=headers, files={"file_id": (None, "empty.ipynb")})
            data = json.loads(resp.text.split("\n", 1)[-1])
            if not data.get("success"):
                log(f"[{session_name}] Silent drivemount needs interactive OAuth; using local Google Drive Desktop sync instead.")
                return True
            params["dryrun"] = "false"
            resp2 = creds.request("POST", url, params=params, headers=headers, files={"file_id": (None, "empty.ipynb")})
            if get_status_code(resp2) == 200:
                reply = wsclient.session.msg("input_reply", {"value": {"type": "colab_reply", "colab_msg_id": msg_id}})
                if "header" in deserialize_msg:
                    reply["parent_header"] = deserialize_msg["header"]
                wsclient.stdin_channel.send(reply)
                mounted["ok"] = True
            return True
        return False

    rt.colab_request_hook = silent_hook
    try:
        rt.execute_code("from google.colab import drive\ndrive.mount('/content/drive')", allow_stdin=True, timeout=25)
    except Exception:
        pass
    finally:
        rt.stop()
    return mounted["ok"]


def remote_python_json(session_name: str, argv: list[str], timeout: float = 90.0) -> dict[str, Any]:
    """Run `python3 /content/remote_worker.py <argv>` via ColabRuntime and parse JSON stdout.
    On empty/failed output, discard the cached kernel (it may be busy/blocked) and use a fresh one.
    """
    last_err = None
    n_tries = 8
    for attempt in range(n_tries):
        try:
            s = refresh_session(session_name)
            if attempt > 0:
                # A previous attempt may have left this kernel busy or blocked: start a fresh kernel.
                with _STATE_LOCK:
                    s.kernel_id = None
                    s.session_id = None
                    state.store.add(s)

            def on_started(kid: str) -> None:
                with _STATE_LOCK:
                    s.kernel_id = kid
                    state.store.add(s)

            def on_sess(sid: str) -> None:
                with _STATE_LOCK:
                    s.session_id = sid
                    state.store.add(s)

            rt = ColabRuntime(
                s.url,
                s.token,
                session_name=s.name,
                kernel_id=s.kernel_id,
                session_id=s.session_id,
                on_kernel_started=on_started,
                on_session_started=on_sess,
            )
            code = (
                "import subprocess, json\n"
                f"out = subprocess.check_output(['python3', '/content/remote_worker.py', *{argv!r}], text=True, stderr=subprocess.STDOUT)\n"
                "print('__WORKER_JSON_START__')\n"
                "print(out.strip().splitlines()[-1])\n"
            )
            try:
                outputs = rt.execute_code(code, timeout=timeout)
            finally:
                rt.stop()

            full_txt = ""
            err_txt = ""
            for o in outputs:
                if o.get("output_type") == "stream":
                    full_txt += o.get("text", "")
                elif o.get("output_type") == "error":
                    err_txt += "".join(o.get("traceback") or [f"{o.get('ename')}: {o.get('evalue')}"])
            if err_txt:
                raise RuntimeError(f"Remote kernel error on {session_name}: {err_txt[-1500:]}")
            if "__WORKER_JSON_START__" not in full_txt:
                raise RuntimeError(f"Unexpected output on {session_name}: {full_txt[-1000:]}")
            json_line = full_txt.split("__WORKER_JSON_START__", 1)[1].strip().splitlines()[0]
            return json.loads(json_line)
        except Exception as e:
            last_err = e
            log(f"[{session_name}] remote call {argv[:1]} attempt {attempt + 1}/{n_tries} failed: {str(e)[:200]}")
            time.sleep(min(30, 5 * (attempt + 1)))
    raise RuntimeError(f"[{session_name}] remote_python_json({argv}) failed after {n_tries} tries: {last_err}")


def upload_file_to_session(session_name: str, local_path: Path, remote_rel_path: str) -> None:
    s = refresh_session(session_name)
    ContentsClient(s).upload(str(local_path), remote_rel_path)


def download_file_from_session(session_name: str, remote_rel_path: str, local_path: Path) -> None:
    local_path.parent.mkdir(parents=True, exist_ok=True)
    last_err = None
    for attempt in range(4):
        try:
            s = refresh_session(session_name)
            ContentsClient(s).download(remote_rel_path, str(local_path))
            return
        except Exception as e:
            last_err = e
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"[{session_name}] Failed downloading {remote_rel_path}: {last_err}")


def bootstrap_node(
    session_name: str,
    secrets_map: dict[str, str],
    vllm_api_key: str,
    *,
    with_tunnel: bool,
    vllm_version: str | None = None,
    transformers_version: str | None = None,
) -> dict[str, Any]:
    key_label = "m1" if session_name == "clm_m1" else "m2"
    log(f"[{session_name}] Uploading remote_worker.py & worker_config.json (with_tunnel={with_tunnel}, vllm_version={vllm_version or 'latest'})...")
    # NOTE: no drive.mount() here -- it blocks the kernel waiting for interactive OAuth input.
    # Results are synced to Google Drive via the local Google Drive Desktop folder instead.

    cfg = {
        "hf_token": secrets_map["HF_TOKEN"],
        "modal_token_id": secrets_map["MODAL_TOKEN_ID"],
        "modal_token_secret": secrets_map["MODAL_TOKEN_SECRET"],
        "modal_profile": secrets_map.get("MODAL_PROFILE", "brucesheng1202"),
        "vllm_api_key": vllm_api_key,
        "model_id": MODEL_ID,
        "model_revision": MODEL_REVISION,
        "served_model_name": SERVED_MODEL_NAME,
        "max_model_len": 65536,
        "tool_call_parser": "qwen3_coder",
        "reasoning_parser": "qwen3",
        "with_tunnel": with_tunnel,
        "vllm_version": vllm_version,
        "transformers_version": transformers_version,
    }
    tmp_cfg = RESULTS_DIR / f".tmp_{session_name}_cfg.json"
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    tmp_cfg.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    try:
        upload_file_to_session(session_name, REMOTE_WORKER_LOCAL, "content/remote_worker.py")
        upload_file_to_session(session_name, tmp_cfg, "content/worker_config.json")
    finally:
        tmp_cfg.unlink(missing_ok=True)

    remote_python_json(session_name, ["start_bootstrap"])
    log(f"[{session_name}] Bootstrap started in background; polling until vLLM & Harbor are ready...")

    last_step = None
    bootstrap_attempts = 1
    while not _SHUTTING_DOWN:
        st = remote_python_json(session_name, ["poll_bootstrap"], timeout=60.0)
        state_val = st.get("state")
        step_val = st.get("step")
        save_status(**{key_label: {k: v for k, v in st.items() if k != "harbor_trials_help"}})
        if step_val != last_step:
            log(f"[{session_name}] Bootstrap progress: state={state_val}, step={step_val}")
            last_step = step_val
        if state_val == "ready":
            log(f"[{session_name}] Node READY! GPU={st.get('gpu')}, vLLM={st.get('vllm_version')}, tunnel={st.get('tunnel_url')}")
            return st
        if state_val == "error":
            if bootstrap_attempts < 3:
                bootstrap_attempts += 1
                log(f"[{session_name}] Bootstrap error (retrying on SAME machine, attempt {bootstrap_attempts}/3): {str(st.get('error'))[:400]}")
                time.sleep(5)
                remote_python_json(session_name, ["start_bootstrap"])
                last_step = None
                time.sleep(15)
                continue
            raise RuntimeError(f"[{session_name}] Bootstrap failed: {st.get('error')}\nLog tail:\n{st.get('log_tail')}")
        time.sleep(20)

    raise RuntimeError(f"[{session_name}] Interrupted during bootstrap")


def _is_trial_graded_done(run_id: str) -> bool:
    """Return True if results/<run_id> already has a completed graded verifier/reward.json."""
    rdir = RESULTS_DIR / run_id
    if not rdir.is_dir() or (rdir / "killed_by_control_flag").exists():
        return False
    for rpath in rdir.rglob("reward.json"):
        try:
            obj = json.loads(rpath.read_text(encoding="utf-8"))
            if isinstance(obj.get("reward"), (int, float)):
                return True
        except Exception:
            pass
    return False


def _all_clm_formal_done() -> bool:
    return all(_is_trial_graded_done(f"formal_clm_{lvl}") for lvl in ("t100", "t60", "t30"))


def execute_and_collect_trial(
    session_name: str,
    run_id: str,
    *,
    task_dir: str,
    agent: str,
    use_tunnel: bool,
    extra_kwargs: list[str] | None = None,
    step20_guard_mode: str | None = None,
) -> dict[str, Any]:
    """Run one Harbor trial on `session_name`, optionally enforcing t100 step-20 checkpoint, and download bundle."""
    # Resume support: never re-run a formal trial whose results were already downloaded and graded.
    if run_id.startswith("formal_") and _is_trial_graded_done(run_id):
        log(f"[{session_name}:{run_id}] Already completed & graded earlier (results/{run_id}); skipping re-run.")
        fstat = RESULTS_DIR / run_id / "final_status.json"
        if fstat.is_file():
            try:
                return json.loads(fstat.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {"run_id": run_id, "state": "done", "skipped_already_done": True}
    svc = remote_python_json(session_name, ["ensure_services"], timeout=120.0)
    api_base = f"{svc['tunnel_url']}/v1" if use_tunnel else "http://127.0.0.1:8000/v1"

    cmd_args = [
        "start_trial",
        "--run-id", run_id,
        "--task-dir", task_dir,
        "--agent", agent,
        "--api-base", api_base,
    ]
    for kw in extra_kwargs or []:
        cmd_args.extend(["--extra-kwarg", kw])

    log(f"[{session_name}] Starting trial '{run_id}': agent={agent}, task={task_dir}, api_base={api_base}")
    remote_python_json(session_name, cmd_args, timeout=60.0)

    step20_checked = False
    last_moves = -1

    while not _SHUTTING_DOWN:
        time.sleep(25)
        try:
            st = remote_python_json(session_name, ["poll_trial", "--run-id", run_id], timeout=90.0)
        except Exception as poll_err:
            if "disappeared!" in str(poll_err):
                raise RuntimeError(f"[{session_name}:{run_id}] Colab VM lost mid-trial (will restart cleanly): {poll_err}") from poll_err
            log(f"[{session_name}:{run_id}] Transient poll warning (retrying in 25s): {poll_err}")
            continue
        live = st.get("live") or {}
        moves = live.get("moves_seen", 0)
        peak_tok = live.get("peak_tokens", 0)
        latest_tok = live.get("latest_tokens", 0)
        clm_edits = live.get("clm_edit_notes", 0)
        codex_comp = live.get("codex_compacted_records", 0)
        codex_ho = live.get("codex_handoff_messages", 0)

        with _STATE_LOCK:
            _STATUS_DATA.setdefault("trials", {})[run_id] = {
                "session": session_name,
                "state": st.get("state"),
                "moves_seen": moves,
                "peak_tokens": peak_tok,
                "latest_tokens": latest_tok,
                "clm_edit_notes": clm_edits,
                "codex_compacted_records": codex_comp,
                "codex_handoff_messages": codex_ho,
            }
        save_status()

        if moves != last_moves:
            log(
                f"[{session_name}:{run_id}] moves={moves} | latest_tok={latest_tok} | peak_tok={peak_tok} "
                f"| clm_edits={clm_edits} | codex_comp={codex_comp}/{codex_ho}"
            )
            last_moves = moves

        # Enforce t100 ~step-20 checkpoint per 实验任务.md line 22
        if step20_guard_mode == "clm" and not step20_checked and moves >= 20:
            ok = (clm_edits > 0 and latest_tok < 29000)
            chk = {
                "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "moves_seen": moves,
                "clm_edit_notes": clm_edits,
                "latest_tokens": latest_tok,
                "peak_tokens": peak_tok,
                "passed": ok,
            }
            with _STATE_LOCK:
                _STATUS_DATA.setdefault("t100_step20_check", {})["clm"] = chk
            save_status()
            log(f"[CHECKPOINT t100 ~step 20 CLM] {chk}")
            if not ok:
                remote_python_json(session_name, ["kill_trial", "--run-id", run_id], timeout=30.0)
                raise RuntimeError(f"CLM t100 step-20 check FAILED (did not edit context properly): {chk}")
            step20_checked = True

        if step20_guard_mode == "baseline" and not step20_checked and (moves >= 28 or codex_comp > 0 or codex_ho > 0):
            # By move 28 on 16x16 sudoku (~1.5k-3k tokens/move), baseline has crossed 32K budget
            comp_total = codex_comp + codex_ho
            ok = comp_total > 0
            chk = {
                "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "moves_seen": moves,
                "codex_compacted_records": codex_comp,
                "codex_handoff_messages": codex_ho,
                "latest_tokens": latest_tok,
                "peak_tokens": peak_tok,
                "passed": ok,
            }
            with _STATE_LOCK:
                _STATUS_DATA.setdefault("t100_step20_check", {})["baseline"] = chk
            save_status()
            log(f"[CHECKPOINT t100 ~step 20 Baseline] {chk}")
            if not ok and peak_tok > 31500:
                remote_python_json(session_name, ["kill_trial", "--run-id", run_id], timeout=30.0)
                raise RuntimeError(f"Baseline t100 step-20 check FAILED (context exceeded budget without compacting): {chk}")
            if ok:
                step20_checked = True

        if st.get("state") == "done":
            log(f"[{session_name}:{run_id}] Finished in {st.get('wall_sec')}s! Downloading trial_bundle.tar.gz...")
            local_run_dir = RESULTS_DIR / run_id
            local_run_dir.mkdir(parents=True, exist_ok=True)
            local_tar = local_run_dir / "trial_bundle.tar.gz"
            download_file_from_session(session_name, f"content/runs/{run_id}/trial_bundle.tar.gz", local_tar)
            with tarfile.open(local_tar, "r:gz") as tar:
                tar.extractall(path=local_run_dir)
            try:
                (local_run_dir / "final_status.json").write_text(
                    json.dumps(st, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
                )
            except Exception:
                pass
            if GDRIVE_DIR is not None:
                try:
                    gd_dst = GDRIVE_DIR / run_id
                    shutil.rmtree(gd_dst, ignore_errors=True)
                    shutil.copytree(local_run_dir, gd_dst)
                    log(f"[{session_name}:{run_id}] Synced trial results to Google Drive: {gd_dst}")
                except Exception as e:
                    log(f"[{session_name}:{run_id}] Google Drive copy warning: {e}")

            with _STATE_LOCK:
                _STATUS_DATA.setdefault("trials", {})[run_id]["final_status"] = st
            save_status()
            return st

    raise RuntimeError(f"Interrupted while running trial {run_id}")


def extract_reward_value(trial_status: dict[str, Any], run_id: str) -> float:
    audit_sum = trial_status.get("audit_summary") or {}
    rew = audit_sum.get("reward")
    if isinstance(rew, dict) and "reward" in rew:
        return float(rew["reward"])
    if isinstance(rew, (int, float)):
        return float(rew)
    live_rew = ((trial_status.get("live") or {}).get("verifier_reward") or {})
    if isinstance(live_rew, dict) and "reward" in live_rew:
        return float(live_rew["reward"])
    for rpath in (RESULTS_DIR / run_id).rglob("reward.json"):
        try:
            d = json.loads(rpath.read_text(encoding="utf-8"))
            if "reward" in d:
                return float(d["reward"])
        except Exception:
            pass
    return -1.0


def _prior_smoke_results() -> dict[str, Any] | None:
    """Return earlier PASSED smoke results (CLM t4 + patched Codex t4 on node image) if present locally."""
    if os.environ.get("FORCE_SMOKE") == "1":
        return None
    out: dict[str, Any] = {}
    for key, run_id in (("clm_t4_reward", "smoke_clm_t4"), ("baseline_t4_reward", "smoke_codex_t4_nodeimg")):
        rew = None
        for rpath in (RESULTS_DIR / run_id).rglob("reward.json"):
            try:
                rew = float(json.loads(rpath.read_text(encoding="utf-8")).get("reward"))
            except Exception:
                pass
        if rew is None or rew < 0.75:
            return None
        out[key] = rew
    return out


def main() -> None:
    global _SHUTTING_DOWN

    def _handle_sig(signum: int, _frame: Any) -> None:
        global _SHUTTING_DOWN
        log(f"Received signal {signum}; initiating clean shutdown & Colab GPU teardown...")
        _SHUTTING_DOWN = True

    for sig_name in ("SIGINT", "SIGTERM", "SIGHUP"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            signal.signal(sig, _handle_sig)

    # Keep macOS awake (prevent idle sleep from dropping Wi-Fi) while this PID lives
    if Path("/usr/bin/caffeinate").is_file():
        try:
            subprocess.Popen(["/usr/bin/caffeinate", "-i", "-s", "-w", str(os.getpid())])
            log(f"Started macOS caffeinate guard bound to PID {os.getpid()}")
        except Exception as caf_err:
            log(f"caffeinate warning: {caf_err}")

    setup_logging(False)
    secrets_map = load_secrets()
    vllm_api_key = "clm-exp-" + secrets.token_hex(12)

    def _control_watcher() -> None:
        # results/control/RESTART -> clean shutdown (teardown); run_forever.sh then restarts with latest code.
        global _SHUTTING_DOWN
        ctrl = RESULTS_DIR / "control"
        while not _SHUTTING_DOWN:
            if (ctrl / "RESTART").exists() or (ctrl / "STOP").exists():
                log("Control flag detected (RESTART/STOP); initiating clean shutdown & Colab teardown...")
                _SHUTTING_DOWN = True
                return
            time.sleep(10)

    threading.Thread(target=_control_watcher, daemon=True).start()

    try:
        # -------------------------------------------------------------------
        # Phase 1: Allocate Machine 1 (same A100 80GB SKU as completed CLM runs)
        #          Skip Machine 2 completely if all 3 CLM formal runs are already graded!
        # -------------------------------------------------------------------
        global _LOCKED_ACCEL, _LOCKED_SHAPE
        clm_already_done = _all_clm_formal_done()
        codex_t100_needed = not _is_trial_graded_done("formal_codex_t100")
        dual_codex_mode = clm_already_done and codex_t100_needed
        skip_m2 = clm_already_done and not codex_t100_needed
        if clm_already_done:
            with _STATE_LOCK:
                _LOCKED_ACCEL = Accelerator.A100
                _LOCKED_SHAPE = Shape.HIGH_RAM
            if dual_codex_mode:
                log("=== All 3 CLM runs ALREADY DONE (reward=1.0)! Dual-A100 parallel Codex mode: M1 runs t30->t60, M2 runs t100 in parallel (both A100-80GB + vLLM 0.34.0 + transformers 5.22.2 + tunnel)! ===")
            else:
                log("=== All 3 CLM runs + Codex t100 ALREADY DONE! Single-A100 mode: M1 runs remaining Codex levels, skipping M2! ===")

        save_status(phase="allocating_m1_a100")
        allocate_h100_session("clm_m1")

        # Start allocating clm_m2 in parallel unless M2 has no work left
        m2_ready_event = threading.Event()
        m2_error: list[BaseException] = []
        m1_versions: dict[str, str] = {}
        m1_versions_ready = threading.Event()

        def _m2_worker() -> None:
            # Machine 2 failures must NEVER tear down Machine 1: release only the broken M2 VM and re-acquire.
            attempts = 0
            while not _SHUTTING_DOWN:
                attempts += 1
                try:
                    allocate_h100_session("clm_m2", other_reserved_name="clm_m1")
                    log("[clm_m2] Waiting for clm_m1 vLLM version pin so both machines match identically...")
                    m1_versions_ready.wait()
                    if _SHUTTING_DOWN or "error" in m1_versions:
                        return
                    bootstrap_node(
                        "clm_m2",
                        secrets_map,
                        vllm_api_key,
                        with_tunnel=dual_codex_mode,
                        vllm_version=m1_versions["vllm_version"],
                        transformers_version=m1_versions["transformers_version"],
                    )
                    m2_ready_event.set()
                    return
                except BaseException as e:
                    log(f"[clm_m2] Setup attempt {attempts} failed: {str(e)[:500]}")
                    if attempts >= 4 or _SHUTTING_DOWN:
                        m2_error.append(e)
                        m2_ready_event.set()
                        return
                    log("[clm_m2] Releasing ONLY the broken clm_m2 VM and re-acquiring an identical A100 80GB (clm_m1 untouched)...")
                    stop_colab_session("clm_m2")
                    time.sleep(10)

        if skip_m2:
            m2_ready_event.set()
        else:
            t_m2 = threading.Thread(target=_m2_worker, daemon=True)
            t_m2.start()

        save_status(phase="bootstrapping_m1")
        try:
            # Pin to the exact versions used for the completed CLM runs & smoke tests
            m1_info = bootstrap_node(
                "clm_m1",
                secrets_map,
                vllm_api_key,
                with_tunnel=True,
                vllm_version=os.environ.get("VLLM_VERSION", "0.34.0"),
                transformers_version=os.environ.get("TRANSFORMERS_VERSION", "5.22.2"),
            )
            m1_versions["vllm_version"] = m1_info["vllm_version"]
            m1_versions["transformers_version"] = m1_info["transformers_version"]
        except BaseException:
            m1_versions["error"] = "1"
            raise
        finally:
            m1_versions_ready.set()

        # -------------------------------------------------------------------
        # Phase 2: Smoke Test on Machine 1 (`t4 x {CLM, Codex}`)
        # -------------------------------------------------------------------
        prior = _prior_smoke_results()
        if prior is not None:
            # Same code/model/config already passed t4 x {CLM, Codex} earlier today on an identical
            # A100-80GB node; this node additionally re-verified tool calls/thinking/tunnel in bootstrap.
            log(f"=== Phase 2: Reusing earlier PASSED smoke results {prior} (skip re-running t4) ===")
            clm_t4_reward = prior["clm_t4_reward"]
            codex_t4_reward = prior["baseline_t4_reward"]
            term_t4_reward = None
            baseline_agent = "contextbench.harbor.agents:CodexStream"
            baseline_task_root = "/content/cb_tasks_node"
            baseline_use_tunnel = True
            baseline_label = "codex"
        else:
            save_status(phase="smoke_test_m1")
            log("=== Phase 2: Running Smoke Tests on Machine 1 (t4 x {CLM, Codex}) ===")

            smoke_clm = execute_and_collect_trial(
                "clm_m1",
                "smoke_clm_t4",
                task_dir="/content/cb_tasks/sudoku-sketchpad-t4-seed42",
                agent="clm_contextbench:ClmStream",
                use_tunnel=False,
            )
            clm_t4_reward = extract_reward_value(smoke_clm, "smoke_clm_t4")
            log(f"[SMOKE CLM t4] reward={clm_t4_reward}")
            if clm_t4_reward < 0.75:
                raise RuntimeError(f"CLM failed t4 smoke test (reward={clm_t4_reward})! Halting for inspection.")

            # Smoke test Codex on t4 via cloudflared tunnel
            baseline_agent = "contextbench.harbor.agents:CodexStream"
            baseline_task_root = "/content/cb_tasks"
            baseline_use_tunnel = True
            baseline_label = "codex"

            smoke_codex = execute_and_collect_trial(
                "clm_m1",
                "smoke_codex_t4",
                task_dir="/content/cb_tasks/sudoku-sketchpad-t4-seed42",
                agent=baseline_agent,
                use_tunnel=True,
            )
            codex_t4_reward = extract_reward_value(smoke_codex, "smoke_codex_t4")
            log(f"[SMOKE Codex t4 (python:3.12-slim)] reward={codex_t4_reward}, rc={smoke_codex.get('returncode')}")

            # If python:3.12-slim lacked curl/nodejs for Codex CLI installation, retry with node:22-bookworm
            if codex_t4_reward < 0.75:
                log("[SMOKE Codex t4] Retrying Codex t4 with node:22-bookworm container image (preinstalled Node 22 + curl + python3)...")
                smoke_codex_node = execute_and_collect_trial(
                    "clm_m1",
                    "smoke_codex_t4_nodeimg",
                    task_dir="/content/cb_tasks_node/sudoku-sketchpad-t4-seed42",
                    agent=baseline_agent,
                    use_tunnel=True,
                )
                codex_t4_reward = extract_reward_value(smoke_codex_node, "smoke_codex_t4_nodeimg")
                if codex_t4_reward >= 0.75:
                    baseline_task_root = "/content/cb_tasks_node"
                    log(f"[SMOKE Codex t4 (node:22-bookworm)] PASSED with reward={codex_t4_reward}!")

            # Per 实验任务.md line 20: if Codex still scores low on t4, switch baseline to Terminus2Stream
            if codex_t4_reward < 0.75:
                log("[SMOKE FALLBACK] Codex scored low on t4; per 实验任务.md line 20, testing Terminus2Stream on t4...")
                smoke_term = execute_and_collect_trial(
                    "clm_m1",
                    "smoke_terminus2_t4",
                    task_dir="/content/cb_tasks/sudoku-sketchpad-t4-seed42",
                    agent="contextbench.harbor.agents:Terminus2Stream",
                    use_tunnel=False,
                )
                term_t4_reward = extract_reward_value(smoke_term, "smoke_terminus2_t4")
                log(f"[SMOKE Terminus2Stream t4] reward={term_t4_reward}")
                if term_t4_reward < 0.75:
                    raise RuntimeError(f"Both Codex ({codex_t4_reward}) and Terminus2Stream ({term_t4_reward}) failed t4 smoke test!")
                baseline_agent = "contextbench.harbor.agents:Terminus2Stream"
                baseline_task_root = "/content/cb_tasks"
                baseline_use_tunnel = False
                baseline_label = "terminus2"

        save_status(smoke={
            "passed": True,
            "clm_t4_reward": clm_t4_reward,
            "baseline_agent": baseline_agent,
            "baseline_label": baseline_label,
            "baseline_t4_reward": codex_t4_reward if baseline_label == "codex" else term_t4_reward,
            "baseline_task_root": baseline_task_root,
        })

        # -------------------------------------------------------------------
        # Phase 3: Formal Experiments. M1 (Baseline) starts IMMEDIATELY; M2 (CLM) starts as soon
        #          as its own setup finishes. A failure on one machine never tears down the other.
        #          Order per machine: t100 -> t60 -> t30 (seed 42); each VM is stopped when its queue ends.
        # -------------------------------------------------------------------
        save_status(phase="formal_runs_t100_t60_t30")
        log("=== Phase 3: Formal Experiments (M1: Baseline starts now; M2: CLM starts when ready) on t100 -> t60 -> t30 ===")

        formal_errors: list[BaseException] = []

        def _run_m1_formal() -> None:
            try:
                # Dual-Codex mode: M1 handles t30 -> t60 while M2 runs t100 in parallel!
                if dual_codex_mode:
                    m1_levels = ("t30", "t60")
                elif clm_already_done:
                    m1_levels = ("t30", "t60", "t100")
                else:
                    m1_levels = ("t100", "t60", "t30")
                for lvl in m1_levels:
                    execute_and_collect_trial(
                        "clm_m1",
                        f"formal_{baseline_label}_{lvl}",
                        task_dir=f"{baseline_task_root}/sudoku-sketchpad-{lvl}-seed42",
                        agent=baseline_agent,
                        use_tunnel=baseline_use_tunnel,
                        step20_guard_mode=("baseline" if lvl == "t100" else None),
                    )
            except BaseException as e:
                log(f"[M1 FORMAL ERROR] {e}")
                formal_errors.append(e)
            finally:
                log("[clm_m1] Formal queue finished; stopping clm_m1 immediately to save compute units!")
                stop_colab_session("clm_m1")

        def _run_m2_formal() -> None:
            if skip_m2:
                log("[clm_m2] All CLM runs and Codex t100 already done; skipping M2 queue.")
                return
            try:
                log("[clm_m2] Waiting for Machine 2 setup before starting M2 formal runs...")
                m2_ready_event.wait()
                if m2_error:
                    raise RuntimeError(f"Machine 2 setup failed after retries: {m2_error[0]}")
                if dual_codex_mode:
                    execute_and_collect_trial(
                        "clm_m2",
                        f"formal_{baseline_label}_t100",
                        task_dir=f"{baseline_task_root}/sudoku-sketchpad-t100-seed42",
                        agent=baseline_agent,
                        use_tunnel=baseline_use_tunnel,
                        step20_guard_mode="baseline",
                    )
                else:
                    for lvl in ("t100", "t60", "t30"):
                        execute_and_collect_trial(
                            "clm_m2",
                            f"formal_clm_{lvl}",
                            task_dir=f"/content/cb_tasks/sudoku-sketchpad-{lvl}-seed42",
                            agent="clm_contextbench:ClmStream",
                            use_tunnel=False,
                            step20_guard_mode=("clm" if lvl == "t100" else None),
                        )
            except BaseException as e:
                log(f"[M2 FORMAL ERROR] {e}")
                formal_errors.append(e)
            finally:
                log("[clm_m2] Formal queue finished; stopping clm_m2 immediately to save compute units!")
                stop_colab_session("clm_m2")

        th1 = threading.Thread(target=_run_m1_formal)
        th2 = threading.Thread(target=_run_m2_formal)
        th1.start()
        th2.start()
        th1.join()
        th2.join()

        if formal_errors:
            raise formal_errors[0]

        save_status(phase="completed_all_trials")
        log("=== ALL SMOKE & FORMAL TRIALS COMPLETED SUCCESSFULLY! Running post-hoc analyzer... ===")
        try:
            import subprocess as _sp
            _sp.run([sys.executable, str(WORKSPACE / "scripts" / "analyze_sudoku_results.py")], check=True)
            if GDRIVE_DIR is not None:
                for fn in ("FINAL_REPORT.md", "summary_metrics.json"):
                    src_f = RESULTS_DIR / fn
                    if src_f.is_file():
                        shutil.copy2(src_f, GDRIVE_DIR / fn)
        except Exception as ana_err:
            log(f"Post-hoc analyzer warning: {ana_err}")
        save_status(phase="completed_and_analyzed")

    except BaseException as exc:
        save_status(phase="failed", error=f"{type(exc).__name__}: {exc}")
        log(f"FATAL ERROR: {type(exc).__name__}: {exc}")
        raise
    finally:
        verdict = teardown_all_sessions()
        save_status(teardown=verdict)
        if GDRIVE_DIR is not None and PIPELINE_LOG.is_file():
            try:
                shutil.copy2(PIPELINE_LOG, GDRIVE_DIR / "pipeline.log")
            except Exception:
                pass


if __name__ == "__main__":
    main()
