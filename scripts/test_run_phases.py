"""run_phases.py 테스트 — 지금 시작할 수 있는 독립 phase를 상한까지 worktree로 함께 띄운다."""

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import run_phases as rp  # noqa: E402


def _index(*phases):
    return {"phases": list(phases)}


def _phase(name, status="pending", depends_on=None):
    phase = {"dir": name, "status": status}
    if depends_on:
        phase["depends_on"] = depends_on
    return phase


class TestReadyPhases:
    def test_independent_phases_start_together(self):
        ready, _ = rp.ready_phases(_index(_phase("a"), _phase("b")), running=set(), limit=3)
        assert [p["dir"] for p in ready] == ["a", "b"]

    def test_phase_waits_for_unfinished_dependency(self):
        ready, waiting = rp.ready_phases(_index(_phase("a"), _phase("c", depends_on=["a"])), running=set(), limit=3)
        assert [p["dir"] for p in ready] == ["a"]
        assert "c: a 끝나기를 기다림" in waiting

    def test_phase_starts_after_dependency_completed(self):
        index = _index(_phase("a", "completed"), _phase("c", depends_on=["a"]))
        ready, _ = rp.ready_phases(index, running=set(), limit=3)
        assert [p["dir"] for p in ready] == ["c"]

    def test_finished_or_stuck_phases_are_skipped(self):
        index = _index(_phase("a", "completed"), _phase("b", "blocked"), _phase("e", "error"))
        assert rp.ready_phases(index, running=set(), limit=3)[0] == []

    def test_running_phase_is_not_started_again(self):
        ready, _ = rp.ready_phases(_index(_phase("a"), _phase("b")), running={"a"}, limit=3)
        assert [p["dir"] for p in ready] == ["b"]

    def test_running_phases_count_against_limit(self):
        ready, waiting = rp.ready_phases(_index(_phase("a"), _phase("b"), _phase("c")), running={"x"}, limit=2)
        assert [p["dir"] for p in ready] == ["a"]
        assert "c: 동시 실행 상한 2개 도달" in waiting

    def test_merged_phase_worktree_does_not_hold_a_slot(self):
        index = _index(_phase("a", "completed"), _phase("b"), _phase("c"), _phase("d", depends_on=["a"]))
        ready, _ = rp.ready_phases(index, running={"a", "b", "c"}, limit=3)
        assert [p["dir"] for p in ready] == ["d"]

    def test_stalled_phase_is_neither_restarted_nor_counted(self):
        # 죽은 채 worktree만 남은 phase가 자리를 차지하면 다음 phase가 영영 시작되지 않는다.
        index = _index(_phase("a"), _phase("b"), _phase("c"), _phase("d"))
        ready, waiting = rp.ready_phases(index, running={"a"}, limit=2, stalled={"b"})
        assert [p["dir"] for p in ready] == ["c"]
        assert waiting == ["d: 동시 실행 상한 2개 도달"]


class TestLaunchedPhases:
    def test_reads_feat_branches_and_paths_from_worktrees(self):
        out = ("worktree /repo\nHEAD 1\nbranch refs/heads/main\n\n"
               "worktree /wt-a\nHEAD 2\nbranch refs/heads/feat-a\n\n"
               "worktree /wt-x\nHEAD 3\nbranch refs/heads/other\n")
        done = subprocess.CompletedProcess([], 0, stdout=out, stderr="")
        with patch.object(rp.subprocess, "run", return_value=done):
            assert rp.launched_phases(Path("/repo")) == {"a": Path("/wt-a")}


class TestIsStalled:
    @staticmethod
    def _worktree(tmp_path, status=None):
        wt = tmp_path / "wt-a"
        (wt / "phases").mkdir(parents=True)
        if status:
            (wt / "phases" / "index.json").write_text(json.dumps(_index(_phase("a", status), _phase("b"))))
        return wt

    def test_running_phase_is_not_stalled(self, tmp_path):
        with patch.object(rp.phase_marker, "is_running", return_value=True):
            assert rp.is_stalled(self._worktree(tmp_path, "pending"), "a") is False

    def test_dead_phase_that_never_settled_is_stalled(self, tmp_path):
        with patch.object(rp.phase_marker, "is_running", return_value=False):
            assert rp.is_stalled(self._worktree(tmp_path, "pending"), "a") is True

    def test_dead_phase_without_an_index_is_stalled(self, tmp_path):
        # phases/를 커밋하지 않고 띄워 index.json 없이 바로 죽은 경우
        with patch.object(rp.phase_marker, "is_running", return_value=False):
            assert rp.is_stalled(self._worktree(tmp_path), "a") is True

    def test_phase_whose_folder_was_deleted_is_stalled(self, tmp_path):
        # 폴더만 지운 worktree는 prune 전까지 `git worktree list`에 남는다. 그 경로를 살피다 죽으면 아무 phase도 못 띄운다.
        assert rp.is_stalled(tmp_path / "gone", "a") is True

    @pytest.mark.parametrize("status", ["completed", "blocked", "error"])
    def test_settled_phase_waiting_for_merge_or_a_human_is_not_stalled(self, tmp_path, status):
        with patch.object(rp.phase_marker, "is_running", return_value=False):
            assert rp.is_stalled(self._worktree(tmp_path, status), "a") is False


@pytest.fixture
def repo(tmp_path):
    """phases/ 가 아직 커밋되지 않은 저장소."""
    root = tmp_path / "repo"
    (root / "phases" / "a").mkdir(parents=True)
    (root / "phases" / "b").mkdir()
    (root / "phases" / "index.json").write_text(json.dumps(_index(_phase("a"), _phase("b"))))
    for name in ("a", "b"):
        (root / "phases" / name / "index.json").write_text(json.dumps({"phase": name, "steps": []}))
    (root / "README.md").write_text("x\n")
    _git(root, "init", "-q")
    _git(root, "add", "README.md")
    _commit(root, "init")
    return root


def _git(root, *args):
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout


def _commit(root, message):
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", message)


class TestUncommittedPhaseFiles:
    def test_untracked_phase_files_are_reported(self, repo):
        assert rp.uncommitted_phase_files(repo, "a")

    def test_committed_phase_is_clean(self, repo):
        _git(repo, "add", "-A")
        _commit(repo, "phases")
        assert rp.uncommitted_phase_files(repo, "a") == []

    def test_edit_after_commit_is_reported(self, repo):
        _git(repo, "add", "-A")
        _commit(repo, "phases")
        (repo / "phases" / "a" / "step0.md").write_text("# Step 0\n")
        assert rp.uncommitted_phase_files(repo, "a") == ["phases/a/step0.md"]
        assert rp.uncommitted_phase_files(repo, "b") == []


class TestMain:
    @pytest.fixture(autouse=True)
    def _wired(self, repo, monkeypatch):
        monkeypatch.setattr(rp, "ROOT", repo)
        monkeypatch.setattr(rp.cfg, "load_config", lambda: {"parallel": {"max_worktrees": 3}})
        monkeypatch.setattr(sys, "argv", ["run_phases.py"])
        self.launch = MagicMock()
        monkeypatch.setattr(rp, "launch", self.launch)

    def test_uncommitted_phases_are_not_launched_and_the_run_fails(self, repo, capsys):
        # worktree는 커밋된 내용으로 만들어진다. 그대로 띄우면 execute.py가 index.json을 못 찾고 바로 죽는데 "시작"만 찍혔다.
        assert rp.main() == 1
        self.launch.assert_not_called()
        out = capsys.readouterr().out
        assert "커밋되지 않은" in out and "시작:" not in out

    def test_committed_phases_are_launched(self, repo, capsys):
        _git(repo, "add", "-A")
        _commit(repo, "phases")
        assert rp.main() == 0
        assert [c.args[0]["dir"] for c in self.launch.call_args_list] == ["a", "b"]
        assert "시작: a" in capsys.readouterr().out

    def test_stalled_phase_is_reported_and_frees_its_slot(self, repo, tmp_path, capsys, monkeypatch):
        _git(repo, "add", "-A")
        _commit(repo, "phases")
        monkeypatch.setattr(rp.cfg, "load_config", lambda: {"parallel": {"max_worktrees": 1}})
        monkeypatch.setattr(rp, "launched_phases", lambda root: {"a": tmp_path / "wt-a"})
        monkeypatch.setattr(rp, "is_stalled", lambda worktree, name: True)
        assert rp.main() == 1
        assert [c.args[0]["dir"] for c in self.launch.call_args_list] == ["b"]
        out = capsys.readouterr().out
        assert "멈춤: a" in out and str(tmp_path / "wt-a") in out

    def test_deleted_worktree_folder_is_reported_with_how_to_clean_up(self, repo, tmp_path, capsys, monkeypatch):
        _git(repo, "add", "-A")
        _commit(repo, "phases")
        monkeypatch.setattr(rp, "launched_phases", lambda root: {"a": tmp_path / "gone"})
        assert rp.main() == 1
        assert [c.args[0]["dir"] for c in self.launch.call_args_list] == ["b"]
        out = capsys.readouterr().out
        assert "멈춤: a" in out and "git worktree prune" in out and "run.log" not in out

    def test_live_phase_holds_its_slot(self, repo, tmp_path, capsys, monkeypatch):
        _git(repo, "add", "-A")
        _commit(repo, "phases")
        monkeypatch.setattr(rp.cfg, "load_config", lambda: {"parallel": {"max_worktrees": 1}})
        monkeypatch.setattr(rp, "launched_phases", lambda root: {"a": tmp_path / "wt-a"})
        monkeypatch.setattr(rp, "is_stalled", lambda worktree, name: False)
        assert rp.main() == 0
        self.launch.assert_not_called()
        assert "대기: b: 동시 실행 상한 1개 도달" in capsys.readouterr().out

    def test_one_failed_launch_does_not_stop_the_others(self, repo, capsys):
        _git(repo, "add", "-A")
        _commit(repo, "phases")
        self.launch.side_effect = [RuntimeError("a worktree 생성 실패: already exists"), None]
        assert rp.main() == 1
        assert self.launch.call_count == 2
        assert "already exists" in capsys.readouterr().out

    def test_dry_run_launches_nothing(self, repo, monkeypatch):
        _git(repo, "add", "-A")
        _commit(repo, "phases")
        monkeypatch.setattr(sys, "argv", ["run_phases.py", "--dry-run"])
        assert rp.main() == 0
        self.launch.assert_not_called()


class TestLaunch:
    def test_inside_herdr_runs_in_work_pane(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERDR_PANE_ID", "p1")
        run = MagicMock(return_value=subprocess.CompletedProcess([], 0, "sha1\n", ""))
        with patch.object(rp.subprocess, "run", run), \
             patch.object(rp.herdr_layout, "split_pane", return_value="p9") as split:
            rp.launch(_phase("a"), tmp_path / "repo")
        wt = tmp_path / "wt-a"
        assert run.call_args_list[1].args[0] == ["git", "worktree", "add", str(wt), "-b", "feat-a", "sha1"]
        split.assert_called_once_with(wt, label="phase:a")
        assert run.call_args_list[2].args[0] == ["herdr", "pane", "run", "p9", "python3 scripts/execute.py a"]

    def test_review_base_is_pinned_to_start_commit(self, tmp_path, monkeypatch):
        # 다른 phase가 먼저 main에 merge돼도 이 phase 리뷰는 시작 커밋 기준 diff만 본다.
        monkeypatch.delenv("HERDR_PANE_ID", raising=False)
        index_file = tmp_path / "wt-a" / "phases" / "a" / "index.json"
        index_file.parent.mkdir(parents=True)
        index_file.write_text(json.dumps({"phase": "a", "steps": []}))
        run = MagicMock(return_value=subprocess.CompletedProcess([], 0, "sha1\n", ""))
        with patch.object(rp.subprocess, "run", run), patch.object(rp.subprocess, "Popen"), \
             patch.object(rp.phase_marker, "write"):
            rp.launch(_phase("a"), tmp_path / "repo")
        assert json.loads(index_file.read_text())["base_branch"] == "sha1"

    def test_outside_herdr_runs_in_background_with_log(self, tmp_path, monkeypatch):
        monkeypatch.delenv("HERDR_PANE_ID", raising=False)
        run = MagicMock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        with patch.object(rp.subprocess, "run", run), patch.object(rp.subprocess, "Popen") as popen, \
             patch.object(rp.phase_marker, "write") as mark:
            rp.launch(_phase("a"), tmp_path / "repo")
        wt = tmp_path / "wt-a"
        assert popen.call_args.args[0] == ["python3", "scripts/execute.py", "a"]
        assert popen.call_args.kwargs["cwd"] == wt
        assert Path(popen.call_args.kwargs["stdout"].name) == wt / "phases" / "a" / "run.log"
        assert popen.call_args.kwargs["env"]["PYTHONUNBUFFERED"] == "1"
        # execute.py가 스스로 표시를 남기기 전에 다시 실행해도 이 phase를 실행 중으로 본다.
        mark.assert_called_once_with(wt, "a", popen.return_value.pid)

    def test_worktree_failure_stops_launch(self, tmp_path, monkeypatch):
        monkeypatch.delenv("HERDR_PANE_ID", raising=False)
        results = [subprocess.CompletedProcess([], 0, "sha1\n", ""),
                   subprocess.CompletedProcess([], 128, "", "already exists")]
        with patch.object(rp.subprocess, "run", side_effect=results), \
             patch.object(rp.subprocess, "Popen") as popen:
            with pytest.raises(RuntimeError, match="already exists"):
                rp.launch(_phase("a"), tmp_path / "repo")
        popen.assert_not_called()
