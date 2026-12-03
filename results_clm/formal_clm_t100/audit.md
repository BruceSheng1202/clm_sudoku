### formal_clm_t100

- trial dir: `/content/runs/formal_clm_t100/out/sudoku-sketchpad-t100-seed42__uq3DEKi`
- agent wall: 2026-12-02T13:40:20.942197Z -> 2026-12-02T14:06:01.206340Z
- reward: reward=1, matched=100, total=100, reward_versioned=1, reward_content=1, grader_valid=1, agent_peak_tokens=9881, graded_from=snapshots
- terminated_by: **stream_exhausted**; ops delivered 100/100; refusals 0; explanations 0
- stream identity: count 100, sha256 9bd5817069dfeac3..., removed from container: True
- op headers in snapshots (102 frames): first appearance by role {'user': 100} -> 100 op user turns vs 100 delivered
- delivery log: 100 ops; op 0 at start; 99 released by a standalone readiness command, 0 otherwise; snapshot order check (last command before each op k>=1 is the readiness command): 0 violation(s); echo output line present before each op k>=1: 99/99
- peak context: 9881 tokens (budget 32768, usable 30720)
- CLM context edits (n_ctx_syncs_real): 98

  one edit (command head, harness note):

  ```
  python3 - <<'PY' && echo READY_FOR_NEXT_OP
  import pathlib, re
  f = '/tmp/.live_ctx/LIVE_CTX_MAIN.txt'; t = open(f).read()
  ...
  [LIVE_CTX_MAIN.txt: edit applied — context ~9369->9348 tokens, 5 turns]
  ```
- snapshot fidelity: 100 sent snapshots; transitions append-only 1, changed by a recorded event 98 CLM context edit, unexplained 0
  - CLM edits whose editing command is visible in the new turn: 98/98
- sudoku versions missed among delivered moves: 0; not delivered (run ended): 0

Excerpts:

- op header:

  ```
  === board 1 move v1 (99 op(s) remaining after this) ===
  ```
- readiness command:

  ```
  cat <<'EOF'
  <<<SKETCHPAD BEGIN>>>
  VERSION: 1
  (1,1,9) (1,2,8) (1,3,.) (1,4,G) (1,5,6) (1,6,7) (1,7,C) (1,8,.) (1,9,.) (1, [...] ,5) (16,10,.) (16,11,.) (16,12,6) (16,13,.) (16,14,.) (16,15,.) (16,16,E)
  <<<SKETCHPAD END>>>
  EOF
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

Flags: none from the checks above.

