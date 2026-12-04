"""CodexStream wrapper for non-bind-mounted Harbor backends (e.g., Modal).

ContextBench's CodexStream reads /logs/agent/codex-turn-NNNN.jsonl and
/logs/agent/sessions/** from the host logs directory immediately after each
in-sandbox turn. That works with Docker bind mounts, whereas Modal only syncs
logs at trial completion. This subclass downloads the turn log and session
directory explicitly after each turn while keeping prompts, resume logic,
compaction settings, and snapshot collection unchanged.
"""

import json
import shlex
import shutil
from pathlib import Path

from contextbench.harbor.wrap import CodexStream


class CodexStreamModalSync(CodexStream):
    async def _turn(self, environment, prompt, n):
        await self._cb_put_text(environment, prompt, str(self._WORK / "prompt.txt"))
        model = (self.model_name or "").split("/")[-1]
        head = "codex exec"
        if self.thread_id:
            head = f"codex exec resume {shlex.quote(self.thread_id)}"
        log = f"/logs/agent/codex-turn-{n:04d}.jsonl"
        cmd = (
            "if [ -s ~/.nvm/nvm.sh ]; then . ~/.nvm/nvm.sh; fi; "
            f"{head} {self.COMPAT_FLAGS if self.cb_compat else ''} "
            "--dangerously-bypass-approvals-and-sandbox --skip-git-repo-check "
            f"--model {shlex.quote(model)} --json "
            f'-- "$(cat {self._WORK / "prompt.txt"})" 2>&1 </dev/null | tee {log}'
        )
        await environment.exec(cmd, env=self._env(), timeout_sec=self.cb_turn_timeout)
        path = self.logs_dir / Path(log).name
        try:
            await environment.download_file(log, path)
        except Exception as exc:
            print(f"[cb_modal_sync] download {log} failed: {exc}", flush=True)
        events = []
        text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
        for ev in events:
            if ev.get("type") == "thread.started" and ev.get("thread_id"):
                self.thread_id = ev["thread_id"]
        return events

    async def _session_messages(self, environment):
        home = self._REMOTE_CODEX_HOME.as_posix()
        await environment.exec(
            f"rm -rf /logs/agent/sessions; cp -R {home}/sessions /logs/agent/sessions",
            env=self._env(),
            timeout_sec=120,
        )
        local = self.logs_dir / "sessions"
        shutil.rmtree(local, ignore_errors=True)
        try:
            await environment.download_dir("/logs/agent/sessions", local)
        except Exception as exc:
            print(f"[cb_modal_sync] download sessions failed: {exc}", flush=True)
        return await super()._session_messages(environment)
