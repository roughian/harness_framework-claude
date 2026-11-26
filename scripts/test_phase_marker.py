"""phase_marker.py 테스트 — execute.py가 도는 동안 남기는 실행 표시와, 그 표시로 '지금 돌고 있는가'를 가리는 판정."""

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import phase_marker as pm  # noqa: E402


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init")
    return root


@pytest.fixture
def sleeper():
    """(argv 꼬리) -> 잠자는 프로세스. 끝나면 정리한다."""
    procs = []

    def start(*argv_tail):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", *argv_tail])
        procs.append(proc)
        return proc

    yield start
    for proc in procs:
        proc.kill()
        proc.wait()


class TestMarkerPath:
    def test_marker_lives_in_the_git_dir_not_the_work_tree(self, repo):
        # 작업 폴더에 두면 .gitignore에 없을 때 execute.py의 `git add -A`에 잡혀 커밋된다.
        pm.write(repo, "0-mvp", 123)
        assert pm.marker_path(repo, "0-mvp").parent == (repo / ".git").resolve()
        assert _git(repo, "status", "--porcelain") == ""

    def test_each_worktree_has_its_own_marker(self, repo, tmp_path):
        wt = tmp_path / "wt-a"
        _git(repo, "worktree", "add", "-q", str(wt), "-b", "feat-a")
        assert pm.marker_path(wt, "a") != pm.marker_path(repo, "a")

    def test_folder_that_no_longer_exists_has_no_marker(self, tmp_path):
        # 폴더만 지운 worktree는 `git worktree prune` 전까지 목록에 남는다. 그 경로를 물어도 죽지 않는다.
        assert pm.marker_path(tmp_path / "gone", "a") is None
        assert pm.is_running(tmp_path / "gone", "a") is False

    def test_folder_that_is_not_a_repo_has_no_marker(self, tmp_path):
        assert pm.marker_path(tmp_path, "a") is None
        pm.write(tmp_path, "a", 123)  # 표시를 둘 곳이 없으면 조용히 넘어간다
        assert pm.is_running(tmp_path, "a") is False

    def test_folder_that_vanishes_right_after_it_was_seen_has_no_marker(self, tmp_path, monkeypatch):
        # worktree 폴더는 지켜보는 도중에도 지워질 수 있다. 있다고 확인한 직후에 사라진 것도 '표시 없음'이다.
        # 예외로 올라가면 다른 phase를 지켜보던 run_phases.py --watch 전체가 끝난다.
        gone = tmp_path / "gone"
        seen = Path.is_dir
        monkeypatch.setattr(Path, "is_dir", lambda self, **kw: True if self == gone else seen(self, **kw))
        assert pm.marker_path(gone, "a") is None
        assert pm.is_running(gone, "a") is False


class TestIsRunning:
    def test_live_execute_process_is_running(self, repo, sleeper):
        pm.write(repo, "a", sleeper("scripts/execute.py", "a").pid)
        assert pm.is_running(repo, "a") is True

    def test_no_marker_means_not_running(self, repo):
        assert pm.is_running(repo, "a") is False

    def test_marker_that_vanishes_right_after_it_was_seen_means_the_run_ended(self, repo, monkeypatch):
        # execute.py는 끝나면서 표시를 지운다. 있다고 확인한 직후에 지워진 것은 실행이 끝났다는 뜻이지 오류가 아니다.
        marker = pm.marker_path(repo, "a")
        seen = Path.exists
        monkeypatch.setattr(Path, "exists", lambda self, **kw: True if self == marker else seen(self, **kw))
        assert pm.is_running(repo, "a") is False

    def test_dead_process_is_not_running(self, repo, sleeper):
        proc = sleeper("scripts/execute.py", "a")
        pm.write(repo, "a", proc.pid)
        proc.kill()
        proc.wait()
        assert pm.is_running(repo, "a") is False

    def test_pid_reused_by_another_program_is_not_running(self, repo, sleeper):
        # 재부팅 뒤 남은 표시의 pid를 다른 프로그램이 쓰고 있어도 실행 중으로 보지 않는다.
        pm.write(repo, "a", sleeper("scripts/test_execute.py").pid)
        assert pm.is_running(repo, "a") is False

    def test_garbage_in_marker_is_not_running(self, repo):
        pm.marker_path(repo, "a").write_text("starting\n")
        assert pm.is_running(repo, "a") is False

    def test_clear_removes_the_marker(self, repo, sleeper):
        pm.write(repo, "a", sleeper("scripts/execute.py", "a").pid)
        pm.clear(repo, "a")
        assert pm.is_running(repo, "a") is False
        pm.clear(repo, "a")  # 없어도 오류가 아니다
