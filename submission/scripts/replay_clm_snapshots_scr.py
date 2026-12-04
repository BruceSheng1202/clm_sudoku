#!/usr/bin/env python3
"""Zero-variance trajectory replay benchmark for Suffix Cache Reuse (SCR).

Replays the exact `agent/context_snapshots/turn-*.json` prompt sequence from our completed
CLM runs (`smoke_clm_t4`, `formal_clm_t30`, `formal_clm_t60`, `formal_clm_t100`) against an
OpenAI-compatible server (`vllm-scr-serve` or SGLang SCR), measuring per-turn TTFT (prefill
latency with `max_tokens=1, stream=True`) under SCR ON vs SCR OFF (`cache_salt="kvreuse:off..."`).

After running against `vllm-scr-serve`, inspect `[scr] fin ...` lines in `server.log` with:
    python context-language-models/suffix_cache_reuse/vllm/analysis/scr_report.py server.log

Example usage:
    # 1. Measure SCR ON on formal_clm_t100:
    python scripts/replay_clm_snapshots_scr.py \
        --run-dir results_clm/formal_clm_t100 \
        --api-base http://127.0.0.1:8000/v1 \
        --api-key EMPTY \
        --model qwen38-27b \
        --mode scr_on \
        --out scr_on_t100.json

    # 2. Measure SCR OFF (stock prefix-cache only) on the exact same server & prompts:
    python scripts/replay_clm_snapshots_scr.py \
        --run-dir results_clm/formal_clm_t100 \
        --api-base http://127.0.0.1:8000/v1 \
        --api-key EMPTY \
        --model qwen38-27b \
        --mode scr_off \
        --out scr_off_t100.json
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
import urllib.request
import uuid
from pathlib import Path


def find_snapshot_files(run_dir: Path) -> list[Path]:
    snaps = sorted(run_dir.rglob("context_snapshots/turn-*.json"))
    if not snaps:
        raise FileNotFoundError(f"No context_snapshots/turn-*.json found under {run_dir}")
    # Keep only pre-call ("sent" / "turn") snapshots with non-empty messages
    valid = []
    for sp in snaps:
        obj = json.loads(sp.read_text(encoding="utf-8"))
        if obj.get("messages"):
            valid.append(sp)
    return valid


def stream_ttft(
    api_base: str,
    api_key: str,
    model: str,
    messages: list[dict],
    cache_salt: str | None,
) -> tuple[float, float]:
    url = f"{api_base.rstrip('/')}/chat/completions"
    payload: dict = {
        "model": model,
        "messages": messages,
        "max_tokens": 1,
        "temperature": 0.0,
        "stream": True,
        "chat_template_kwargs": {"enable_thinking": True},
    }
    if cache_salt:
        payload["cache_salt"] = cache_salt

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    t0 = time.perf_counter()
    ttft = None
    with urllib.request.urlopen(req, timeout=300) as resp:
        for raw_line in resp:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if data_str == "[DONE]":
                break
            if ttft is None:
                ttft = time.perf_counter() - t0
    total_s = time.perf_counter() - t0
    return (ttft if ttft is not None else total_s), total_s


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-dir", required=True, type=Path, help="Path to results_clm/<run_id>")
    ap.add_argument("--api-base", default="http://127.0.0.1:8000/v1")
    ap.add_argument("--api-key", default="EMPTY")
    ap.add_argument("--model", default="qwen38-27b")
    ap.add_argument("--mode", choices=["scr_on", "scr_off"], default="scr_on")
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args()

    # Fresh unique salt per replay session so prior runs' prefix cache doesn't leak across runs
    session_tag = uuid.uuid4().hex[:10]
    cache_salt = f"kvreuse:off:{session_tag}" if args.mode == "scr_off" else f"scr_on:{session_tag}"

    snaps = find_snapshot_files(args.run_dir)
    print(f"Replaying {len(snaps)} turns from {args.run_dir} (mode={args.mode}, cache_salt={cache_salt})...")

    records = []
    for idx, sp in enumerate(snaps):
        obj = json.loads(sp.read_text(encoding="utf-8"))
        msgs = obj["messages"]
        toks = int(obj.get("tokens") or 0)
        ttft_s, total_s = stream_ttft(args.api_base, args.api_key, args.model, msgs, cache_salt)
        rec = {
            "idx": idx,
            "snapshot": sp.name,
            "tokens": toks,
            "ttft_s": round(ttft_s, 4),
            "total_s": round(total_s, 4),
        }
        records.append(rec)
        print(f"  [{idx + 1:03d}/{len(snaps):03d}] {sp.name} | tokens={toks:5d} | ttft={ttft_s:.3f}s")

    post_first_ttft = [r["ttft_s"] for r in records[1:]] or [r["ttft_s"] for r in records]
    summary = {
        "run_dir": str(args.run_dir),
        "mode": args.mode,
        "cache_salt": cache_salt,
        "n_turns": len(records),
        "sum_prompt_tokens": sum(r["tokens"] for r in records),
        "sum_ttft_s": round(sum(r["ttft_s"] for r in records), 3),
        "mean_ttft_turns_2plus_s": round(statistics.mean(post_first_ttft), 4),
        "median_ttft_turns_2plus_s": round(statistics.median(post_first_ttft), 4),
        "turns": records,
    }
    print("\n=== Summary ===")
    print(json.dumps({k: v for k, v in summary.items() if k != "turns"}, indent=2))
    if args.out:
        args.out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote {args.out}")


if __name__ == "__main__":
    main()
