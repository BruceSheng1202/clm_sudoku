### formal_codex_t100

- trial dir: `/content/runs/formal_codex_t100/out/sudoku-sketchpad-t100-seed42__b5bSYh7`
- agent wall: 2026-12-03T11:25:18.749093Z -> 2026-12-03T17:25:18.791344Z
- **exception**: AgentTimeoutError: Agent execution timed out after 21600.0 seconds
- reward: reward=0.88, matched=88, total=100, reward_versioned=0.88, reward_content=0.88, grader_valid=1, agent_peak_tokens=2.704e+04, graded_from=snapshots
- terminated_by: **timeout**; ops delivered 89/100; refusals 0; explanations 0
- stream identity: count 100, sha256 9bd5817069dfeac3..., removed from container: True
- op headers in snapshots (88 frames): first appearance by role {'user': 88} -> 88 op user turns vs 89 delivered
- delivery log: 89 ops; op 0 at start; 88 released by a standalone readiness command, 0 otherwise; snapshot order check (last command before each op k>=1 is the readiness command): 0 violation(s); echo output line present before each op k>=1: 1/88 (+35 delivered right after a harness summary/compaction, which replaces the prior output)
- peak context: 27035 tokens (budget 32768, usable 30720)
- codex compactions (rollout `compacted` records): 36
- snapshot fidelity: 88 sent snapshots; transitions append-only 52, changed by a recorded event 35 compaction summary, unexplained 0
- sudoku versions missed among delivered moves: 1; not delivered (run ended): 11
  - v89 (op 88, move v89): never displayed with this VERSION

Excerpts:

- op header:

  ```
  === board 1 move v1 (99 op(s) remaining after this) ===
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

Flags: ops seen as user turns in snapshots = 88, delivered = 89; 52 op(s) delivered without the echo's output line READY_FOR_NEXT_OP before them (ops [1, 2, 3, 4, 6, 7, 8, 10]...): the readiness command may not have run

