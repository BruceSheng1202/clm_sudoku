#!/usr/bin/env python3
"""Post-hoc analyzer for CLM vs Codex ContextBench Sudoku experiments.

Produces:
  1. 3 levels (t100, t60, t30) x 2 methods summary table (+ t4 smoke results)
  2. Compaction-by-compaction Sudoku board inspection for Codex (comparing pre- vs post-compaction
     board states cell-by-cell against ContextBench gold.json)
  3. Two-category failure attribution (Method-intrinsic vs Process/Protocol issues)
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

WORKSPACE = Path("/Users/huanxinsheng/context_language_model")
CB_ROOT = WORKSPACE / "ContextBench"
RESULTS_DIR = WORKSPACE / "results"
sys.path.insert(0, str(CB_ROOT))

from contextbench.graders.base import messages_text  # noqa: E402
from contextbench.graders.sudoku import SYMBOLS, _parse_blocks, gold_states  # noqa: E402
from contextbench.tokens import snapshot_paths  # noqa: E402


def find_extracted_trial_dir(run_dir: Path) -> Path | None:
    out = run_dir / "out"
    if not out.is_dir():
        return None
    cands = [p.parent for p in out.rglob("agent") if p.is_dir()]
    if not cands:
        return None
    cands.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return cands[0]


def load_gold_for_level(level: str) -> tuple[int, dict[int, dict[str, str]]]:
    gold_path = CB_ROOT / "tasks" / f"sudoku-sketchpad-{level}-seed42" / "tests" / "gold.json"
    gold = json.loads(gold_path.read_text(encoding="utf-8"))
    side = int(gold["meta"]["side"])
    by_v = {v: cells for v, cells in gold_states(gold) if v > 0}
    return side, by_v


def fmt_cell_val(val: str | None) -> str:
    if not val or val == ".":
        return "."
    if val.startswith("="):
        idx = int(val[1:]) - 1
        if 0 <= idx < len(SYMBOLS):
            return SYMBOLS[idx]
    return val


def diff_cells(gold_cells: dict[str, str], pred_cells: dict[str, str]) -> list[str]:
    diffs = []
    for k in sorted(gold_cells.keys(), key=lambda x: (int(x[1:x.index("c")]), int(x[x.index("c") + 1:]))):
        gv = gold_cells[k]
        pv = pred_cells.get(k, "<missing>")
        if gv != pv:
            diffs.append(f"{k}: expected={fmt_cell_val(gv)}, got={fmt_cell_val(pv)}")
    return diffs


def analyze_single_trial(run_id: str, level: str, method_type: str) -> dict[str, Any]:
    run_dir = RESULTS_DIR / run_id
    if not run_dir.is_dir():
        return {"run_id": run_id, "missing": True}

    status = json.loads((run_dir / "status.json").read_text(encoding="utf-8")) if (run_dir / "status.json").is_file() else {}
    final_status = json.loads((run_dir / "final_status.json").read_text(encoding="utf-8")) if (run_dir / "final_status.json").is_file() else {}
    audit = json.loads((run_dir / "audit.json").read_text(encoding="utf-8")) if (run_dir / "audit.json").is_file() else {}
    trial_dir = find_extracted_trial_dir(run_dir)
    if trial_dir is None:
        return {"run_id": run_id, "missing_trial_dir": True, "status": status}

    wall_sec = final_status.get("wall_sec") or status.get("wall_sec")
    if wall_sec is None and (trial_dir / "result.json").is_file():
        try:
            from datetime import datetime as _dt
            rj = json.loads((trial_dir / "result.json").read_text(encoding="utf-8"))
            s_iso = (rj.get("agent_execution") or {}).get("started_at") or rj.get("started_at")
            e_iso = (rj.get("agent_execution") or {}).get("finished_at") or rj.get("finished_at")
            if s_iso and e_iso:
                wall_sec = round((_dt.fromisoformat(e_iso.replace("Z", "+00:00")) - _dt.fromisoformat(s_iso.replace("Z", "+00:00"))).total_seconds(), 2)
        except Exception:
            pass

    agent_dir = trial_dir / "agent"
    rew_path = trial_dir / "verifier" / "reward.json"
    reward_obj = json.loads(rew_path.read_text(encoding="utf-8")) if rew_path.is_file() else (audit.get("reward") or {})
    stream_obj = json.loads((agent_dir / "interactive_stream.json").read_text(encoding="utf-8")) if (agent_dir / "interactive_stream.json").is_file() else {}
    usage_obj = json.loads((agent_dir / "usage.json").read_text(encoding="utf-8")) if (agent_dir / "usage.json").is_file() else {}
    codex_obj = json.loads((agent_dir / "codex_stream.json").read_text(encoding="utf-8")) if (agent_dir / "codex_stream.json").is_file() else {}

    side, gold_by_v = load_gold_for_level(level)

    # Parse snapshots in order
    snaps = snapshot_paths(agent_dir)
    frames = []
    peak_tokens = 0
    for sp in snaps:
        try:
            obj = json.loads(sp.read_text(encoding="utf-8"))
        except Exception:
            continue
        tok = int(obj.get("tokens") or 0)
        peak_tokens = max(peak_tokens, tok)
        frames.append((sp.name, tok, obj.get("messages") or [], obj))

    # Count edits or compactions
    if method_type == "clm":
        n_mgmt = int(usage_obj.get("n_ctx_syncs_real") or usage_obj.get("n_ctx_syncs") or (audit.get("clm_edits") or 0))
        total_steps = int(usage_obj.get("n_lm_calls") or usage_obj.get("total_iters") or len(frames))
    else:
        comp_cnt = 0
        sessions_dir = agent_dir / "sessions"
        if sessions_dir.is_dir():
            for rf in sessions_dir.rglob("rollout-*.jsonl"):
                for ln in rf.read_text(encoding="utf-8", errors="replace").splitlines():
                    if '"compacted"' in ln:
                        try:
                            if json.loads(ln).get("type") == "compacted":
                                comp_cnt += 1
                        except Exception:
                            pass
        if comp_cnt == 0:
            comp_cnt = int(audit.get("codex_compactions") or audit.get("terminus_summarizations") or 0)
        n_mgmt = comp_cnt
        total_steps = int(codex_obj.get("n_invocations") or len(frames))

    # Track per-version board accuracy & compaction boundaries
    best_panel_by_v: dict[int, dict[str, str]] = {}
    compaction_Boundaries: list[dict[str, Any]] = []
    reminder_turns = 0
    no_tool_turns = 0
    bash_error_turns = 0

    prev_was_compaction = False
    last_board_before_comp: tuple[int | None, int] | None = None  # (ver, n_wrong_cells)

    for idx, (fname, tok, msgs, _raw) in enumerate(frames):
        txt = messages_text(msgs)
        has_handoff = (
            "Another language model started to solve this problem" in txt
            or "Continue working on this task from where the previous agent left off" in txt
        )
        # Detect compaction event between idx-1 and idx: token drop > 2500 on non-CLM or new handoff summary
        is_compaction_frame = False
        if method_type != "clm" and idx > 0:
            prev_tok = frames[idx - 1][1]
            if (prev_tok - tok > 2500) or (has_handoff and prev_tok > tok):
                is_compaction_frame = True

        blocks = _parse_blocks(txt, side)
        highest_v = None
        highest_cells = None
        for ver, cells in blocks:
            if ver is not None and ver in gold_by_v:
                # Keep best match for version
                prev_best = best_panel_by_v.get(ver)
                if prev_best is None or len(diff_cells(gold_by_v[ver], cells)) < len(diff_cells(gold_by_v[ver], prev_best)):
                    best_panel_by_v[ver] = cells
                if highest_v is None or ver >= highest_v:
                    highest_v = ver
                    highest_cells = cells

        n_wrong = len(diff_cells(gold_by_v[highest_v], highest_cells)) if (highest_v and highest_cells and highest_v in gold_by_v) else -1
        sample_diffs = diff_cells(gold_by_v[highest_v], highest_cells)[:6] if (highest_v and highest_cells and highest_v in gold_by_v) else []

        if is_compaction_frame:
            compaction_Boundaries.append({
                "snapshot": fname,
                "frame_idx": idx,
                "tokens_before": frames[idx - 1][1],
                "tokens_after": tok,
                "pre_compaction_version": last_board_before_comp[0] if last_board_before_comp else None,
                "pre_compaction_wrong_cells": last_board_before_comp[1] if last_board_before_comp else None,
                "post_compaction_visible_version": highest_v,
                "post_compaction_wrong_cells": n_wrong,
                "post_compaction_sample_diffs": sample_diffs,
            })
        if highest_v is not None:
            last_board_before_comp = (highest_v, n_wrong)

        # Process / protocol failure signals inside messages
        for m in msgs:
            if not isinstance(m, dict):
                continue
            mc = str(m.get("content") or "")
            if "Your turn ended without running `echo READY_FOR_NEXT_OP`" in mc:
                reminder_turns += 1

    # Also count exact stream log events
    stream_log = stream_obj.get("log") or []
    explanations = int(
        stream_obj.get("n_explains")
        or stream_obj.get("n_explanations")
        or sum(1 for e in stream_log if e.get("kind") in ("explain", "explanation"))
    )
    refusals = int(stream_obj.get("n_refusals") or sum(1 for e in stream_log if e.get("kind") == "refusal"))
    ops_del = int(stream_obj.get("n_ops_delivered") or 0)
    ops_tot = int(stream_obj.get("n_ops_total") or len(gold_by_v))
    term_by = stream_obj.get("terminated_by")

    # Classify missed versions into Method-intrinsic vs Process/Protocol
    missed_versions_detail = []
    method_missed_count = 0
    process_missed_count = 0
    first_wrong_version = None

    for v in sorted(gold_by_v.keys()):
        if v > ops_del:
            # Never delivered: why did run end early?
            if term_by == "budget_wall":
                method_missed_count += 1
                missed_versions_detail.append({"v": v, "category": "method", "reason": "not_delivered_after_budget_wall"})
            else:
                process_missed_count += 1
                missed_versions_detail.append({"v": v, "category": "process", "reason": f"not_delivered_{term_by}"})
        elif v not in best_panel_by_v:
            # Delivered, never displayed with this version
            if v == ops_del and term_by == "budget_wall":
                method_missed_count += 1
                missed_versions_detail.append({"v": v, "category": "method", "reason": "tripped_budget_wall_before_display"})
            else:
                process_missed_count += 1
                missed_versions_detail.append({"v": v, "category": "process", "reason": "version_skipped_or_undisplayed"})
            if first_wrong_version is None:
                first_wrong_version = v
        else:
            diffs = diff_cells(gold_by_v[v], best_panel_by_v[v])
            if diffs:
                method_missed_count += 1
                missed_versions_detail.append({
                    "v": v,
                    "category": "method",
                    "reason": f"board_cell_mismatch ({len(diffs)} cells wrong)",
                    "sample_diffs": diffs[:5],
                })
                if first_wrong_version is None:
                    first_wrong_version = v

    return {
        "run_id": run_id,
        "level": level,
        "method": method_type,
        "reward": reward_obj.get("reward"),
        "reward_versioned": reward_obj.get("reward_versioned"),
        "reward_cell": reward_obj.get("reward_cell"),
        "reward_final_em": reward_obj.get("reward_final_em"),
        "terminated_by": term_by,
        "ops_delivered": ops_del,
        "ops_total": ops_tot,
        "total_steps": total_steps,
        "n_edits_or_compactions": n_mgmt,
        "peak_context_tokens": peak_tokens or reward_obj.get("agent_peak_tokens"),
        "wall_sec": wall_sec,
        "first_wrong_version": first_wrong_version,
        "compaction_boundaries": compaction_Boundaries,
        "failure_attribution": {
            "method_intrinsic_missed_versions": method_missed_count,
            "process_protocol_missed_versions": process_missed_count,
            "protocol_missing_ready_reminders": reminder_turns,
            "protocol_non_standalone_explanations": explanations,
            "protocol_early_submit_refusals": refusals,
            "terminated_by": term_by,
        },
        "missed_versions_sample": missed_versions_detail[:15],
    }


def main() -> None:
    pipe_status = json.loads((RESULTS_DIR / "pipeline_status.json").read_text(encoding="utf-8")) if (RESULTS_DIR / "pipeline_status.json").is_file() else {}
    b_label = ((pipe_status.get("smoke") or {}).get("baseline_label")) or "codex"

    analyses: dict[str, Any] = {}
    for run_id, lvl, mtype in [
        ("smoke_clm_t4", "t4", "clm"),
        (f"smoke_{b_label}_t4", "t4", b_label),
        ("formal_clm_t30", "t30", "clm"),
        ("formal_clm_t60", "t60", "clm"),
        ("formal_clm_t100", "t100", "clm"),
        (f"formal_{b_label}_t30", "t30", b_label),
        (f"formal_{b_label}_t60", "t60", b_label),
        (f"formal_{b_label}_t100", "t100", b_label),
    ]:
        # Also check smoke_codex_t4_nodeimg if used
        if run_id == "smoke_codex_t4" and not (RESULTS_DIR / run_id).is_dir() and (RESULTS_DIR / "smoke_codex_t4_nodeimg").is_dir():
            run_id = "smoke_codex_t4_nodeimg"
        elif run_id == "smoke_codex_t4" and (RESULTS_DIR / "smoke_codex_t4_nodeimg").is_dir():
            s1 = analyze_single_trial("smoke_codex_t4", "t4", "codex")
            if (s1.get("reward") or 0) < 0.75:
                run_id = "smoke_codex_t4_nodeimg"
        analyses[f"{mtype}_{lvl}"] = analyze_single_trial(run_id, lvl, mtype)

    out_json = RESULTS_DIR / "summary_metrics.json"
    out_json.write_text(json.dumps(analyses, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Build Markdown table
    md = ["# ContextBench `sudoku_sketchpad` (seed 42) — CLM vs Codex 实验结果报告\n"]
    md.append("## 1. 正式实验汇总表（3 档 × 2 方法）\n")
    md.append("| 档位 | 方法 | 分数 (`reward`) | 版本精确分 (`reward_versioned`) | 终止原因 (`terminated_by`) | 送达步数 / 总题步 | 总交互步数 | 编辑/压缩次数 | 峰值上下文 (tokens) | 耗时 (s) |")
    md.append("|---|---|---:|---:|---|---:|---:|---:|---:|---:|")
    for lvl in ("t30", "t60", "t100"):
        for mtype, mdisp in (("clm", "CLM (`ClmStream`)"), (b_label, f"Baseline (`{b_label}`)")):
            r = analyses.get(f"{mtype}_{lvl}") or {}
            if r.get("missing"):
                md.append(f"| `{lvl}` | {mdisp} | - | - | not_run | - | - | - | - | - |")
                continue
            rew = f"{r['reward']:.3f}" if isinstance(r.get("reward"), (int, float)) else str(r.get("reward"))
            rew_v = f"{r['reward_versioned']:.3f}" if isinstance(r.get("reward_versioned"), (int, float)) else str(r.get("reward_versioned"))
            md.append(
                f"| `{lvl}` | {mdisp} | **{rew}** | {rew_v} | `{r.get('terminated_by')}` | "
                f"{r.get('ops_delivered')}/{r.get('ops_total')} | {r.get('total_steps')} | "
                f"{r.get('n_edits_or_compactions')} | {r.get('peak_context_tokens')} | {r.get('wall_sec')} |"
            )

    md.append("\n## 2. 基线逐次压缩前后棋盘核查\n")
    for lvl in ("t30", "t60", "t100"):
        r = analyses.get(f"{b_label}_{lvl}") or {}
        bounds = r.get("compaction_boundaries") or []
        md.append(f"### `{lvl}` (`first_wrong_version`: `{r.get('first_wrong_version')}`)\n")
        if not bounds:
            md.append("- 未检测到摘要压缩跳变帧。\n")
        else:
            for i, b in enumerate(bounds, 1):
                md.append(
                    f"- **第 {i} 次压缩**（快照 `{b['snapshot']}`，tokens `{b['tokens_before']} -> {b['tokens_after']}`）："
                    f"压缩前棋盘 `v{b['pre_compaction_version']}` 错格数 = `{b['pre_compaction_wrong_cells']}`；"
                    f"压缩后可见棋盘 `v{b['post_compaction_visible_version']}` 错格数 = `{b['post_compaction_wrong_cells']}`"
                    + (f"（示例差异：{', '.join(b['post_compaction_sample_diffs'])}）" if b.get("post_compaction_sample_diffs") else "")
                )
            md.append("")

    md.append("\n## 3. 失败原因双类统计\n")
    md.append("| 档位 | 方法 | 方法本身造成漏/错版本数 | 流程问题造成漏版本数 | 漏发 READY 提醒次数 | 非独立 READY 解释次数 | 提前提交拒绝次数 |")
    md.append("|---|---|---:|---:|---:|---:|---:|")
    for lvl in ("t30", "t60", "t100"):
        for mtype in ("clm", b_label):
            r = analyses.get(f"{mtype}_{lvl}") or {}
            fa = r.get("failure_attribution") or {}
            md.append(
                f"| `{lvl}` | `{mtype}` | {fa.get('method_intrinsic_missed_versions', '-')} | "
                f"{fa.get('process_protocol_missed_versions', '-')} | "
                f"{fa.get('protocol_missing_ready_reminders', '-')} | "
                f"{fa.get('protocol_non_standalone_explanations', '-')} | "
                f"{fa.get('protocol_early_submit_refusals', '-')} |"
            )

    report_path = RESULTS_DIR / "FINAL_REPORT.md"
    report_path.write_text("\n".join(md) + "\n", encoding="utf-8")
    print(f"Wrote {out_json} and {report_path}")


if __name__ == "__main__":
    main()
