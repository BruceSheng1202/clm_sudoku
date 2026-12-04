# CLM vs. Codex Summary Compaction on ContextBench `sudoku_sketchpad`

This package contains our analysis notebook, configuration manifest, lightweight aggregated metrics, and evaluation scripts for comparing **Context Language Models (`ClmStream`)** against **Codex summary compaction (`CodexStream`)** on ContextBench `sudoku_sketchpad` (`16x16`, `seed=42`, horizons `t30 / t60 / t100`) using `Qwen/Qwen3.8-27B` on NVIDIA A100-SXM4-80GB GPUs.

## Contents

- `clm_vs_codex_sudoku_report.ipynb` — Main executed report notebook containing setup details, accuracy/latency/token tables, figures, compaction audit, KV prefix-cache analysis, and discussion of CLM trade-offs. Runs standalone from `data/benchmark_data.json`.
- `data/benchmark_data.json` — Aggregated metrics, per-call context curves, compaction audit records, and prefix-cache statistics extracted from the completed runs (raw logs and checkpoints are omitted to keep the archive compact).
- `configs/experiment_manifest.json` — Exact upstream repository commits, model revision, vLLM server arguments, and agent hyperparameters.
- `scripts/cb_modal_sync.py` — Minimal `CodexStream` subclass (`CodexStreamModalSync`) that explicitly syncs `/logs/agent/codex-turn-*.jsonl` and `sessions/` after each turn under Harbor `-e modal`.
- `scripts/run_eval.py` — CLI wrapper for launching CLM or Codex Harbor trials against a vLLM endpoint.
- `scripts/replay_clm_snapshots_scr.py` — Deterministic prompt replay utility for benchmarking Suffix Cache Reuse (SCR ON vs. SCR OFF) on saved CLM trajectories.

## Reproducing the Notebook Offline

```bash
pip install jupyter matplotlib numpy pandas
jupyter notebook clm_vs_codex_sudoku_report.ipynb
```

All tables and figures in `clm_vs_codex_sudoku_report.ipynb` load from `data/benchmark_data.json` using relative paths and can be re-executed directly without external raw logs.

## Reproducing the Full Benchmark Runs

1. Install pinned upstream repositories (see `configs/experiment_manifest.json`):
   ```bash
   git clone https://github.com/facebookresearch/context-language-models.git && (cd context-language-models && git checkout 3c89408)
   git clone https://github.com/RulinShao/ContextBench.git && (cd ContextBench && git checkout d91c442)
   pip install -e ./context-language-models -e "./ContextBench[tokenizer,harbor]" "harbor==0.16.1" modal
   ```
2. Start vLLM (`vllm==0.34.0`, `transformers==5.22.2`) on an A100-80GB GPU:
   ```bash
   vllm serve Qwen/Qwen3.8-27B \
     --revision 37561816e66b5b9153b1b64c10968c18c1e6f4a0 \
     --served-model-name qwen38-27b \
     --max-model-len 65536 \
     --enable-prefix-caching \
     --enable-prompt-tokens-details \
     --enable-auto-tool-choice \
     --tool-call-parser qwen3_coder \
     --reasoning-parser qwen3
   ```
3. Run a Harbor trial (e.g., CLM or Codex on `t100`):
   ```bash
   python scripts/run_eval.py --agent clm --level t100 \
     --tasks-dir ./ContextBench/tasks \
     --api-base http://127.0.0.1:8000/v1 \
     --env modal --out-dir ./runs/clm_t100
   ```
