"""`.gitignore` 테스트 — execute.py는 `git add -A`로 커밋하므로, 무시되지 않은 비밀값·생성물은 그대로 커밋되고 push된다."""

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _is_ignored(path: str) -> bool:
    # --no-index: 이미 추적 중인 파일이어도 무시 규칙만으로 판정한다.
    return subprocess.run(["git", "check-ignore", "-q", "--no-index", path], cwd=ROOT).returncode == 0


@pytest.mark.parametrize("path", [
    ".env", ".env.local", ".env.production", "apps/web/.env.local",
    "coverage/lcov.info", "scripts/__pycache__/x.pyc", ".pytest_cache/v/x", ".review/latest.json",
    "phases/0-mvp/step0-output.json", "phases/0-mvp/run.log",
    # Claude Code가 에이전트마다 만드는 worktree(isolation: worktree). 무시하지 않으면 `git add -A`가 저장소 안의 저장소로 커밋한다.
    ".claude/worktrees/agent-a1/src/app/page.tsx", ".claude/worktrees/agent-a1/.git",
    # cargo의 빌드 결과. 수 GB까지 커진다.
    "target/debug/app", "crates/core/target/release/libcore.rlib",
])
def test_secrets_and_generated_files_are_ignored(path):
    assert _is_ignored(path)


@pytest.mark.parametrize("path", [
    ".env.example", "src/app/page.tsx", "phases/0-mvp/index.json", "docs/PROGRESS.md",
])
def test_files_meant_for_the_repo_are_not_ignored(path):
    assert not _is_ignored(path)
