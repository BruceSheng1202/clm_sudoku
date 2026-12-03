#!/bin/zsh
# Self-healing launcher for the CLM vs Codex experiment.
# Start ONCE in a normal macOS Terminal:
#     zsh /path/to/workspace_user/context_language_model/scripts/run_forever.sh
#
# - If the orchestrator exits with an error, it is restarted automatically (after its own
#   mandatory Colab teardown), re-reading the latest scripts so code fixes take effect.
# - Completed trials are kept in results/; pipeline resumes from where it can.
# - Stops for good when: pipeline phase == completed_and_analyzed, or results/control/STOP exists,
#   or MAX_RESTARTS is reached.
# - An agent may request a clean restart (e.g. to load a fix) by creating results/control/RESTART;
#   the orchestrator then shuts down cleanly (teardown) and this loop starts it again.

ROOT=/path/to/workspace_user/context_language_model
PY=/opt/anaconda3/bin/python
CTRL=$ROOT/results/control
MAX_RESTARTS=${MAX_RESTARTS:-20}
mkdir -p "$CTRL"
rm -f "$CTRL/STOP" "$CTRL/RESTART"

i=0
while (( i < MAX_RESTARTS )); do
  i=$((i + 1))
  echo "[run_forever] $(date '+%F %T') starting orchestrator (run $i/$MAX_RESTARTS)"
  "$PY" -m py_compile "$ROOT/scripts/run_sudoku_experiment.py" "$ROOT/scripts/remote_worker.py" || { echo "[run_forever] compile error, retry in 60s"; sleep 60; continue; }
  "$PY" "$ROOT/scripts/run_sudoku_experiment.py"
  rc=$?
  phase=$("$PY" -c "import json;print(json.load(open('$ROOT/results/pipeline_status.json')).get('phase',''))" 2>/dev/null)
  echo "[run_forever] $(date '+%F %T') orchestrator exited rc=$rc phase=$phase"
  if [[ "$phase" == "completed_and_analyzed" ]]; then echo "[run_forever] experiment complete"; break; fi
  if [[ -f "$CTRL/STOP" ]]; then echo "[run_forever] STOP requested"; break; fi
  rm -f "$CTRL/RESTART"
  sleep 30
done
/opt/anaconda3/bin/colab sessions
