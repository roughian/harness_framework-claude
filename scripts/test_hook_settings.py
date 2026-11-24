"""`.claude/settings.json` 훅 연결 테스트 — 훅은 테스트가 있는 scripts/hooks의 스크립트만 부른다.

settings.json에 셸 명령을 바로 적으면 종료 코드·stderr 규칙(차단은 exit 2 + stderr, 또는 permissionDecision "deny")을
테스트할 수 없다. 그렇게 적힌 Stop 훅이 실패를 exit 1로 돌려, 아무것도 막지 못하고 Claude에게 전달도 되지 않았다.
"""

import json
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOOK_COMMAND = re.compile(r'^"\$CLAUDE_PROJECT_DIR"/(scripts/hooks/([\w-]+)\.sh)$')


def _hook_commands():
    hooks = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))["hooks"]
    return [(event, hook["command"]) for event, entries in hooks.items() for entry in entries
            for hook in entry["hooks"]]


def test_every_hook_runs_a_tested_executable_script():
    commands = _hook_commands()
    assert commands
    for event, command in commands:
        match = HOOK_COMMAND.match(command)
        assert match, f"{event}: 인라인 명령 대신 scripts/hooks의 스크립트를 건다 — {command}"
        script = ROOT / match.group(1)
        assert script.is_file() and os.access(script, os.X_OK), f"{event}: {script} 없음 또는 실행 권한 없음"
        test_file = ROOT / "scripts" / f"test_{match.group(2).replace('-', '_')}.py"
        assert test_file.is_file(), f"{event}: {script.name}의 테스트({test_file.name})가 없다"


def test_stop_hook_runs_stop_verify():
    assert ("Stop", '"$CLAUDE_PROJECT_DIR"/scripts/hooks/stop-verify.sh') in _hook_commands()


def _handlers(event):
    hooks = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))["hooks"]
    return [(entry.get("matcher", ""), hook) for entry in hooks.get(event, []) for hook in entry["hooks"]]


def test_guards_block_when_they_cannot_run():
    # 훅이 죽거나 시간을 넘기면 기본은 '통과'다. 막으려고 둔 가드는 그때도 막아야 한다.
    guards = _handlers("PreToolUse")
    assert guards
    for matcher, hook in guards:
        assert hook.get("onFailure") == "block", f"PreToolUse[{matcher}]에 onFailure: block이 없다"


def test_implementer_subagent_is_verified_when_it_stops():
    # settings.json의 Stop 훅은 메인 세션이 멈출 때만 돈다. 서브에이전트가 끝날 때는 SubagentStop이 돈다.
    stops = [(matcher, hook["command"]) for matcher, hook in _handlers("SubagentStop")]
    assert ("implementer", '"$CLAUDE_PROJECT_DIR"/scripts/hooks/stop-verify.sh') in stops
