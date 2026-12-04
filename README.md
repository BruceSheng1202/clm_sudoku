# CLM vs. Codex on ContextBench `sudoku_sketchpad` (`seed 42`)

Complete empirical evaluation, full trial artifacts (`t4 / t30 / t60 / t100`), presentation notebooks (English & Chinese), and **Suffix Cache Reuse (SCR)** replay suite comparing **Context Language Models (`clm_contextbench:ClmStream`)** against **Codex Summary Compaction (`contextbench.harbor.agents:CodexStream` / `CodexStreamModalSync`)** using **`Qwen/Qwen3.8-27B`** on identical **NVIDIA A100-SXM4-80GB** GPUs.

- **Compact Standalone Code Submission (`< 1 MB`, all-English, runs offline)**: [`submission/`](submission/) · [`submission/clm_vs_codex_sudoku_report.ipynb`](submission/clm_vs_codex_sudoku_report.ipynb)
- **Presentation Notebook (English, executed with interactive tables & figures)**: [`CLM_vs_Codex_Sudoku_Report_EN.ipynb`](CLM_vs_Codex_Sudoku_Report_EN.ipynb)
- **Presentation Notebook (Chinese, executed)**: [`CLM_vs_Codex_Sudoku_Report.ipynb`](CLM_vs_Codex_Sudoku_Report.ipynb)
- **Full Technical Report**: [`reports/FINAL_REPORT.md`](reports/FINAL_REPORT.md)
- **Experiment Log**: [`reports/EXPERIMENT_LOG.md`](reports/EXPERIMENT_LOG.md)
- **Structured Metrics & Teardown Audit**: [`reports/summary_metrics.json`](reports/summary_metrics.json) · [`reports/teardown_verification.json`](reports/teardown_verification.json)

---

## 1. Executive Summary — Formal 3×2 Comparison (`t30 / t60 / t100`, `seed 42`)

| Horizon | Method | `reward` | `final_em` | Termination | Ops Delivered | Peak Context (tok) | Mean Context (tok) | Edits / Compactions | Agent Wall Time | Codex / CLM Speedup |
|---|---|---:|---:|---|---:|---:|---:|---:|---:|---:|
| **`t30`** | **CLM (`ClmStream`)** | **1.000** | **1.000** | `stream_exhausted` | 30 / 30 | **12,077** | **11,851** | 28 edits | **10.8 min** (`646.6 s`) | **1.00×** |
| **`t30`** | Codex (`CodexStream`) | 1.000 | 1.000 | `stream_exhausted` | 30 / 30 | 26,180 | 20,304 | 5 compactions | 45.9 min (`2,755.2 s`) | **4.26× slower** |
| **`t60`** | **CLM (`ClmStream`)** | **1.000** | **1.000** | `stream_exhausted` | 60 / 60 | **16,936** | **15,681** | 58 edits | **22.3 min** (`1,340.7 s`) | **1.00×** |
| **`t60`** | Codex (`CodexStream`) | 1.000 | 1.000 | `stream_exhausted` | 60 / 60 | 27,116 | 21,499 | 25 compactions | 270.0 min (`16,198.7 s`) | **12.08× slower** |
| **`t100`** | **CLM (`ClmStream`)** | **1.000** | **1.000** | `stream_exhausted` | 100 / 100 | **9,881** | **9,808** | 98 edits | **25.7 min** (`1,540.3 s`) | **1.00×** |
| **`t100`** | Codex (`CodexStream`) | **0.880** | **0.000** | **`timeout` (6h)** | 89 / 100 | 27,035 | 22,158 | 36 compactions | 360.0 min (`21,600.0 s`) | **>14.02× slower** |

### Core Findings
1. **In-place context editing scales near-linearly**: CLM achieves **1.000 reward & 1.000 final_em** on all horizons (`t30 / t60 / t100`), finishing `t100` in **25.7 min** with a flat **9.8K-token** working memory (`15.4 s/op`).
2. **Summary compaction collapses via summary inflation & 1-move thrashing**: On `t100`, Codex preserved **0/256 cell errors** across all 36 compactions — it did **not** hallucinate the board. Instead, its compaction summary inflated from **15.5K → 39.5K chars** (`+155%`), leaving almost zero headroom below the compaction threshold. By step 40+, Codex triggered a compaction after **almost every single move** (and **double-compacted** on versions `v48, v57, v83`), burning the entire **6-hour (`21,600 s`) timeout** at step 89/100.
3. **Empirical Limitations & Trade-offs of CLM** (detailed in Section 6 of [`CLM_vs_Codex_Sudoku_Report_EN.ipynb`](CLM_vs_Codex_Sudoku_Report_EN.ipynb)):
   - **Standard KV prefix-cache invalidation**: Every in-place edit invalidates suffix KV caches under stock vLLM prefix caching (motivating **Suffix Cache Reuse / SCR** below).
   - **Sensitive to prompt/skill engineering & editing discipline**: On `t60`, CLM kept slightly less tidy history (`16.9K` peak vs `9.9K` on `t100`), showing sensitivity to how aggressively the model prunes its own live context.
   - **Single-model dependence on reliable edit-tool execution**: Editing errors (if unguarded) would corrupt the single live truth buffer without an automatic rollback log unless explicitly designed.
   - **Auditability & reasoning trace loss**: Stripping `<think>...</think>` blocks and overwriting past turns saves tokens but drops native chain-of-thought provenance from live context (recovered here via `context_snapshots/`).
   - **Best suited for structured mutable-state tasks**: Advantages are largest on evolving state/codebases and smaller on append-only or single-shot QA tasks.

### Key Visuals

![Core Performance Comparison](reports/figures_en/fig1_core_comparison_en.png)

![Per-Turn Token Dynamics](reports/figures_en/fig2_token_dynamics_en.png)

![Codex Summary Inflation and Thrashing](reports/figures_en/fig3_summary_inflation_thrashing_en.png)

---

## 2. Experimental Alignment Checklist (Exact Reproducibility & SCR Reference)

Machine-readable manifest: [`configs/experiment_manifest.json`](configs/experiment_manifest.json). When benchmarking **Suffix Cache Reuse (SCR ON vs. OFF)** or reproducing our baselines, keep every variable below strictly identical:

| 维度 | 固定值 / 校验指纹 |
|---|---|
| **评测基准与任务** | ContextBench `sudoku_sketchpad`，`seed = 42`，档位：`t4`（冒烟）、`t30`、`t60`、`t100` |
| **代码版本** | `facebookresearch/context-language-models` @ `3c89408`<br>`RulinShao/ContextBench` @ `d91c442`<br>`harbor == 0.16.1` |
| **CLM 代码指纹** | `{"context_env": "414f8f05b93d", "harness": "5f1a5defc251", "combined": "a0b224bbc615", "package": "2feef816912c"}` |
| **CLM Skill 校验** | `clm_exp/skills/clm/sudoku_sketchpad.md`（已附在 `tasks_and_skills/skills/clm/sudoku_sketchpad.md`）<br>`SHA-256[:16] = 378c4e5d928af06f`，`instruction_sha16 = eea0eb63d8475b10` |
| **题目流 SHA-256** | `t4`: `ac97f1ee4014a052ee05d2715974e7eade611a2edf3b1e015779cb8af5218fca`<br>`t30`: `749131977fe258da42b6fefc85a7820768a9b4ad0a84d0dcd83b85633859d062`<br>`t60`: `64adb618af2e14d21a3a6b273e7398677eab1f613478953ec7a5a59e63bef055`<br>`t100`: `9bd5817069dfeac3f27a66b76e0bd170e1760c03b5bdc00d5c63e3e9a9e4abc9` |
| **模型与权重版本** | `Qwen/Qwen3.8-27B` @ `--revision 37561816e66b5b9153b1b64c10968c18c1e6f4a0`（BF16，51.75 GB）<br>混合架构：`Qwen3_5ForConditionalGeneration`（48 层 GatedDeltaNet 线性注意力 + 16 层全注意力 GQA） |
| **硬件与推理引擎** | 单卡 **NVIDIA A100-SXM4-80GB**，`vLLM 0.34.0`，`transformers 5.22.2`，`-e modal` |
| **vLLM 服务端参数** | `--served-model-name qwen38-27b --max-model-len 65536 --enable-auto-tool-choice --tool-call-parser qwen3_coder --reasoning-parser qwen3`（思考模式保持默认开启） |
| **CLM Agent 参数** | `clm_contextbench:ClmStream` 默认 `PAPER_KWARGS`：`context_budget_tokens=32768`, `context_budget_reserve_tokens=2048`, `max_tokens=8192`, `temperature=0.7`, `top_p=0.95`, `observation_max_chars=50000`, `max_num_retry_on_limit=0`, `allow_edit_growth="fit"`, `enable_thinking=True`, `send_chat_template_kwargs=True`；`[agent] timeout_sec = 21600.0` |
| **Codex Agent 参数** | `cb_modal_sync:CodexStreamModalSync`（`CodexStream` 的 Modal 日志同步包装器，行为与官方完全一致，额外在每轮后从 Modal 容器同步 `codex-turn-*.jsonl` 与 `sessions/` 到 `/logs/agent`）；`context_window=32768`, `auto_compact_limit=24576`, `max_tokens=8192`, `timeout_sec=21600.0` |

---

## 3. CLM 基线明细（Stock vLLM 0.34.0，单卡 A100-SXM4-80GB）

完整明细见 [`results_clm/clm_baseline_summary.json`](results_clm/clm_baseline_summary.json)，每轮的原始快照、编辑记录与评分文件见 `results_clm/<run_id>/`。

| 档位 | `reward` | `terminated_by` | 送达步数 | LM 调用数 | 实际上下文编辑次数 (`n_ctx_syncs_real`) | 累计输入 Prompt Tokens | 峰值上下文 (tokens) | 平均上下文 (tokens) | 总 LLM 耗时 (s) | 编辑后单步中位 LLM 耗时 (s) | Agent 总墙钟 (s) |
|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `t4`（冒烟） | **1.000** | `stream_exhausted` | 4/4 | 4 | 2 | 45,493 | 11,700 | 10,572.7 | 199.0 | 15.6 | 207.1 |
| `t30` | **1.000** | `stream_exhausted` | 30/30 | 30 | 28 | 401,303 | 12,077 | 11,850.9 | 575.9 | 14.0 | 646.6 |
| `t60` | **1.000** | `stream_exhausted` | 60/60 | 61 | 58 | 1,080,659 | 16,936 | 15,681.4 | 1,209.6 | 13.7 | 1,340.7 |
| `t100` | **1.000** | `stream_exhausted` | 100/100 | 100 | 98 | 1,109,266 | 9,881 | 9,808.4 | 1,330.8 | 12.6 | 1,540.3 |

> **为什么 `sudoku_sketchpad` 非常适合测 Suffix Cache Reuse（SCR）**：
> 从第 2 步起，CLM 几乎**每一步**都会直接原地编辑 `/tmp/.live_ctx/LIVE_CTX_MAIN.txt` 中间的棋盘状态，同时模板会自动剥离上一轮 assistant 的 `<think>...</think>` 思考块。在标准 Prefix Caching 下，每次中间编辑或剥离思考块都会导致编辑点之后的全部不变后缀被迫重新 prefill；而 SCR 会重定位（relocate）所有存活后缀的 KV 并重旋转 RoPE 位置编码（对 48 层 GatedDeltaNet 则从快照恢复循环状态）。

---

## 4. Suffix Cache Reuse (SCR) 复现对比方式

### 方式 A：零方差轨迹回放对比（强烈推荐先做，100% 相同 Prompt 序列）

`results_clm/*/out/*/agent/context_snapshots/turn-*.json` 保存了我们跑出的每一轮真实发给模型的完整 `messages`（已包含 `LIVE_CTX_MAIN.txt` 原地编辑与思考块剥离）。直接用 [`scripts/replay_clm_snapshots_scr.py`](scripts/replay_clm_snapshots_scr.py) 回放（`max_tokens=1, stream=True`），可以**完全消除温度采样带来的轨迹差异**，精确对比同一引擎下 **SCR ON** vs **SCR OFF** 的 Prefill TTFT、Relocated Token 占比与 Prefix-Reuse FLOPs：

```bash
# 1. 启动带 SCR 的服务端（以官方 context-language-models/suffix_cache_reuse/vllm 为例）
vllm-scr-serve Qwen/Qwen3.8-27B \
  --revision 37561816e66b5b9153b1b64c10968c18c1e6f4a0 \
  --served-model-name qwen38-27b \
  --max-model-len 65536 \
  --enable-prefix-caching \
  --enable-auto-tool-choice --tool-call-parser qwen3_coder \
  --reasoning-parser qwen3 \
  > server_scr.log 2>&1 &

# 2. 回放 t100（SCR ON）
python scripts/replay_clm_snapshots_scr.py \
  --run-dir results_clm/formal_clm_t100 \
  --api-base http://127.0.0.1:8000/v1 \
  --model qwen38-27b \
  --mode scr_on \
  --out scr_on_t100.json

# 3. 在同一个服务上通过 cache_salt="kvreuse:off:..." 回放完全相同的 t100（SCR OFF 对照）
python scripts/replay_clm_snapshots_scr.py \
  --run-dir results_clm/formal_clm_t100 \
  --api-base http://127.0.0.1:8000/v1 \
  --model qwen38-27b \
  --mode scr_off \
  --out scr_off_t100.json

# 4. 用官方分析器统计 prefix hit / relocated / forwarded tokens 与 PFLOPs
python /path/to/context-language-models/suffix_cache_reuse/vllm/analysis/scr_report.py server_scr.log
```

### 方式 B：端到端 Harbor 实跑对比（同时检验 SCR 的任务准确率无损性 + 端到端耗时）

```bash
# 环境安装（与本实验完全对齐）
git clone https://github.com/facebookresearch/context-language-models.git && cd context-language-models && git checkout 3c89408 && cd ..
git clone https://github.com/RulinShao/ContextBench.git && cd ContextBench && git checkout d91c442 && cd ..
pip install -e ./context-language-models -e "./ContextBench[tokenizer,harbor]" "harbor==0.16.1" modal

# 启动单次 Harbor 评测（以 t100 为例，本地有 Docker 时也可将 -e modal 换为 -e docker）
OPENAI_API_KEY=EMPTY OPENAI_BASE_URL=http://127.0.0.1:8000/v1 \
harbor trials start \
  -p ./tasks_and_skills/sudoku-sketchpad-t100-seed42 \
  -e modal \
  -a clm_contextbench:ClmStream \
  -m openai/qwen38-27b \
  --agent-kwarg api_base=http://127.0.0.1:8000/v1 \
  --agent-timeout 21600 \
  --trials-dir ./runs_scr_on/t100
```

> **重要版本提示（避坑）**：
> 1. 官方 `context-language-models/suffix_cache_reuse/vllm` 默认在 import 时检查 `vllm == 0.19.1`（SGLang 版对应 `sglang == 0.5.16`），而我们上面跑标准 CLM vs Codex 基线用的是 `vllm == 0.34.0`。
> 2. 请先验证 `Qwen/Qwen3.8-27B`（`Qwen3_5ForConditionalGeneration`）在你使用的 `vllm` / `sglang` 版本上能否直接加载；若需在更高版本 vLLM 上挂载 `vllm_scr`，需设置环境变量 `KVREUSE_ALLOW_UNTESTED_VLLM=1` 并确认 scheduler 接口兼容。
> 3. **无论选用哪个引擎版本，请务必在该同一引擎版本下成对运行 `KVREUSE_ENABLED=1`（SCR ON）与 `KVREUSE_ENABLED=0`（SCR OFF）**，保证算子、CUDA Graph 与线性注意力缓存模式（`mamba_cache_mode=align`、`KVREUSE_SSM_SAVE=end|boundary`）严格控制变量。

---

## 5. Repository Layout

- [`CLM_vs_Codex_Sudoku_Report_EN.ipynb`](CLM_vs_Codex_Sudoku_Report_EN.ipynb) — Executed English presentation notebook (full analysis, charts & CLM limitations)
- [`CLM_vs_Codex_Sudoku_Report.ipynb`](CLM_vs_Codex_Sudoku_Report.ipynb) — Executed Chinese presentation notebook
- [`reports/`](reports/) — [`FINAL_REPORT.md`](reports/FINAL_REPORT.md), [`EXPERIMENT_LOG.md`](reports/EXPERIMENT_LOG.md), [`summary_metrics.json`](reports/summary_metrics.json), [`teardown_verification.json`](reports/teardown_verification.json), high-DPI PNG figures (`figures_en/`, `figures/`)
- [`configs/experiment_manifest.json`](configs/experiment_manifest.json) — Frozen commits, file hashes, model revision, vLLM & agent parameters
- [`tasks_and_skills/`](tasks_and_skills/) — Patched `t4 / t30 / t60 / t100` (`seed 42`, `timeout_sec = 21600.0`) tasks and `sudoku_sketchpad.md` skill
- [`scripts/`](scripts/) — `run_sudoku_experiment.py`, `remote_worker.py`, `analyze_sudoku_results.py`, `run_forever.sh`, `replay_clm_snapshots_scr.py`
- [`results_clm/`](results_clm/) — Complete CLM artifacts (`smoke_clm_t4`, `formal_clm_t30`, `formal_clm_t60`, `formal_clm_t100`, including `context_snapshots/`, `trajectory.json`, `timing.json`, `usage.json`, `reward.json`, `audit.md`)
- [`results_codex/`](results_codex/) — Complete Codex artifacts (`smoke_codex_t4`, `smoke_codex_t4_nodeimg`, `formal_codex_t30`, `formal_codex_t60`, `formal_codex_t100`, including `sessions/*.jsonl`, `codex-turn-*.jsonl`, `timing.json`, `reward.json`, `audit.md`)
