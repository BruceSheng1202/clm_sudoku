# 实验运行日志（CLM vs Codex，ContextBench `sudoku_sketchpad` seed 42）

> 本文件由 Agent 在每次巡检时追加更新。原始机器日志见 `results/pipeline.log`、`results/pipeline_status.json`；每个 trial 的完整产物见 `results/<run_id>/`（同步到 Google Drive `clm_sudoku_contextbench_exp/`）。

## 0. 固定配置

| 项 | 值 |
|---|---|
| 模型 | `Qwen/Qwen3.8-27B` @ `37561816e66b5b9153b1b64c10968c18c1e6f4a0`（BF16，51.75 GB） |
| 服务 | vLLM `0.34.0`，`--served-model-name qwen38-27b --max-model-len 65536 --enable-auto-tool-choice --tool-call-parser qwen3_coder --reasoning-parser qwen3 --api-key <随机>`，思考默认开启 |
| GPU | 两台均为 **NVIDIA A100-SXM4-80GB（81920 MiB）**，Colab `A100 --high-mem` |
| 代码 | CLM `3c89408`，ContextBench `d91c442`，Harbor `0.16.1`，CLM skill sha16 `378c4e5d928af06f` |
| 运行 | `-e modal`，`[agent] timeout_sec = 21600.0` |
| 方法 | CLM：`clm_contextbench:ClmStream`（论文参数）；基线：`CodexStream`（见 §2 修复说明），`model_context_window = 32768` |
| 机器分工 | M1 `clm_m1`：vLLM + cloudflared 隧道，跑冒烟与 Codex 正式实验；M2 `clm_m2`：跑 CLM 正式实验 |

## 1. 时间线

| 时间 (+04:00) | 事件 |
|---|---|
| 12-01 22:20 → 12-02 15:31 | Colab CLI 抢 H100 / A100 长时间失败（大量 30s `503`）。 |
| 15:28–15:35 | 定位根因：Agent 命令运行在 Antigravity 沙箱代理 `127.0.0.1:52881` 后，该代理禁止 WebSocket 升级（`403 WebSocket upgrades are not allowed`），CLI 抢到的机器也无法执行代码。改为**由用户在 macOS 终端运行编排脚本**，Agent 通过结果文件 + Jupyter HTTP 文件接口监控。 |
| 15:36:36 | 第 1 次在用户终端启动；15:37 抢到 M1 A100-80GB。 |
| 15:41:12 | **Bug #1**：`start_bootstrap` RPC 超时重试导致远端起了两个部署进程，并发 `git clone` 同一目录失败；M1 被自动释放。修复：启动部署/启动 trial 幂等化、`git clone` 损坏自愈、部署失败原地重试 3 次。 |
| 15:43:08 | 第 2 次启动（PID 63825）。 |
| 15:48:17 | 抢到 A100 标准池 → 实测 **A100-SXM4-40GB**，自动退卡并拉黑该池。 |
| 15:49:28 | M1 = `gpu-a100-hm-euw4a0-qqgdj40pkltk`，A100-SXM4-80GB；GPU 型号锁定为 A100 80GB。 |
| 16:00:59 | M1 部署完成：vLLM 0.34.0 就绪，隧道 `/v1/responses` 200，工具调用 / 思考解析预检通过。 |
| 16:01–16:05 | `smoke_clm_t4`：**reward 1.0**（4/4，`stream_exhausted`，峰值 11,700 tokens，231 s）。 |
| 16:05–16:27 | `smoke_codex_t4`（原版 `CodexStream`）：卡在第 1 步 21 分钟。**Bug #2**（见 §2），以控制标记中止，记 `reward=-1.0`（harness 失败）。 |
| 16:27–16:35 | `smoke_codex_t4_nodeimg`（`CodexStreamModalSync`，`node:22-bookworm` 镜像）：**reward 1.0**（4/4，`stream_exhausted`，峰值 22,814 tokens，479 s，0 次压缩）。 |
| 16:35:58 | M2 = `gpu-a100-hm-ass1c0-11f3nzj86p1tn`，A100-SXM4-80GB（共探测 979 次）；开始部署，vLLM 钉在 `0.34.0`，transformers 与 M1 一致。 |
| 16:39:04 | **Bug #3**：M2 刚开机时 `start_bootstrap` 远程调用 3 次都返回空输出 → 判定 M2 失败 → 编排器**连同已就绪的 M1 一起销毁**（服务端校验 0 残留）。根因：(a) `drive.mount()` 静默挂载会让内核阻塞在交互式 OAuth 输入上，随后的执行排在它后面返回空；(b) 重试只有 3 次且复用同一个被卡住的内核；(c) M2 故障被当成全局致命错误。 |
| 16:41 | 修复：删除 `drive.mount()`（本来就从未成功，结果走本地 Google Drive 同步）；远程调用重试 8 次且每次换新内核；M2 故障只释放并重新申请 M2（最多 4 轮），**绝不影响 M1**；M1 冒烟后立即开跑 Codex 正式实验，不再等 M2；冒烟结果已存在且通过时复用（同代码同配置，新节点部署时仍会重新校验工具调用/思考解析/隧道），可用 `FORCE_SMOKE=1` 强制重跑。 |
| 17:09:39 | 第 3 次启动（PID 99744，含 Bug #3 修复）；重新抢 M1。 |
| 17:14 | 新增 `scripts/run_forever.sh` 自愈启动器（失败自动重启并加载最新代码、已完成正式 trial 断点跳过、`results/control/RESTART|STOP` 控制）；A100 标准池（40GB）默认不再请求。 |
| 17:19:59 | M1 = `gpu-a100-hm-ass1c0-m5t9rgt4hw5p`，A100-SXM4-80GB；去掉 drive.mount 后 8 秒即开始部署（之前 2–3 分钟）；首次 poll 断连 1 次后自动恢复。 |
| 17:21 | 代码层面把 M1 的 vLLM 也钉到 `0.34.0`（与冒烟一致），下次重启生效；本轮 M1 装的是最新版，部署完成后核对版本号。 |
| 17:22:49 | M2 = `gpu-a100-hm-ass1c0-3fotr2yt44d22`，A100-SXM4-80GB。 |
| 17:29:38 | M1 cloudflared 首次 60 s 内未拿到 trycloudflare URL → 部署原地重试（第 2/3 次）→ 17:30:05 隧道成功。 |
| 17:30:29 | **M1 READY**：A100-SXM4-80GB，vLLM **0.34.0**（与冒烟一致），隧道 `graphics-characteristic-programmer-seven.trycloudflare.com`。复用冒烟结果（CLM 1.0 / Codex 1.0）。 |
| 17:30:33 | **正式实验开始**：M1 `formal_codex_t100`（`CodexStreamModalSync`，`cb_tasks_node`）。 |
| 17:31:30 | M2 开始部署（vLLM 钉 0.34.0）；17:32:34 进入 start_vllm。 |

## 2. 对原始方案的偏差与修复（需写入最终报告）

1. **算力平台入口**：编排脚本改由用户在本机终端运行（Agent 沙箱代理禁止 WebSocket）。不影响实验本身。
2. **Codex 基线 harness 修复（`CodexStreamModalSync`）**
   - 现象：原版 `CodexStream` 每轮结束后从 host 侧 `logs_dir` 读取 `/logs/agent/codex-turn-NNNN.jsonl` 与 `/logs/agent/sessions/**`，前提是 `/logs/agent` 被 bind-mount（Docker）。在 `-e modal` 下这些文件直到 trial 结束才回传，导致读不到 `thread_id`、工具调用和 rollout：每轮都新开一个只收到 READY 提醒的会话，永远停在第 1 步（快照 `n_messages = 0`）。
   - 修复：子类 `cb_modal_sync:CodexStreamModalSync`（源码嵌在 `scripts/remote_worker.py`），只在每轮 `codex exec` 之后增加 `environment.download_file(codex-turn-NNNN.jsonl)`，在读 rollout 前增加 `environment.download_dir(/logs/agent/sessions)`。提示词、`exec resume`、Codex 自身压缩、快照、提醒与终止逻辑全部沿用原实现，ContextBench 源码未改动。
   - 依据：`实验任务.md` "Codex 在 t4 上分数很低说明是 harness/接口问题，要先修"。修复后 t4 = 1.0。
3. **基线沙箱镜像**：因冒烟重试路径，Codex 正式实验使用 `node:22-bookworm` 镜像（预装 Node 22），CLM 使用任务默认镜像。数独任务只涉及文件读写与 shell `echo`/`cat`，预期不影响结果。

## 3. 冒烟测试结果（t4）

| run_id | agent | reward | terminated_by | ops | 峰值 tokens | 压缩/编辑 | 耗时 |
|---|---|---:|---|---:|---:|---|---:|
| `smoke_clm_t4` | ClmStream | 1.0 | stream_exhausted | 4/4 | 11,700 | `n_ctx_syncs_real=2` | 231 s |
| `smoke_codex_t4` | CodexStream（原版） | -1.0 | killed（harness bug） | 1/4 | 0（快照为空） | — | 1268 s |
| `smoke_codex_t4_nodeimg` | CodexStreamModalSync | 1.0 | stream_exhausted | 4/4 | 22,814 | 0 次 compacted | 479 s |

观察：t4 下 Codex 首步 12.3K tokens、之后每步约 +3.5K；CLM 维持在 ~11.6K。若 t100 每步增量相近，Codex 约在第 6 步就会越过 30,720 可用预算并触发首次压缩（早于任务文档估计的 ~第 20 步）；t100 的检查点会在首次压缩或第 20/28 步时分别核对两种方法。

## 4. 正式实验（t100 → t60 → t30）

### 4.1 `t100` 实时观察

| 时间 | Codex（M1） | CLM（M2） |
|---|---|---|
| 17:30:33 / 17:40:04 | 开始 | 开始（M2 READY 17:39:59，vLLM 0.34.0） |
| 17:34–17:39 | move 1→5：12,358 → 15,854 → 19,332 → 22,806 → 26,291 tokens（≈ +3.5K/步，≈ 1.4 min/步） | — |
| 17:40–17:44 | move 5 后的第 6 次 `codex exec` 持续约 4.7 min（含压缩） | move 1→9：5,751 → ~9,860 tokens 后**保持平稳**，≈ 15 s/步，每步一次上下文编辑（`clm_edits` 8） |
| 17:43:06 | **Codex 第 1 次压缩**（rollout `compacted` 记录，摘要 16,824 字符，以 "Another language model started to solve this problem…" 开头的 handoff 摘要） | |

**Codex 第 1 次压缩核查（对照 `tests/gold.json`）**：压缩前最新棋盘 v5 错格 **0/256**；压缩后摘要中保留的棋盘 v5 错格 **0/256** → 首次压缩**没有**丢失或改坏棋盘状态。（脚本：`scratch/inspect_codex_compaction.py`，原始 rollout 快照：`results/.live_formal_codex_t100_rollout.jsonl`）

**`t100` 首次超预算检查（编排器自动门禁，均 PASSED）**：
- Baseline（17:44:41）：`moves_seen=6, codex_compacted_records=1, handoff=1, latest=13,094, peak=26,291` → ✅ 压缩后上下文从 26.3K 降到 13.1K。
- CLM（17:46:37）：`moves_seen=20, clm_edit_notes=19, latest=9,833, peak=9,870` → ✅ 每步都编辑了 `LIVE_CTX_MAIN.txt`，上下文远低于 29K 门槛。

| 时间 | Codex（M1） | CLM（M2） |
|---|---|---|
| 17:44–17:50 | move 6→10：13,094 → 16,556 → 20,028 → 23,494 → 26,961（压缩后同样 ≈ +3.5K/步，预计 ~move 11 第 2 次压缩） | move 11→40，上下文恒定 9,82x–9,87x，≈ 14 s/步 |
| 17:52:19 | **Codex 第 2 次压缩**（摘要 13,629 字符） | |
| 17:58 | move 11：17,101 tokens | move 66，仍恒定 ~9.86K |

**Codex 第 2 次压缩核查**：压缩前棋盘 v10 错格 **0/256**。这次的摘要**没有贴完整棋盘**，而是写成"增量式"：列出 v1–v10 每一步改动（如 `v10 (2,2)=4`）+ "其余格与 v0 相同"，并依赖 replacement history 里保留的原始任务说明（含 v0 初始盘）和全部 11 条用户 move 消息。压缩后 Codex 首个输出的棋盘 v11 错格 **0/256** → 这次从 v0 + 改动列表**正确重建**了棋盘。
- 风险观察：第 1 次摘要贴完整棋盘，第 2 次改为"v0 + 改动列表"，摘要策略不稳定；随着改动列表变长，重建难度上升，是后续出错的潜在来源，需继续逐次核查。

| 时间 | Codex（M1） | CLM（M2） |
|---|---|---|
| 17:59–18:00 | move 12→13：20,589 → 24,062 | — |
| 18:03:08 | **Codex 第 3 次压缩**（摘要 19,561 字符，这次又贴回完整棋盘） | |
| 18:06:28 | | **`formal_clm_t100` 完成**（见下表）；18:06:34 M2 自动开始 `formal_clm_t60` |
| 18:07–18:10 | move 14→16：17,614 → 21,197 → 24,766；之后进入第 4 次压缩轮 | |
| 18:18 | | t60 move 18，上下文稳定 ~15.9K（峰值 16,936），≈ 40 s/步（t60 每步的棋盘/上下文比 t100 大） |
| 18:20–18:29 | move 18→20；第 5 次压缩后 move 20 = 17,827 tokens。**进度：20 步 / 58 min**（含 5 次压缩），折算全程 ≈ 4.8 h | t60 move 57，上下文仍 ~15.9K |
| 18:29:37 | — | **`formal_clm_t60` 完成**：**reward = 1.000**（60/60，`stream_exhausted`，58 次编辑，峰值 16,936，1,370 s）；18:29:53 自动开跑 `formal_clm_t30` |
| 18:42:04 | move 25（26,588 tokens，第 6 次压缩后） | **`formal_clm_t30` 完成**：**reward = 1.000**（30/30，`stream_exhausted`，28 次编辑，峰值 12,077，679 s）；18:42:08 **M2 队列全部完成，自动释放 A100 80GB** |
| 18:48–18:51 | move 26→28（第 7 次压缩后 17,001 → 20,515 → 23,991 tokens；前 7 次压缩前后棋盘全部 0/256 错格） | — |
| 18:52:39 | **事故（Modal 额度耗尽）**：`formal_codex_t100` 在第 29/100 步（运行 4,925 s）时，Modal 强制销毁沙箱（`NotFoundError: Modal Sandbox ... has already shut down`）；随后 `formal_codex_t60`（9.08 s）与 `formal_codex_t30`（9.07 s）启动即报错：`ResourceExhaustedError: Workspace ac-KCRu8dFryNOfBiKfiAOBmA has exceeded its spend limit` | — |
| 18:55 | M1 自动释放 A100 80GB，服务端校验 `colab sessions` = **0 台残留**。 | — |
| 20:54 | 用户已为 Modal 充值。已将中断的 3 个 Codex 目录归档至 `results/_archive_modal_spend_limit_20261202_1855/`；已升级编排器进入**单机补跑模式**（严格锁定 `A100 80GB` + `vLLM 0.34.0` + `transformers 5.22.2` 与已完成 CLM 组 100% 同口径，自动跳过 CLM 3 档与 M2 分配，断点续跑并修复 `wall_sec` 落盘）。 | — |
| 20:59:42 | 通过 `run_forever.sh` 启动单机补跑（PID 94133）；`21:02:17` 仅用 2.5 min（38 次探测）即拿到 `gpu-a100-hm-euw4a0-3cyl8hsd8010a`（A100-SXM4-80GB）；`21:04:23` 已完成 vLLM 0.34.0 + Harbor 装机，进入 `start_vllm`。 | — |
| 21:12:41 | **M1 READY**（A100-SXM4-80GB，vLLM `0.34.0`，`transformers 5.22.2`，隧道 `kilometers-cam-champion-operators.trycloudflare.com`）；已确认跳过 M2 与 CLM 3 档。`21:12:43` 正式开跑补跑版 `formal_codex_t100`（Modal 沙箱正常建起，确认充值生效）。 | — |
| 21:30–21:52 | 补跑版 `formal_codex_t100` 推进至 **move 15/100**（`24,986` tokens），第 1–3 次压缩（`v5`、`v9`、`v13`）前后棋盘均 **0/256 错格**；自动门禁检查于 move 6 通过（`passed=True`）。 | — |
| 21:59–22:22 | 补跑版 `formal_codex_t100` 推进至 **move 24/100**（`20,491` tokens，峰值 `26,827`），累计 **6 次压缩**（`v5/v9/v13/v16/v19/v22`）；第 6 次摘要（12,427 字符）未贴完整棋盘但 `v23` 重建后仍 **0/256 错格**。 | — |
| 22:33–22:52 | 补跑版 `formal_codex_t100` 推进至 **move 32/100**（`25,625` tokens），累计 **9 次压缩**。关键现象：(1) 第 7 次压缩前后 `v26` 出现 **1/256 错格**（并在第 8 次压缩前自纠回 0/256，`v27–v31` 全对）；(2) **摘要膨胀加速**：摘要字符数从第 1 次 `17,096` 持续膨胀到第 9 次 `25,246`（压缩后起始上下文已达 `22,122` tokens，现在几乎每 2 步就触发一次压缩，32 步耗时 100 min）。 | — |
| 23:03–23:24 | 补跑版 `formal_codex_t100` 推进至 **move 37/100**（`24,757` tokens，运行 132 min），累计 **11 次压缩**（`#10 v33` 26,054 字符、`#11 v35` 27,170 字符，前后棋盘仍 **0/256 错格**）；因每 2–3 步即触发 ~9–10 min 的长压缩生成，近 30 分钟仅前进 5 步。 | — |
| 23:26–00:07 | 补跑版 `formal_codex_t100` 推进至 **move 47/100**（`24,819` tokens，已运行 175 min），累计 **16 次压缩**（`#12 v38` → `#16 v46` 全部 **0/256 错格**，但摘要已膨胀至 **29,153 字符**，锁定为严格**每 2 步压缩一次**，均速 ~4.75 min/步）。 | — |
| 00:26–14:13 | **夜间断连事故**：`formal_codex_t100` 推进至 **move 50/100**（第 18 次压缩后 `20,973` tokens）后，MacBook 于 ~`00:48` 进入深度睡眠（日志出现 1–2 小时大跨度间隔），导致 Colab 保活中断并在 ~`03:00` 回收了 `clm_m1`（`Colab session 'clm_m1' disappeared!`）；原 `poll_trial` 将 `disappeared!` 误判为临时错误而空转未触发重启。 | — |
| 14:14 | **自动热修复并重启**：(1) `poll_trial` 检测到 `disappeared!` 立即抛异常退出，让 `run_forever.sh` 自动重新抢卡续跑；(2) 单机补跑 Codex 队列调整为 **`t30 → t60 → t100`**（先花 ~1.2h 和 ~2.5h 把 `t30`、`t60` 永久落盘，最后冲刺 5–6h 的 `t100`）；(3) 写入 `results/control/RESTART` 触发 `run_forever.sh` 自动无感重启。 | — |
| 14:17 | **升级为双 A100 并行补跑 Codex**：按用户要求启用双机并行——**M1** 跑 `formal_codex_t30 → t60`（~3.7h），**M2** 同步开 `cloudflared` 隧道跑 `formal_codex_t100`（~5.5h），两台均严格锁定 `A100-80GB + vLLM 0.34.0 + transformers 5.22.2`，每台跑完即刻销毁；已再次触发 `RESTART` 自动切入双机并行版。 | — |
| 14:18–14:20 | 双机并行版（PID 92323）自动拉起；50 秒即抢到 M1 `gpu-a100-hm-euw4a0-1comgjotdy18`（A100-SXM4-80GB）并开始装机；M2 同步高频抢占第 2 台 A100-80GB。 | — |
| 14:23–14:30 | **双机全部抢卡成功并开跑**：`14:23:23` 抢到 M2 `gpu-a100-hm-ass1c0-1ge9d36wtu8cn`（A100-SXM4-80GB）；`14:29:55` **M1 READY**（vLLM `0.34.0`，隧道 `face-miracle-drain-delicious.trycloudflare.com`）并于 `14:29:58` 开跑 **`formal_codex_t30`**；`14:30:01` M2 开始部署（`with_tunnel=True`，vLLM `0.34.0`），就绪后并行开跑 **`formal_codex_t100`**。 | — |
| 14:41–14:46 | M1 `formal_codex_t30` 顺利推进至 **move 4/30**（`24,833` tokens，即将第 1 次压缩）；M2 因新加坡区 `cloudflared` 临时波动且原正则误匹配 `api.trycloudflare.com` 导致建隧道失败，M2 已自动单独释放重抢（**M1 完全未受影响**）。已热修 `remote_worker.py`（排除 `api.trycloudflare.com` + 内置 4 次自动切换 `--protocol http2` 重试），M2 新卡就绪时自动上传生效。 | — |
| 14:46–15:07 | M1 `formal_codex_t30` 推进至 **21/30 步**（`26,180` tokens），前 3 次压缩（`v5/v11/v20`）前后棋盘均 **0/256 错格**，预计 ~15–20 分钟内完成 `t30`。M2 已抢到新 A100-80GB（`117tfxdgsa6sd`）并加载完 vLLM `0.34.0`，但 `trycloudflare.com` 返回 `503 [10000] Tunnelstore request failed`；已向 M2 热上传 `localhost.run` 零配置 HTTPS 隧道兜底，下一轮原地重试将直接启用并启动 `formal_codex_t100`。 | — |
| 15:17–15:24 | **M1 `formal_codex_t30` 完成**：**reward = 1.000**（30/30，`stream_exhausted`，5 次压缩，峰值 26,180 tokens，耗时 **2,809 s** / 46.8 min，已同步 Google Drive）；`15:17:03` M1 自动开跑 **`formal_codex_t60`**（已到 move 3/60）。M2 换卡 `2sscsgoeyjamz` 已加载好 vLLM `0.34.0`，因 `localhost.run` 在 Colab 缺默认 SSH 密钥，已热上传含临时 ed25519 密钥的 `localhost.run / serveo / pinggy / cloudflared` 多路隧道兜底。 | — |
| 15:24–15:33 | **双机满速并行**：`15:24:22` **M2 READY**（A100-SXM4-80GB，vLLM `0.34.0`，隧道 `species-naval-serving-specialists.trycloudflare.com`）并于 `15:24:39` 开跑 **`formal_codex_t100`**（已到 move 4/100，`22,751` tokens）；M1 **`formal_codex_t60`** 推进至 move 4/60（`23,311` tokens）。 | — |
| 16:04 | 双机均稳定推进：**M1 `formal_codex_t60`** 至 **14/60 步**（3 次压缩：`v5/v7/v11`，全部 **0/256 错格**）；**M2 `formal_codex_t100`** 至 **~13/100 步**（3 次压缩：`v5/v10/v12`，全部 **0/256 错格**）。 | — |
| 16:51 | 双机平稳推进：**M1 `formal_codex_t60`** 至 **28/60 步**（`21,306` tokens，累计 8 次压缩，`#5–#8` `v18/v23/v26/v28` 全部 **0/256 错格**）；**M2 `formal_codex_t100`** 至 **28/100 步**（`26,251` tokens，累计 7 次压缩）。 | — |
| 17:51 | 双机零报错推进：**M1 `formal_codex_t60`** 至 **39/60 步**（`25,326` tokens，累计 13 次压缩，每 2 步压缩一次，预计 `19:30–19:50` 完成）；**M2 `formal_codex_t100`** 至 **45/100 步**（`26,968` tokens，累计 13 次压缩，第 13 次压后降至 `16,513` tokens 提速至每 4 步一压，过去 1 小时推进 17 步）。 | — |
| 18:52 | 双机零报错推进：**M1 `formal_codex_t60`** 至 **48/60 步**（`23,712` tokens，累计 18 次压缩，仅剩 12 步，预计 `~19:50–20:00` 完结并释放 M1）；**M2 `formal_codex_t100`** 至 **54/100 步**（`24,419` tokens，累计 18 次压缩，已突破昨晚第 50 步记录）。 | — |
| 19:48–19:52 | **M1 `formal_codex_t60` 完成并立即释放 M1**：**reward = 1.000**（60/60，`stream_exhausted`，**25 次压缩**，3 次非独立 READY 解释，峰值 `27,116` tokens，耗时 **16,234 s / 4.51 h**，是 CLM `t60` 耗时的 **11.8×**；已同步 Google Drive，`19:48:19` M1 已销毁）。**M2 `formal_codex_t100`** 推进至 **69/100 步**（`24,968` tokens，累计 25 次压缩）。 | — |
| 20:27–21:25 | **M2 `formal_codex_t100` 完成收官并立即释放 M2**：自第 80 步起进入“每步必压”抖动（`v80/81/82/83/83`，摘要膨胀至最高 **39,474 字符**），于 `21:25:18` 触及 21,600 s（6 h）`timeout` 结束：**reward = 0.880**（88/100 匹配，89/100 送达，`reward_final_em = 0.000`，**36 次压缩**全部 `0/256` 错格，峰值 `27,035` tokens）。`21:25:52` M2 已销毁，`21:25:57` 服务端零残留校验 `remaining_assignments_count = 0`。 | — |

**Codex 逐次压缩核查汇总（t100，对照 gold）**

| # | 时间 | 压缩前最新棋盘 | 摘要里的棋盘 | 压缩后首个输出棋盘 |
|---|---|---|---|---|
| 1 | 13:43:06Z | v5，错 0/256 | v5，错 0/256（完整棋盘） | v6，错 0/256 |
| 2 | 13:52:19Z | v10，错 0/256 | 无完整棋盘（v0 + 改动列表） | v11，错 0/256 |
| 3 | 14:03:08Z | v14，错 0/256 | v14，错 0/256（完整棋盘） | v14，错 0/256 |
| 4 | ~14:14Z | v16，错 0/256 | — | v17，错 0/256 |
| 5 | 14:24:54Z | v20，错 0/256 | v20，错 0/256（完整棋盘，摘要 21,417 字符） | v20，错 0/256 |
| 6 | 14:34:24Z | v23，错 0/256 | v23，错 0/256（完整棋盘，摘要 22,322 字符） | v23，错 0/256 |
| 7 | ~14:47Z | v25，错 0/256 | — | v26，错 0/256（至 v28 全对；v29 时 Modal 额度耗尽沙箱被杀） |

**节奏与耗时预估**：Codex 每 ~4 步压缩一次，每次压缩所在的那一轮 `codex exec` 要 ~5 min（压缩本身是一次 ~30K 输入的长生成，A100 上解码 ~27.5 tok/s）；普通步 ~1.4 min。按此估算 t100 全程 ≈ 100×1.4 + 25×5 ≈ **4.4 小时**，接近 21,600 s（6 h）的 agent 超时上限，可能以 `timeout` 结束——若发生，归入"方法本身的代价"（摘要压缩需要额外的长生成）还是"流程问题"需要在报告里单独讨论。CLM 全程 26 min。

### 4.2 结果表（随完成逐行填写）

| 档位 | 方法 | reward | reward_versioned | terminated_by | 送达/总步数 | 总交互步数 | 编辑/压缩次数 | 峰值上下文 | 耗时 |
|---|---|---:|---:|---|---:|---:|---:|---:|---:|
| t100 | CLM | **1.000** | 1.000 | `stream_exhausted` | 100/100 | 100 | 98 次编辑 | 9,881 | 1,570 s |
| t100 | Codex | **0.880** | 0.880 | `timeout` | 89/100 | 88 | 36 次压缩 | 27,035 | 21,655 s |
| t60 | CLM | **1.000** | 1.000 | `stream_exhausted` | 60/60 | 61 | 58 次编辑 | 16,936 | 1,370 s |
| t60 | Codex | **1.000** | 1.000 | `stream_exhausted` | 60/60 | 63 | 25 次压缩 | 27,116 | 16,234 s |
| t30 | CLM | **1.000** | 1.000 | `stream_exhausted` | 30/30 | 30 | 28 次编辑 | 12,077 | 679 s |
| t30 | Codex | **1.000** | 1.000 | `stream_exhausted` | 30/30 | 30 | 5 次压缩 | 26,180 | 2,809 s |

`formal_clm_t100` 审计要点：100 次 op 中 99 次由独立的 `echo READY_FOR_NEXT_OP` 释放，顺序违规 0，拒绝 0，解释 0；全程平均上下文 9,808 tokens。

## 5. 巡检记录

| 时间 | 状态 |
|---|---|
| 16:37 | 两个冒烟均通过；M2 部署中。 |
