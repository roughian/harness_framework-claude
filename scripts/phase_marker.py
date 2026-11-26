"""
phase 실행 표시 — execute.py가 도는 동안 그 작업 폴더의 git 폴더에 pid를 적어 둔다.

run_phases.py는 이 표시로 '돌고 있는 phase'와 '끝내지 못하고 죽은 채 worktree만 남은 phase'를 가른다.
작업 폴더가 아니라 git 폴더에 두므로 .gitignore와 관계없이 `git add -A`에 잡히지 않는다.
"""

import re
import subprocess
from pathlib import Path
from typing import Optional

# pid가 다른 프로그램에 다시 쓰였을 수 있다(재부팅 뒤 남은 표시). 그 프로세스가 execute.py일 때만 실행 중으로 본다.
EXECUTE_COMMAND = re.compile(r"(^|[/\s])execute\.py(\s|$)")


def marker_path(worktree: Path, phase: str) -> Optional[Path]:
    """표시 파일 경로. worktree마다 git 폴더가 달라 서로 겹치지 않는다. git 저장소가 아니거나 폴더가 없으면 None
    (폴더만 지운 worktree는 `git worktree prune` 전까지 목록에 남는다)."""
    try:
        r = subprocess.run(["git", "rev-parse", "--absolute-git-dir"], cwd=worktree, capture_output=True, text=True)
    except OSError:
        # 폴더가 없다. 있는지 먼저 보고 들어가면 그 사이에 지워진 폴더에서 예외가 난다. 해 보고 없으면 없는 것이다.
        return None
    if r.returncode != 0 or not r.stdout.strip():
        return None
    return Path(r.stdout.strip()) / f"harness-run-{phase}.pid"


def write(worktree: Path, phase: str, pid: int) -> None:
    path = marker_path(worktree, phase)
    if path:
        path.write_text(f"{pid}\n")


def clear(worktree: Path, phase: str) -> None:
    path = marker_path(worktree, phase)
    if path:
        path.unlink(missing_ok=True)


def is_running(worktree: Path, phase: str) -> bool:
    """그 작업 폴더에서 이 phase의 execute.py가 지금 돌고 있는가."""
    path = marker_path(worktree, phase)
    if not path:
        return False
    try:
        pid = path.read_text().strip()
    except OSError:
        # 표시가 없다. execute.py는 끝나면서 표시를 지우므로, 있는지 본 뒤에 읽으면 그 사이에 지워질 수 있다.
        # 그 예외가 올라가면 이 phase 하나의 정상 종료가 --watch 전체를 끝낸다. 읽는 순간 없으면 끝난 것이다.
        return False
    if not pid.isdigit():
        return False
    r = subprocess.run(["ps", "-p", pid, "-o", "command="], capture_output=True, text=True)
    return bool(EXECUTE_COMMAND.search(r.stdout))
