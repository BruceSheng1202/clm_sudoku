#!/usr/bin/env python3
"""Run a ContextBench sudoku_sketchpad trial (CLM or Codex) via Harbor.

Assumes a vLLM OpenAI-compatible server is already running for the target model
(see configs/experiment_manifest.json for the exact vLLM serve flags).

Example:
    OPENAI_API_KEY=EMPTY python scripts/run_eval.py \\
        --agent clm --level t100 \\
        --tasks-dir ../ContextBench/tasks \\
        --api-base http://127.0.0.1:8000/v1 \\
        --env modal \\
        --out-dir ./runs/clm_t100
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

MODEL_NAME = "openai/qwen38-27b"
AGENT_MAP = {
    "clm": "clm_contextbench:ClmStream",
    "codex": "cb_modal_sync:CodexStreamModalSync",
    "codex_docker": "contextbench.harbor.agents:CodexStream",
}


def build_harbor_cmd(args: argparse.Namespace) -> list[str]:
    task_dir = Path(args.tasks_dir) / f"sudoku-sketchpad-{args.level}-seed{args.seed}"
    if not task_dir.is_dir():
        raise FileNotFoundError(f"Task directory not found: {task_dir}")

    agent_cls = AGENT_MAP[args.agent]
    cmd = [
        "harbor",
        "trials",
        "start",
        "-p",
        str(task_dir),
        "-e",
        args.env,
        "--agent-import-path",
        agent_cls,
        "-m",
        args.model,
        "--agent-timeout",
        str(args.timeout_sec),
        "--trials-dir",
        str(args.out_dir),
    ]

    if args.agent == "clm":
        cmd.extend(["--ak", f"api_base={args.api_base}"])
    else:
        cmd.extend(
            [
                "--ak",
                f"api_base={args.api_base}",
                "--ak",
                f"context_window={args.context_budget}",
                "--ak",
                f"auto_compact_limit={args.auto_compact_limit}",
            ]
        )

    return cmd


def main() -> int:
    parser = argparse.ArgumentParser(description="Launch a CLM or Codex Harbor evaluation trial.")
    parser.add_argument("--agent", choices=sorted(AGENT_MAP), required=True)
    parser.add_argument("--level", choices=["t4", "t30", "t60", "t100"], required=True)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--tasks-dir", required=True, help="Path to ContextBench/tasks")
    parser.add_argument("--api-base", default="http://127.0.0.1:8000/v1")
    parser.add_argument("--model", default=MODEL_NAME)
    parser.add_argument("--env", choices=["modal", "docker"], default="modal")
    parser.add_argument("--context-budget", type=int, default=32768)
    parser.add_argument("--auto-compact-limit", type=int, default=24576)
    parser.add_argument("--timeout-sec", type=int, default=21600)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env.setdefault("OPENAI_API_KEY", "EMPTY")
    env["OPENAI_BASE_URL"] = args.api_base

    scripts_dir = str(Path(__file__).resolve().parent)
    env["PYTHONPATH"] = f"{scripts_dir}:{env.get('PYTHONPATH', '')}".rstrip(":")

    cmd = build_harbor_cmd(args)
    print("Running:", " ".join(cmd), flush=True)
    if args.dry_run:
        return 0
    return subprocess.run(cmd, env=env).returncode


if __name__ == "__main__":
    sys.exit(main())
