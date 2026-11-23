"""`.gitattributes` 테스트 — 병렬 phase가 각자 끝에 덧붙인 기록 파일을 main에 merge할 때 충돌 없이 양쪽을 모두 남긴다."""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _git(repo, *args, check=True):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          cwd=repo, check=check, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "PROGRESS.md").write_text("# PROGRESS\n\n")
    (tmp_path / "docs" / "LESSONS.md").write_text("# LESSONS\n\n- [2026-01-01] 기존 규칙 [키: a]\n")
    shutil.copy(ROOT / ".gitattributes", tmp_path / ".gitattributes")
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def _phase_branch(repo, name):
    """execute.py와 worker가 phase 브랜치에서 하는 것처럼 PROGRESS와 LESSONS 끝에 덧붙이고 커밋한다."""
    _git(repo, "checkout", "-q", "-b", f"feat-{name}", "main")
    with open(repo / "docs" / "PROGRESS.md", "a", encoding="utf-8") as f:
        f.write(f"\n## 2026-11-24 {name} — completed\n- step 0 x: {name} 산출물\n- 커밋: main..{name}1234\n\n")
    with open(repo / "docs" / "LESSONS.md", "a", encoding="utf-8") as f:
        f.write(f"- [2026-11-24] {name}에서 배운 규칙 [키: {name}]\n")
    _git(repo, "commit", "-q", "-am", f"docs(progress): {name} completed")
    _git(repo, "checkout", "-q", "main")


def test_two_parallel_phases_merge_without_conflict(repo):
    # 두 phase가 같은 파일의 끝에 서로 다른 줄을 붙인다. 기본 merge는 두 번째 phase부터 항상 충돌한다.
    _phase_branch(repo, "a")
    _phase_branch(repo, "b")
    _git(repo, "merge", "-q", "--no-edit", "feat-a")
    merged = _git(repo, "merge", "-q", "--no-edit", "feat-b", check=False)
    assert merged.returncode == 0, merged.stdout + merged.stderr
    progress = (repo / "docs" / "PROGRESS.md").read_text()
    lessons = (repo / "docs" / "LESSONS.md").read_text()
    for name in ("a", "b"):
        assert f"## 2026-11-24 {name} — completed" in progress and f"- 커밋: main..{name}1234" in progress
        assert f"{name}에서 배운 규칙" in lessons
    assert "<<<<<<<" not in progress + lessons
