### formal_codex_t60

- trial dir: `/content/runs/formal_codex_t60/out/sudoku-sketchpad-t60-seed42__weGsEDc`
- agent wall: 2026-12-03T11:17:32.575308Z -> 2026-12-03T15:47:31.317718Z
- reward: reward=1, matched=60, total=60, reward_versioned=1, reward_content=1, grader_valid=1, agent_peak_tokens=2.712e+04, graded_from=snapshots
- terminated_by: **stream_exhausted**; ops delivered 60/60; refusals 0; explanations 3
- stream identity: count 60, sha256 64adb618af2e14d2..., removed from container: True
- op headers in snapshots (63 frames): first appearance by role {'user': 60} -> 60 op user turns vs 60 delivered
- delivery log: 60 ops; op 0 at start; 59 released by a standalone readiness command, 0 otherwise; snapshot order check (last command before each op k>=1 is the readiness command): 0 violation(s); echo output line present before each op k>=1: 0/59 (+23 delivered right after a harness summary/compaction, which replaces the prior output)
- peak context: 27116 tokens (budget 32768, usable 30720)
- codex compactions (rollout `compacted` records): 25
- snapshot fidelity: 63 sent snapshots; transitions append-only 38, changed by a recorded event 24 compaction summary, unexplained 0
- sudoku versions missed among delivered moves: 0; not delivered (run ended): 0

Excerpts:

- op header:

  ```
  === board 1 move v1 (59 op(s) remaining after this) ===
  ```
- readiness command:

  ```
  echo READY_FOR_NEXT_OP
  ```
- answer block:

  ```
  [tool] <<<SKETCHPAD BEGIN>>>
  VERSION: 1
  (1,1,9) (1,2,8) (1,3,.) (1,4,G) (1,5,6) (1,6,7) (1,7,C) (1,8,.) (1,9,.) (1,10,5) (1,11,.) (1,12,.) (1,13,.) (1,14,E) (1,15,.) (1,16,4)
  (2,1,.) (2,2,.) (2,3,.) (2,4,E) (2,5,.) (2,6,.) (2,7,B) (2,8,.) (2,9,D) (2,10,.) (2,11,8) (2,12,.) (2,13,.) (2,14,.) (2,15,.) (2,16,6)
  (3,1,5) (3,2,.) (3,3,B) (3,4,.) (3,5,.) (3,6,E) (3,7,2) (3,8,.) (3,9,.) (3,10,.) (3,11,6) (3,12,.) (3,13,9) (3,14,.) (3,15,.) (3,16,8)
  (4,1,F) (4,2,.) (4,3,.) (4,4,7) (4,5,8) (4,6,.) (4,7,.) (4,8,9) (4,9,.) (4,10,3) (4,11,.) (4,12,.) (4,13,.) (4,14,A) (4,15,.) (4,16,.)
  (5,1,.) (5,2,C) (5,3,A) (5,4,.) (5,5,.) (5,6,.) (5,7,.) (5,8,.) (5,9,.) (5,10,4) (5,11,.) (5,12,.) (5,13,.) (5,14,.) (5,
  [...]
  ```

Flags: 36 op(s) delivered without the echo's output line READY_FOR_NEXT_OP before them (ops [1, 2, 3, 5, 6, 8, 9, 10]...): the readiness command may not have run

