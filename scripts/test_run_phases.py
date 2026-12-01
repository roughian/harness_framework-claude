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

    def test_idle_phase_is_neither_restarted_nor_counted(self):
        # 돌지 않는 채 worktree만 남은 phase(죽었거나, 끝나서 merge·사람의 결정을 기다리는 것)가 자리를 차지하면
        # 다음 phase가 시작되지 않는다. 자리는 실제로 돌고 있는 phase만 쓴다.
        index = _index(_phase("a"), _phase("b"), _phase("c"), _phase("d"))
        ready, waiting = rp.ready_phases(index, running={"a"}, limit=2, idle={"b"})
        assert [p["dir"] for p in ready] == ["c"]
        assert waiting == ["d: 동시 실행 상한 2개 도달"]


class TestPhaseState:
    @staticmethod
    def _worktree(tmp_path, status):
        wt = tmp_path / "wt-a"
        (wt / "phases").mkdir(parents=True)
        (wt / "phases" / "index.json").write_text(json.dumps(_index(_phase("a", status))))
        return wt

    def test_marked_phase_is_running_whatever_its_index_says(self, tmp_path):
        with patch.object(rp.phase_marker, "is_running", return_value=True):
            assert rp.phase_state(self._worktree(tmp_path, "pending"), "a") == "running"

    @pytest.mark.parametrize("status", ["completed", "blocked", "error"])
    def test_settled_phase_reports_how_it_ended(self, tmp_path, status):
        with patch.object(rp.phase_marker, "is_running", return_value=False):
            assert rp.phase_state(self._worktree(tmp_path, status), "a") == status

    def test_dead_phase_that_never_settled_is_stalled(self, tmp_path):
        with patch.object(rp.phase_marker, "is_running", return_value=False):
            assert rp.phase_state(self._worktree(tmp_path, "pending"), "a") == "stalled"


class TestPlanWaves:
    """계획이 얼마나 넓게 도는지 실행 전에 보여 준다. 한 줄로만 이어진 계획은 병렬로 돌 수 없다."""

    def test_independent_phases_form_one_wave(self):
        waves, stuck = rp.plan_waves(_index(_phase("a"), _phase("b"), _phase("c")))
        assert waves == [["a", "b", "c"]] and stuck == []

    def test_dependents_come_one_wave_after_what_they_wait_for(self):
        index = _index(_phase("a"), _phase("b"), _phase("c", depends_on=["a"]),
                       _phase("d", depends_on=["b", "c"]))
        assert rp.plan_waves(index)[0] == [["a", "b"], ["c"], ["d"]]

    def test_finished_dependencies_do_not_delay_a_phase(self):
        index = _index(_phase("a", "completed"), _phase("c", depends_on=["a"]))
        assert rp.plan_waves(index)[0] == [["c"]]

    def test_phase_behind_a_stuck_or_unknown_phase_cannot_start(self):
        index = _index(_phase("a", "blocked"), _phase("b", depends_on=["a"]), _phase("c", depends_on=["nope"]),
                       _phase("d"))
        waves, stuck = rp.plan_waves(index)
        assert waves == [["d"]] and stuck == ["b", "c"]

    def test_phases_that_wait_for_each_other_cannot_start(self):
        index = _index(_phase("a", depends_on=["b"]), _phase("b", depends_on=["a"]), _phase("c"))
        waves, stuck = rp.plan_waves(index)
        assert waves == [["c"]] and stuck == ["a", "b"]

    def test_phase_that_ended_stuck_in_its_worktree_is_not_shown_as_startable(self):
        # 막힌 phase의 상태는 그 worktree에만 있다. 이 폴더의 index만 보면 아직 pending이라 곧 시작할 것처럼 보인다.
        index = _index(_phase("a"), _phase("b", depends_on=["a"]), _phase("c"))
        waves, stuck = rp.plan_waves(index, blocked=frozenset({"a"}))
        assert waves == [["c"]] and stuck == ["a", "b"]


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

    @staticmethod
    def _with_fixed_ac(repo, ac_files=("tests/ac/test_a.py",), settings=None):
        """phase a의 step이 ac_files를 고정 AC로 적었고, 그 파일과 설정까지 모두 커밋했다."""
        (repo / "phases" / "a" / "index.json").write_text(json.dumps(
            {"phase": "a", "steps": [{"step": 0, "name": "s", "ac_files": list(ac_files)}]}))
        for rel in ac_files:
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / rel).write_text("def test_a():\n    assert True\n")
        if settings is not None:
            (repo / "harness.config.json").write_text(json.dumps(settings))
        _git(repo, "add", "-A")
        _commit(repo, "phases")

    @pytest.mark.parametrize("staged", [False, True])
    def test_uncommitted_assertion_in_a_fixed_acceptance_test_is_reported(self, repo, staged):
        # worktree는 커밋된 AC를 받는다. 커밋하지 않은 새 단언은 돌지 않은 채 phase가 통과하고 사람 없이 합쳐진다.
        self._with_fixed_ac(repo)
        (repo / "tests" / "ac" / "test_a.py").write_text("def test_a():\n    assert answer() == 42\n")
        if staged:
            _git(repo, "add", "-A")
        assert rp.uncommitted_phase_files(repo, "a") == ["tests/ac/test_a.py"]
        assert rp.uncommitted_phase_files(repo, "b") == []

    def test_new_file_under_a_fixed_folder_in_the_settings_is_reported(self, repo):
        # AC 커맨드는 ac_files에 적지 않은 파일도 돌린다. 설정의 fixed_ac_paths 아래 새 파일은 모든 phase의 고정 AC다.
        self._with_fixed_ac(repo, settings={"fixed_ac_paths": ["tests/shared/"]})
        (repo / "tests" / "shared").mkdir(parents=True)
        (repo / "tests" / "shared" / "test_new.py").write_text("def test_new():\n    assert False\n")
        for name in ("a", "b"):
            assert rp.uncommitted_phase_files(repo, name) == ["tests/shared/test_new.py"]

    def test_fixed_folder_named_only_in_the_uncommitted_settings_is_also_checked(self, repo):
        # 설정을 고치던 중이어도 사람이 지키려는 폴더다. 커밋된 설정만 보면 그 폴더의 커밋하지 않은 AC를 놓친다.
        self._with_fixed_ac(repo, settings={})
        (repo / "tests" / "shared").mkdir(parents=True)
        (repo / "tests" / "shared" / "test_new.py").write_text("def test_new():\n    assert False\n")
        (repo / "harness.config.json").write_text(json.dumps({"fixed_ac_paths": ["tests/shared/"]}))
        assert "tests/shared/test_new.py" in rp.uncommitted_phase_files(repo, "b")

    def test_fixed_acceptance_test_git_cannot_check_is_not_taken_for_committed(self, repo):
        # 저장소 밖을 가리키는 경로처럼 git이 보지 못하는 값은 "커밋되지 않은 것이 없다"가 아니다.
        self._with_fixed_ac(repo, ac_files=())
        (repo / "phases" / "a" / "index.json").write_text(json.dumps(
            {"phase": "a", "steps": [{"step": 0, "name": "s", "ac_files": ["../outside/test_a.py"]}]}))
        _git(repo, "add", "-A")
        _commit(repo, "outside")
        assert rp.uncommitted_phase_files(repo, "a") is None
        error = rp.start_phase({"dir": "a"}, repo, dry_run=True)
        assert error and "확인하지 못했다" in error

    def test_phase_with_an_uncommitted_fixed_acceptance_test_is_not_started(self, repo, capsys):
        self._with_fixed_ac(repo)
        (repo / "tests" / "ac" / "test_a.py").write_text("def test_a():\n    assert answer() == 42\n")
        error = rp.start_phase({"dir": "a"}, repo, dry_run=True)
        assert error and "커밋되지 않은" in error and "tests/ac/test_a.py" in error
        assert "시작:" not in capsys.readouterr().out
        assert rp.start_phase({"dir": "b"}, repo, dry_run=True) is None


class TestCopyIgnoredIncludes:
    """새 worktree는 커밋된 파일만 갖는다. .worktreeinclude에 적힌, git이 무시하는 로컬 파일(.env 등)을 함께 가져간다."""

    @pytest.fixture
    def root(self, tmp_path):
        root = tmp_path / "local"
        root.mkdir()
        _git(root, "init", "-q")
        (root / ".gitignore").write_text(".env*\n!.env.example\nnode_modules/\n")
        (root / ".env.example").write_text("KEY=\n")
        _git(root, "add", "-A")
        _commit(root, "init")
        (root / ".env.local").write_text("KEY=1\n")
        (root / "apps").mkdir()
        (root / "apps" / ".env").write_text("KEY=2\n")
        (root / "node_modules").mkdir()
        (root / "node_modules" / "x.js").write_text("x\n")
        (root / "notes.txt").write_text("untracked, not ignored\n")
        return root

    @staticmethod
    def _worktree(root, tmp_path):
        wt = tmp_path / "wt-a"
        _git(root, "worktree", "add", "-q", str(wt), "-b", "feat-a")
        return wt

    def test_ignored_files_matching_the_include_file_are_copied(self, root, tmp_path):
        (root / ".worktreeinclude").write_text("# 로컬 환경 파일\n.env*\n")
        wt = self._worktree(root, tmp_path)
        assert sorted(rp.copy_ignored_includes(root, wt)) == [".env.local", "apps/.env"]
        assert (wt / ".env.local").read_text() == "KEY=1\n" and (wt / "apps" / ".env").read_text() == "KEY=2\n"
        assert not (wt / "node_modules").exists()

    def test_files_git_does_not_ignore_are_not_copied(self, root, tmp_path):
        # 무시되지 않는 파일은 커밋으로 넘어가야 한다. 복사하면 커밋 안 한 작업이 worktree에 섞인다.
        (root / ".worktreeinclude").write_text("notes.txt\n.env*\n")
        wt = self._worktree(root, tmp_path)
        assert "notes.txt" not in rp.copy_ignored_includes(root, wt)
        assert not (wt / "notes.txt").exists()

    def test_folder_that_matches_a_pattern_is_not_copied_wholesale(self, root, tmp_path, capsys):
        # `.env*`는 `.env/`(가상환경 폴더) 이름에도 맞는다. 폴더째 복사하면 worktree마다 파일 수천 개를 옮긴다.
        (root / ".env" / "bin").mkdir(parents=True)
        (root / ".env" / "bin" / "python").write_text("x\n")
        (root / ".env" / "pyvenv.cfg").write_text("x\n")
        (root / "proj" / ".env" / "lib").mkdir(parents=True)   # 미추적 폴더 proj/ 안에는 이름이 맞는 폴더뿐이다
        (root / "proj" / ".env" / "lib" / "x").write_text("x\n")
        (root / ".worktreeinclude").write_text(".env*\n")
        wt = self._worktree(root, tmp_path)
        assert sorted(rp.copy_ignored_includes(root, wt)) == [".env.local", "apps/.env"]
        assert not (wt / ".env").exists() and not (wt / "proj").exists()
        # 조용히 빼지 않는다. 필요한 파일이었다면 사람이 파일 패턴으로 고쳐 적을 수 있어야 한다.
        # 이름이 맞는 폴더만 알린다. 그 폴더를 담고 있을 뿐인 상위 폴더(proj/)까지 고치라고 하지 않는다.
        assert "(.env/, proj/.env/)" in capsys.readouterr().out

    def test_file_ignored_only_by_an_uncommitted_rule_is_not_copied(self, root, tmp_path, capsys):
        # worktree에는 커밋된 무시 규칙만 있다. 원본에서만(커밋하지 않은 .gitignore로) 무시되는 파일을 복사하면
        # worktree에서는 그냥 새 파일이라 execute.py의 `git add -A`에 실려 커밋된다(로컬 비밀값이 이력에 들어간다).
        with (root / ".gitignore").open("a") as rules:
            rules.write("machine-settings.local\n")
        (root / "machine-settings.local").write_text("TOKEN=secret\n")
        (root / ".worktreeinclude").write_text(".env*\nmachine-settings.local\n")
        wt = self._worktree(root, tmp_path)
        assert sorted(rp.copy_ignored_includes(root, wt)) == [".env.local", "apps/.env"]
        assert not (wt / "machine-settings.local").exists()
        assert _git(wt, "status", "--porcelain") == ""   # 복사한 것은 모두 worktree에서도 무시된다
        # 조용히 빼지 않는다. 무엇을 뺐고 어떻게 하면 넘어가는지 알린다.
        out = capsys.readouterr().out
        assert "machine-settings.local" in out and "커밋" in out and ".env.local" not in out

    def test_path_the_worktree_tracks_is_not_overwritten(self, root, tmp_path, capsys):
        # 원본에서는 추적을 풀고 무시하게 해 두었지만(아직 커밋하지 않았다) worktree에서는 추적 중인 파일이다.
        # 덮어쓰면 원본의 로컬 값이 그 phase의 변경으로 커밋된다.
        (root / "settings.json").write_text("shared\n")
        _git(root, "add", "settings.json")
        _commit(root, "settings")
        _git(root, "rm", "-q", "--cached", "settings.json")
        with (root / ".gitignore").open("a") as rules:
            rules.write("settings.json\n")
        (root / "settings.json").write_text("local secret\n")
        (root / ".worktreeinclude").write_text("settings.json\n")
        wt = self._worktree(root, tmp_path)
        assert rp.copy_ignored_includes(root, wt) == []
        assert (wt / "settings.json").read_text() == "shared\n"
        assert "settings.json" in capsys.readouterr().out

    def test_file_under_a_folder_ignored_by_a_committed_rule_is_copied(self, root, tmp_path):
        # 폴더 규칙(`local/`)으로 무시되는 폴더는 새 worktree에 아직 없다. 없는 경로도 커밋된 규칙으로 판정해 복사한다.
        with (root / ".gitignore").open("a") as rules:
            rules.write("local/\n")
        _git(root, "add", ".gitignore")
        _commit(root, "ignore local/")
        (root / "local" / "db").mkdir(parents=True)
        (root / "local" / "db" / "settings.json").write_text("{}\n")
        (root / ".worktreeinclude").write_text("local/db/settings.json\n")
        wt = self._worktree(root, tmp_path)
        assert rp.copy_ignored_includes(root, wt) == ["local/db/settings.json"]
        assert (wt / "local" / "db" / "settings.json").read_text() == "{}\n"
        assert _git(wt, "status", "--porcelain") == ""

    def test_nothing_is_copied_when_git_cannot_tell_what_the_target_ignores(self, root, tmp_path):
        # 판정하지 못한 것을 '무시된다'로도 '무시되지 않는다'로도 읽지 않는다. 복사하지 않고, 그 phase를 띄우지 못한 이유로 올린다.
        (root / ".worktreeinclude").write_text(".env*\n")
        plain = tmp_path / "not-a-worktree"
        plain.mkdir()
        with pytest.raises(RuntimeError, match="확인하지 못했다"):
            rp.copy_ignored_includes(root, plain)
        assert list(plain.iterdir()) == []

    def test_no_include_file_copies_nothing(self, root, tmp_path):
        wt = self._worktree(root, tmp_path)
        assert rp.copy_ignored_includes(root, wt) == []
        assert not (wt / ".env.local").exists()

    def test_launch_copies_before_the_phase_starts(self, tmp_path, monkeypatch):
        monkeypatch.delenv("HERDR_PANE_ID", raising=False)
        order = []
        run = MagicMock(return_value=subprocess.CompletedProcess([], 0, "sha1\n", ""))
        with patch.object(rp.subprocess, "run", run), \
             patch.object(rp, "copy_ignored_includes", side_effect=lambda root, wt: order.append("copy") or []), \
             patch.object(rp.subprocess, "Popen", side_effect=lambda *a, **k: order.append("start") or MagicMock()), \
             patch.object(rp.phase_marker, "write"):
            rp.launch(_phase("a"), tmp_path / "repo")
        assert order == ["copy", "start"]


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

    def test_progress_lines_reach_a_file_as_they_happen(self, repo, tmp_path, monkeypatch):
        # 백그라운드로 돌리면 출력이 파일로 간다. 파이썬 기본값은 블록 단위로 모아 쓰는 것이라,
        # 실제로 돌려 보니 --watch가 끝날 때까지 "시작:" 줄조차 파일에 나오지 않았다.
        _git(repo, "add", "-A")
        _commit(repo, "phases")
        log = tmp_path / "progress.log"
        seen_at_launch = []
        self.launch.side_effect = lambda phase, root: seen_at_launch.append(log.read_text())
        with log.open("w") as stream:
            monkeypatch.setattr(sys, "stdout", stream)
            assert rp.main() == 0
        # "시작: a"는 a를 띄우기 직전에 찍는다. 그러니 a를 띄우는 시점에 이미 파일에 있어야 한다.
        assert "시작: a" in seen_at_launch[0]

    def test_stalled_phase_is_reported_and_frees_its_slot(self, repo, tmp_path, capsys, monkeypatch):
        _git(repo, "add", "-A")
        _commit(repo, "phases")
        monkeypatch.setattr(rp.cfg, "load_config", lambda: {"parallel": {"max_worktrees": 1}})
        (tmp_path / "wt-a").mkdir()
        monkeypatch.setattr(rp, "launched_phases", lambda root: {"a": tmp_path / "wt-a"})
        monkeypatch.setattr(rp, "phase_state", lambda worktree, name: "stalled")
        assert rp.main() == 1
        assert [c.args[0]["dir"] for c in self.launch.call_args_list] == ["b"]
        out = capsys.readouterr().out
        assert "멈춤: a" in out and str(tmp_path / "wt-a") in out and "run.log" in out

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
        monkeypatch.setattr(rp, "phase_state", lambda worktree, name: "running")
        assert rp.main() == 0
        self.launch.assert_not_called()
        assert "대기: b: 동시 실행 상한 1개 도달" in capsys.readouterr().out

    @pytest.mark.parametrize("state, label", [("blocked", "확인 필요: a"), ("error", "확인 필요: a"),
                                              ("completed", "merge 대기: a")])
    def test_settled_phase_frees_its_slot_and_is_pointed_out(self, repo, tmp_path, capsys, monkeypatch, state, label):
        # 끝나서 merge나 사람의 결정을 기다리는 phase는 돌고 있지 않다. 자리를 쥐고 있으면 다음 phase가 이유 없이 기다린다.
        _git(repo, "add", "-A")
        _commit(repo, "phases")
        monkeypatch.setattr(rp.cfg, "load_config", lambda: {"parallel": {"max_worktrees": 1}})
        monkeypatch.setattr(rp, "launched_phases", lambda root: {"a": tmp_path / "wt-a"})
        monkeypatch.setattr(rp, "phase_state", lambda worktree, name: state)
        assert rp.main() == 0
        assert [c.args[0]["dir"] for c in self.launch.call_args_list] == ["b"]
        assert label in capsys.readouterr().out

    @pytest.mark.parametrize("failure, shown", [
        (RuntimeError("a worktree 생성 실패: already exists"), "already exists"),
        # herdr pane에 명령을 넣지 못했다(launch는 `herdr pane run`을 check=True로 돌린다)
        (subprocess.CalledProcessError(1, ["herdr", "pane", "run", "p9", "python3 scripts/execute.py a"]),
         "CalledProcessError"),
        # 로컬 파일을 복사하지 못했거나 execute.py를 띄우지 못했다
        (PermissionError(13, "Permission denied", "/wt-a/.env.local"), "Permission denied"),
        # phase의 index.json을 읽을 수 없어 리뷰 기준을 적어 넣지 못했다
        (json.JSONDecodeError("Expecting value", "{", 1), "JSONDecodeError"),
    ])
    def test_one_failed_launch_does_not_stop_the_others(self, repo, capsys, failure, shown):
        # phase 하나를 띄우다 실패한 것은 그 phase의 일이다. 예외로 올라가면 서로 독립인 다른 phase까지 뜨지 못한다.
        _git(repo, "add", "-A")
        _commit(repo, "phases")
        self.launch.side_effect = [failure, None]
        assert rp.main() == 1
        assert self.launch.call_count == 2
        out = capsys.readouterr().out
        assert "오류: a" in out and shown in out

    def test_bug_in_the_launcher_is_not_passed_off_as_a_failed_phase(self, repo):
        # 그 phase의 실패로 바꾸는 것은 바깥 것(git, herdr, 파일, 프로세스)이 실패한 경우뿐이다.
        # 프로그램 오류까지 "띄우지 못함" 한 줄로 삼키면 고칠 기회가 없다.
        _git(repo, "add", "-A")
        _commit(repo, "phases")
        self.launch.side_effect = AttributeError("'NoneType' object has no attribute 'pid'")
        with pytest.raises(AttributeError):
            rp.main()

    def test_dry_run_launches_nothing(self, repo, monkeypatch):
        _git(repo, "add", "-A")
        _commit(repo, "phases")
        monkeypatch.setattr(sys, "argv", ["run_phases.py", "--dry-run"])
        assert rp.main() == 0
        self.launch.assert_not_called()

    def test_dry_run_shows_how_wide_the_plan_runs(self, repo, capsys, monkeypatch):
        (repo / "phases" / "index.json").write_text(json.dumps(
            _index(_phase("a"), _phase("b"), _phase("c", depends_on=["a"]))))
        _git(repo, "add", "-A")
        _commit(repo, "phases")
        monkeypatch.setattr(sys, "argv", ["run_phases.py", "--dry-run"])
        assert rp.main() == 0
        out = capsys.readouterr().out
        assert "1묶음: a, b" in out and "2묶음: c" in out

    def test_plan_that_runs_in_a_single_line_is_pointed_out(self, repo, capsys, monkeypatch):
        (repo / "phases" / "index.json").write_text(json.dumps(
            _index(_phase("a"), _phase("b", depends_on=["a"]), _phase("c", depends_on=["b"]))))
        _git(repo, "add", "-A")
        _commit(repo, "phases")
        monkeypatch.setattr(sys, "argv", ["run_phases.py", "--dry-run"])
        rp.main()
        assert "한 줄로 이어져" in capsys.readouterr().out

    def test_watch_flag_keeps_going_until_the_plan_is_done(self, repo, monkeypatch):
        _git(repo, "add", "-A")
        _commit(repo, "phases")
        watch = MagicMock(return_value=0)
        monkeypatch.setattr(rp, "watch", watch)
        monkeypatch.setattr(sys, "argv", ["run_phases.py", "--watch", "--poll-sec", "5"])
        assert rp.main() == 0
        watch.assert_called_once_with(repo, 3, 5.0, "high", fixed_paths=[])
        self.launch.assert_not_called()

    def test_watch_is_told_which_paths_hold_fixed_acceptance_tests(self, repo, monkeypatch):
        # 목록(ac_files)에 없는 인수 테스트 폴더는 설정에서 온다. 넘기지 않으면 그 폴더를 바꾼 phase가 사람 없이 합쳐진다.
        _git(repo, "add", "-A")
        _commit(repo, "phases")
        watch = MagicMock(return_value=0)
        monkeypatch.setattr(rp, "watch", watch)
        monkeypatch.setattr(rp.cfg, "load_config",
                            lambda: {"parallel": {"max_worktrees": 3}, "fixed_ac_paths": ["tests/ac/"]})
        monkeypatch.setattr(sys, "argv", ["run_phases.py", "--watch"])
        assert rp.main() == 0
        watch.assert_called_once_with(repo, 3, rp.WATCH_POLL_SEC, "high", fixed_paths=["tests/ac/"])

    def test_one_shot_run_points_out_phases_stuck_in_this_folder(self, repo, capsys):
        (repo / "phases" / "index.json").write_text(json.dumps(_index(_phase("a", "blocked"), _phase("b", "completed"))))
        _git(repo, "add", "-A")
        _commit(repo, "phases")
        rp.main()
        out = capsys.readouterr().out
        assert "확인 필요: a" in out and "시작할 phase 없음" not in out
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
        # 지켜보는 쪽(--watch)을 Ctrl+C로 끊거나 세션이 끝나도 phase는 계속 돈다. 같은 프로세스 그룹이면 함께 죽는다.
        assert popen.call_args.kwargs["start_new_session"] is True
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


PASSED = {"risk_score": 10, "risk_level": "low", "blocking": 0, "rounds": 0}


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    """phase a·b는 독립이고 c는 a를 기다린다. phases/가 커밋된 저장소. 리뷰 통과 기록도 이 저장소의 것을 쓴다."""
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setattr(rp.review, "ROOT", root)
    monkeypatch.setattr(rp.review, "PASSED_FILE", root / ".git" / "harness-review" / "passed")
    monkeypatch.setattr(rp.review, "RESULTS_DIR", root / ".git" / "harness-review" / "results")
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "user.email", "t@t")
    for name in ("a", "b", "c"):
        (root / "phases" / name).mkdir(parents=True)
        (root / "phases" / name / "index.json").write_text(json.dumps({"phase": name, "steps": []}, indent=2))
    # execute.py처럼 줄을 나눠 쓴다. 한 줄짜리 index는 phase마다 같은 줄을 고쳐 merge가 충돌한다.
    (root / "phases" / "index.json").write_text(
        json.dumps(_index(_phase("a"), _phase("b"), _phase("c", depends_on=["a"])), indent=2))
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "phases")
    return root


def _start_work(root, name, files=None):
    """execute.py가 worktree에서 일하는 것처럼 브랜치와 작업 파일을 만든다(아직 끝내지 않았다)."""
    wt = root.parent / f"wt-{name}"
    _git(root, "worktree", "add", "-q", str(wt), "-b", f"feat-{name}")
    for rel, text in (files or {f"src/{name}.txt": f"{name}\n"}).items():
        (wt / rel).parent.mkdir(parents=True, exist_ok=True)
        (wt / rel).write_text(text)
    return wt


def _settle(root, name, status="completed", review=PASSED, recorded=None, archived=True):
    """execute.py가 phase를 마무리한 것처럼 상태를 적고 커밋한다. 리뷰 게이트를 통과했으면 그 끝 커밋을 통과 기록에 남기고
    리뷰 결과를 보관한다(recorded·archived로 따로 정할 수 있다)."""
    wt = root.parent / f"wt-{name}"
    top = json.loads((wt / "phases" / "index.json").read_text())
    for entry in top["phases"]:
        if entry["dir"] == name:
            entry["status"] = status
    (wt / "phases" / "index.json").write_text(json.dumps(top, indent=2))
    detail = {"phase": name, "steps": [], **({"review": review} if review else {})}
    (wt / "phases" / name / "index.json").write_text(json.dumps(detail, indent=2))
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", f"feat({name}): work")
    is_passed = status == "completed" and bool(review) and review["blocking"] == 0
    if is_passed if recorded is None else recorded:
        head = _git(wt, "rev-parse", "HEAD").strip()
        start = _git(root, "merge-base", "HEAD", head).strip()
        rp.review.record_passed(start, head)
        if archived:
            rp.review.archive_result(_kept_review(start, head, review["risk_level"], review["risk_score"]), head)
    return wt


def _kept_review(base, head, level="low", score=10, blocking=0):
    """리뷰가 커밋의 결과로 보관하는 것(review.run_review). 어느 커밋을 기준으로 본 결과인지가 함께 남는다."""
    return {"base": base, "base_commit": base, "head": head, "blocking": blocking, "committed_only": True,
            "risk": {"level": level, "score": score}}


def _statuses(root):
    return {p["dir"]: p["status"] for p in json.loads((root / "phases" / "index.json").read_text())["phases"]}


AC_FILE = "tests/ac/test_a.py"
AC_TEXT = "def test_a():\n    assert answer() == 42\n"
WEAKENED = "import pytest\npytestmark = pytest.mark.skip\n"


def _plan_fixed_ac(root, ac_files=(AC_FILE,), others=()):
    """오케스트레이터가 phase a의 고정 AC를 정해 커밋한다: 정의의 ac_files, 그 파일들, 목록에 적지 않은 인수 테스트(others)."""
    for rel in (*ac_files, *others):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(AC_TEXT)
    (root / "phases" / "a" / "index.json").write_text(json.dumps(
        {"phase": "a", "steps": [{"step": 0, "name": "s", "status": "pending", "ac": "pytest tests/ac",
                                  "ac_files": list(ac_files)}]}, indent=2))
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "plan: fixed acceptance tests for a")


def _finish_with_a_fix_commit(root, edited=(), added=(), deleted=()):
    """phase a가 리뷰를 통과해 끝났다. 그 사이에 리뷰 수정 커밋이 준 파일을 고치고, 만들고, 지웠다.
    마무리 커밋의 phases/a/index.json에는 ac_files가 남아 있지 않다(_settle이 정의를 새로 쓴다. worker도 그럴 수 있다)."""
    wt = _start_work(root, "a")
    for rel in (*edited, *added):
        (wt / rel).parent.mkdir(parents=True, exist_ok=True)
        (wt / rel).write_text(WEAKENED)
    for rel in deleted:
        (wt / rel).unlink()
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "fix(a): address review findings")
    _settle(root, "a")
    return wt


class TestMergePhase:
    """리뷰를 통과한 phase를 사람 대신 merge한다. 못 하면 이유를 돌려주고 이 폴더는 그대로 둔다."""

    @pytest.fixture(autouse=True)
    def _not_running(self, monkeypatch):
        monkeypatch.setattr(rp.phase_marker, "is_running", lambda worktree, name: False)

    def test_passed_phase_is_merged_with_a_merge_commit(self, pipeline):
        _start_work(pipeline, "a")
        wt = _settle(pipeline, "a")
        target = rp.current_branch(pipeline)
        assert rp.merge_phase(pipeline, "a", wt, target) is None
        assert (pipeline / "src" / "a.txt").exists() and _statuses(pipeline)["a"] == "completed"
        assert len(_git(pipeline, "rev-list", "--parents", "-n", "1", "HEAD").split()) == 3
        assert _git(pipeline, "log", "-1", "--format=%s").startswith("chore(a): merge")

    @pytest.mark.parametrize("review", [None, {**PASSED, "blocking": 1}])
    def test_phase_without_a_clean_review_is_not_merged(self, pipeline, review):
        # 리뷰 없이 끝난 phase(--no-review)나 차단 지적이 남은 phase를 조용히 합치면 리뷰 게이트가 없는 것과 같다.
        _start_work(pipeline, "a")
        wt = _settle(pipeline, "a", review=review)
        assert "리뷰" in rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline))
        assert not (pipeline / "src" / "a.txt").exists()

    def test_index_that_only_says_it_passed_is_not_enough(self, pipeline):
        # worktree 안의 index.json은 그 phase의 worker가 고칠 수 있는 파일이다. 합치는 근거는 리뷰 게이트가
        # 작업 폴더 밖(.git)에 남긴 통과 기록이다.
        _start_work(pipeline, "a")
        wt = _settle(pipeline, "a", review=PASSED, recorded=False)
        assert "리뷰" in rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline))
        assert not (pipeline / "src" / "a.txt").exists()

    def test_commit_added_after_the_review_is_not_merged(self, pipeline):
        # 통과한 것은 리뷰어가 본 그 커밋이다. 그 뒤에 붙은 커밋까지 함께 합치면 아무도 보지 않은 변경이 들어간다.
        _start_work(pipeline, "a")
        wt = _settle(pipeline, "a")
        (wt / "src" / "late.txt").write_text("unreviewed\n")
        _git(wt, "add", "-A")
        _git(wt, "commit", "-q", "-m", "feat(a): after review")
        assert "리뷰" in rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline))
        assert not (pipeline / "src" / "late.txt").exists()

    def test_conflict_is_reported_and_the_folder_is_left_as_it_was(self, pipeline):
        (pipeline / "shared.txt").write_text("main\n")
        _git(pipeline, "add", "-A")
        _git(pipeline, "commit", "-q", "-m", "base")
        _start_work(pipeline, "a", {"shared.txt": "from a\n"})
        wt = _settle(pipeline, "a")
        (pipeline / "shared.txt").write_text("moved on\n")
        _git(pipeline, "commit", "-q", "-am", "main moves")
        error = rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline))
        assert "충돌" in error and "shared.txt" in error
        assert _git(pipeline, "status", "--porcelain") == ""
        assert (pipeline / "shared.txt").read_text() == "moved on\n"

    def test_uncommitted_edit_in_the_way_is_reported_and_kept(self, pipeline):
        _start_work(pipeline, "a")
        wt = _settle(pipeline, "a")
        (pipeline / "phases" / "index.json").write_text("{}")   # 오케스트레이터가 고치던 중인 파일
        error = rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline))
        assert "merge" in error and "충돌" not in error
        assert (pipeline / "phases" / "index.json").read_text() == "{}"

    @staticmethod
    def _phase_that_brings(root, files):
        """phase a가 files를 커밋하고 리뷰를 통과해 끝났다. 이 폴더에서 무시되는 경로도 커밋한다(git add -f)."""
        (root / ".gitignore").write_text("build/\nlogs\ncache/\n")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", "ignore rules")
        wt = _start_work(root, "a", files)
        _git(wt, "add", "-f", *files)
        return _settle(root, "a")

    @pytest.mark.parametrize("brought, local", [
        ("build/out.txt", "build/out.txt"),   # 같은 경로의 무시되는 파일
        ("logs/today.txt", "logs"),            # 폴더가 들어올 자리에 무시되는 파일
        ("cache", "cache/blob.bin"),           # 파일이 들어올 자리에 무시되는 폴더
    ])
    def test_ignored_local_file_in_the_way_is_not_overwritten(self, pipeline, brought, local):
        # git merge는 기본으로 들어오는 경로와 겹치는 무시되는 파일을 덮어쓰고 성공한다. 그 파일은 git에 사본이 없어 되살릴 수 없다.
        wt = self._phase_that_brings(pipeline, {brought: "from a\n"})
        (pipeline / local).parent.mkdir(parents=True, exist_ok=True)
        (pipeline / local).write_text("precious, never committed\n")
        before = _git(pipeline, "rev-parse", "HEAD")
        error = rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline))
        assert error and local in error and "되살릴 수 없다" in error
        assert (pipeline / local).read_text() == "precious, never committed\n"
        assert _git(pipeline, "rev-parse", "HEAD") == before and not rp.is_merging(pipeline)

    def test_untracked_local_file_in_the_way_is_named_and_kept(self, pipeline):
        wt = self._phase_that_brings(pipeline, {"src/a.txt": "from a\n"})
        (pipeline / "src").mkdir()
        (pipeline / "src" / "a.txt").write_text("mine\n")
        error = rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline))
        assert error and "src/a.txt" in error
        assert (pipeline / "src" / "a.txt").read_text() == "mine\n"

    def test_ignored_local_file_beside_what_the_merge_brings_is_kept_and_merged(self, pipeline):
        # 같은 폴더에 있어도 들어오는 경로와 겹치지 않는 무시되는 파일은 걸리지 않는다(빌드 산출물마다 사람을 부르면 합치지 못한다).
        wt = self._phase_that_brings(pipeline, {"build/out.txt": "from a\n"})
        (pipeline / "build").mkdir()
        (pipeline / "build" / "other.txt").write_text("local\n")
        assert rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline)) is None
        assert (pipeline / "build" / "out.txt").read_text() == "from a\n"
        assert (pipeline / "build" / "other.txt").read_text() == "local\n"

    def test_merge_itself_is_told_not_to_overwrite_ignored_files(self, pipeline, monkeypatch):
        # 미리 확인한 뒤 merge하기 전에 무시되는 파일이 생길 수 있다. git merge도 덮어쓰지 않게 한다.
        _start_work(pipeline, "a")
        wt = _settle(pipeline, "a")
        calls = []
        real_run = subprocess.run
        monkeypatch.setattr(rp.subprocess, "run", lambda args, **kw: calls.append(args) or real_run(args, **kw))
        assert rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline)) is None
        merges = [args for args in calls if args[:2] == ["git", "merge"]]
        assert merges and all("--no-overwrite-ignore" in args for args in merges)

    @staticmethod
    def _manual_merge_in_progress(root):
        """사람이 다른 브랜치를 손으로 합치다 충돌을 풀어 둔(아직 커밋하지 않은) 상태."""
        (root / "notes.txt").write_text("base\n")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", "notes")
        main = rp.current_branch(root)
        _git(root, "checkout", "-q", "-b", "manual")
        (root / "notes.txt").write_text("theirs\n")
        _git(root, "commit", "-q", "-am", "theirs")
        _git(root, "checkout", "-q", main)
        (root / "notes.txt").write_text("ours\n")
        _git(root, "commit", "-q", "-am", "ours")
        subprocess.run(["git", "merge", "manual"], cwd=root, capture_output=True)
        (root / "notes.txt").write_text("resolved by hand\n")
        _git(root, "add", "notes.txt")

    def test_merge_someone_else_started_is_left_untouched(self, pipeline):
        # 진행 중인 merge가 있으면 새 merge는 실패한다. 그 뒤처리로 merge를 취소하면 사람이 풀어 둔 충돌 해결이 사라진다.
        _start_work(pipeline, "a")
        wt = _settle(pipeline, "a")
        self._manual_merge_in_progress(pipeline)
        error = rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline))
        assert "진행 중" in error
        assert _git(pipeline, "rev-parse", "-q", "--verify", "MERGE_HEAD").strip()
        assert (pipeline / "notes.txt").read_text() == "resolved by hand\n"
        assert "notes.txt" in _git(pipeline, "diff", "--cached", "--name-only")

    def test_conflict_does_not_disturb_uncommitted_work(self, pipeline):
        # 충돌은 이 폴더를 건드리기 전에 알아낸다. 합치다 말고 되돌리면 커밋하지 않은 변경을 복구하지 못할 수 있다.
        (pipeline / "shared.txt").write_text("main\n")
        (pipeline / "draft.md").write_text("v1\n")
        _git(pipeline, "add", "-A")
        _git(pipeline, "commit", "-q", "-m", "base")
        _start_work(pipeline, "a", {"shared.txt": "from a\n"})
        wt = _settle(pipeline, "a")
        (pipeline / "shared.txt").write_text("moved on\n")
        _git(pipeline, "commit", "-q", "-am", "main moves")
        (pipeline / "draft.md").write_text("v2 — 아직 커밋하지 않았다\n")
        error = rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline))
        assert "충돌" in error and "shared.txt" in error
        assert (pipeline / "draft.md").read_text() == "v2 — 아직 커밋하지 않았다\n"
        assert _git(pipeline, "status", "--porcelain").split() == ["M", "draft.md"]

    @staticmethod
    def _refuse_merge_commits(root):
        hook = root / ".git" / "hooks" / "pre-merge-commit"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)

    def test_merge_that_stops_halfway_is_undone_when_the_folder_was_clean(self, pipeline):
        self._refuse_merge_commits(pipeline)
        _start_work(pipeline, "a")
        wt = _settle(pipeline, "a")
        assert "merge" in rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline))
        assert _git(pipeline, "status", "--porcelain") == "" and not (pipeline / "src" / "a.txt").exists()

    def test_merge_that_stops_halfway_is_not_undone_over_uncommitted_work(self, pipeline):
        # 커밋하지 않은 변경이 있던 폴더에서 merge를 취소하면 그 변경을 되살리지 못할 수 있다. 그대로 두고 사람에게 알린다.
        (pipeline / "draft.md").write_text("v1\n")
        _git(pipeline, "add", "-A")
        _git(pipeline, "commit", "-q", "-m", "draft")
        self._refuse_merge_commits(pipeline)
        _start_work(pipeline, "a")
        wt = _settle(pipeline, "a")
        (pipeline / "draft.md").write_text("v2 — 아직 커밋하지 않았다\n")
        error = rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline))
        assert "git merge --abort" in error
        assert (pipeline / "draft.md").read_text() == "v2 — 아직 커밋하지 않았다\n"

    @pytest.mark.parametrize("level, limit, merged", [
        ("medium", "high", True), ("high", "high", True), ("critical", "high", False),
        ("high", "medium", False), ("medium", "low", False), ("low", "low", True)])
    def test_only_risk_up_to_the_limit_is_merged_without_a_person(self, pipeline, level, limit, merged):
        # critical은 상한을 어떻게 두어도 사람이 본다(REVIEW.md: RFC·ADR 링크 없으면 머지 차단).
        _start_work(pipeline, "a")
        wt = _settle(pipeline, "a", review={**PASSED, "risk_level": level, "risk_score": 50})
        error = rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline), limit)
        assert (error is None) is merged
        assert merged or ("위험도" in error and level in error)

    def test_passed_phase_without_a_kept_review_result_is_left_for_a_person(self, pipeline):
        # 위험도를 알 수 없으면 합치지 않는다. worktree의 index.json에 적힌 값은 그 phase의 worker가 고칠 수 있다.
        _start_work(pipeline, "a")
        wt = _settle(pipeline, "a", archived=False)
        assert "위험도" in rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline))

    @pytest.mark.parametrize("latest", [
        {"blocking": 1, "risk": {"level": "medium", "score": 20}},
        {"risk": {"level": "medium", "score": 20}},   # 차단 건수가 없는 결과로는 통과인지 알 수 없다
    ])
    def test_commit_whose_latest_review_did_not_pass_is_not_merged_on_an_older_pass(self, pipeline, latest):
        # 같은 커밋을 다시 리뷰해 차단으로 끝나도 예전 통과 기록은 남는다. 통과 여부는 기록에서, 위험도는 최신 결과에서
        # 따로 읽으면 차단 지적이 남은 커밋이 "통과했고 위험도 medium"으로 보여 사람 없이 합쳐진다.
        _start_work(pipeline, "a")
        wt = _settle(pipeline, "a")
        rp.review.archive_result(latest, _git(wt, "rev-parse", "HEAD").strip())
        error = rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline))
        assert error and "차단" in error
        assert not (pipeline / "src" / "a.txt").exists()

    @staticmethod
    def _two_commit_phase(root, review=PASSED):
        """phase a가 커밋 둘로 끝났다: 작업 커밋(반환값의 둘째)과 마무리 커밋(셋째). 첫째는 worktree."""
        wt = _start_work(root, "a")
        _git(wt, "add", "-A")
        _git(wt, "commit", "-q", "-m", "feat(a): step 0")
        middle = _git(wt, "rev-parse", "HEAD").strip()
        _settle(root, "a", review=review)
        return wt, middle, _git(wt, "rev-parse", "HEAD").strip()

    def test_review_of_a_narrower_range_does_not_stand_in_for_the_review_of_the_phase(self, pipeline):
        # 같은 커밋을 더 좁은 범위로 다시 리뷰하면 그 결과가 보관본을 덮는다. 통과 기록은 phase 전체의 것이 남아 있으므로,
        # 범위를 보지 않고 위험도를 읽으면 전체 리뷰가 critical이던 phase가 뒤쪽 커밋만 본 low 결과로 사람 없이 합쳐진다.
        wt, middle, head = self._two_commit_phase(pipeline, {**PASSED, "risk_level": "critical", "risk_score": 80})
        target = rp.current_branch(pipeline)
        assert "위험도 critical" in rp.merge_phase(pipeline, "a", wt, target)
        rp.review.record_passed(middle, head)
        rp.review.archive_result(_kept_review(middle, head, "low", 5), head)
        error = rp.merge_phase(pipeline, "a", wt, target)
        assert error and "범위" in error and f"{head}.json" in error
        assert not (pipeline / "src" / "a.txt").exists()

    def test_review_against_a_base_that_split_off_does_not_vouch_for_the_phase(self, pipeline):
        # 기준이 이 phase의 조상이 아닌 리뷰(작업 트리를 다른 가지의 커밋과 견줬다)는 그 기준의 '내용'과의 차이만 봤다.
        # 같은 변경이 양쪽에 있으면 빈 diff로 low가 나온다. 둘이 갈라진 곳부터 봤다고 치면 그 low가 phase 전체의 것이 된다.
        wt, _, head = self._two_commit_phase(pipeline, {**PASSED, "risk_level": "critical", "risk_score": 80})
        target = rp.current_branch(pipeline)
        _git(pipeline, "branch", "sibling", target)
        other = pipeline.parent / "wt-sibling"
        _git(pipeline, "worktree", "add", "-q", str(other), "sibling")
        (other / "src").mkdir(exist_ok=True)
        (other / "src" / "a.txt").write_text((wt / "src" / "a.txt").read_text())   # 같은 변경을 담은 다른 가지
        _git(other, "add", "-A")
        _git(other, "commit", "-q", "-m", "the same change on another branch")
        sibling = _git(other, "rev-parse", "HEAD").strip()
        rp.review.archive_result({"base": sibling, "base_commit": sibling, "head": head, "blocking": 0, "committed_only": True,
                                  "risk": {"level": "low", "score": 2}}, head)
        error = rp.merge_phase(pipeline, "a", wt, target)
        assert error and "범위" in error
        assert not (pipeline / "src" / "a.txt").exists()

    def test_result_is_read_by_the_start_it_recorded(self, pipeline):
        # 리뷰가 어디서부터 봤는지를 결과에 남긴다(range_start). 그 값이 합치려는 범위를 덮을 때만 그 결과를 쓴다.
        wt, middle, head = self._two_commit_phase(pipeline)
        target = rp.current_branch(pipeline)
        start = _git(pipeline, "merge-base", target, head).strip()
        rp.review.archive_result({"base": "main", "head": head, "blocking": 0, "committed_only": True, "range_start": middle,
                                  "risk": {"level": "low", "score": 2}}, head)
        assert "범위" in rp.merge_phase(pipeline, "a", wt, target)
        rp.review.archive_result({"base": "main", "head": head, "blocking": 0, "committed_only": True, "range_start": start,
                                  "risk": {"level": "low", "score": 2}}, head)
        assert rp.merge_phase(pipeline, "a", wt, target) is None

    def test_review_that_does_not_say_which_commit_it_started_from_is_left_for_a_person(self, pipeline):
        # 브랜치 이름만 남은 결과는 그때 어디서부터 봤는지 말해 주지 못한다(브랜치는 그 뒤에 움직인다).
        wt, _, head = self._two_commit_phase(pipeline)
        rp.review.archive_result({"base": rp.current_branch(pipeline), "head": head, "blocking": 0, "committed_only": True,
                                  "risk": {"level": "low", "score": 5}}, head)
        error = rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline))
        assert error and "범위" in error and f"{head}.json" in error
        assert not (pipeline / "src" / "a.txt").exists()

    def test_review_based_on_a_commit_this_repository_does_not_have_is_left_for_a_person(self, pipeline):
        wt, _, head = self._two_commit_phase(pipeline)
        rp.review.archive_result(_kept_review("0" * 40, head), head)
        error = rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline))
        assert error and "범위" in error and f"{head}.json" in error
        assert not (pipeline / "src" / "a.txt").exists()

    def test_commit_with_no_history_in_common_with_the_target_is_not_merged(self, pipeline, monkeypatch):
        # 통과 기록을 확인한 뒤에 합치려는 범위의 시작을 다시 구한다. 그것을 구하지 못하면 무엇을 합치는지 모르는 것이다.
        _start_work(pipeline, "a")
        wt = _settle(pipeline, "a")
        empty_tree = _git(pipeline, "hash-object", "-t", "tree", "-w", "/dev/null").strip()
        stray = _git(pipeline, "commit-tree", empty_tree, "-m", "unrelated").strip()
        monkeypatch.setattr(rp, "reviewed_tip", lambda root, name, target: stray)
        error = rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline))
        assert error and "갈라진 커밋" in error
        assert not (pipeline / "src" / "a.txt").exists()

    def test_older_result_whose_base_is_a_commit_is_still_read(self, pipeline):
        # 기준 커밋을 따로 남기기 전의 결과다. worktree로 띄운 phase는 base가 시작 커밋의 해시라 범위를 알 수 있다.
        wt, _, head = self._two_commit_phase(pipeline)
        start = _git(pipeline, "rev-parse", "HEAD").strip()
        rp.review.archive_result({"base": start, "head": head, "blocking": 0, "committed_only": True, "risk": {"level": "low", "score": 5}}, head)
        assert rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline)) is None

    def test_review_of_a_wider_range_covers_the_phase(self, pipeline):
        # 합치려는 범위보다 앞에서부터 본 리뷰는 그 범위를 모두 봤다.
        earlier = _git(pipeline, "rev-parse", "HEAD").strip()
        (pipeline / "notes.txt").write_text("x\n")
        _git(pipeline, "add", "-A")
        _git(pipeline, "commit", "-q", "-m", "notes")
        wt, _, head = self._two_commit_phase(pipeline, {**PASSED, "risk_level": "critical", "risk_score": 80})
        rp.review.archive_result(_kept_review(earlier, head, "medium", 20), head)
        assert rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline)) is None

    def test_wider_review_does_not_cover_a_phase_that_undoes_what_came_before_it(self, pipeline):
        # 리뷰어는 두 끝을 견준 diff(앞선 시작..head)를 본다. phase가 그 사이(앞선 시작..phase 시작)의 변경을 되돌리면
        # 넓은 diff에서는 서로 지워져 보이지 않는다. 그 되돌림은 아무도 보지 않았고 위험도에도 들어가지 않았다.
        (pipeline / "limits.txt").write_text("max = 10\n")
        _git(pipeline, "add", "-A")
        _git(pipeline, "commit", "-q", "-m", "limits")
        earlier = _git(pipeline, "rev-parse", "HEAD").strip()
        (pipeline / "limits.txt").write_text("max = 3\n")
        _git(pipeline, "commit", "-q", "-am", "tighten the limit")
        _start_work(pipeline, "a", {"limits.txt": "max = 10\n", "src/a.txt": "a\n"})
        wt = _settle(pipeline, "a", review={**PASSED, "risk_level": "critical", "risk_score": 80})
        head = _git(wt, "rev-parse", "HEAD").strip()
        rp.review.archive_result(_kept_review(earlier, head, "low", 2), head)
        error = rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline))
        assert error and "범위" in error and "limits.txt" in error and f"{head}.json" in error
        assert (pipeline / "limits.txt").read_text() == "max = 3\n" and not (pipeline / "src" / "a.txt").exists()

    def test_blocked_result_refuses_whatever_range_it_looked_at(self, pipeline):
        # 좁은 범위의 리뷰라도 차단으로 끝났으면 그 커밋에는 고칠 것이 남아 있다. 범위가 다르다는 이유보다 이것이 먼저다.
        wt, middle, head = self._two_commit_phase(pipeline)
        rp.review.archive_result(_kept_review(middle, head, "low", 5, blocking=2), head)
        error = rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline))
        assert error and "차단 지적 2건" in error

    @staticmethod
    def _is_untouched(root, *paths):
        return (not (root / "src" / "a.txt").exists()
                and all(not (root / rel).exists() or (root / rel).read_text() == AC_TEXT for rel in paths))

    @pytest.mark.parametrize("how", ["edited", "deleted"])
    def test_phase_that_changed_a_fixed_acceptance_test_is_left_for_a_person(self, pipeline, how):
        # 리뷰 수정 세션이 고정 AC에 건너뛰기를 넣어도 검증 리뷰어가 놓치면 통과 기록이 남는다. 고정 AC가 처음 정한
        # 그대로인지는 합치는 자리에서 한 번 더 본다. 목록은 시작 커밋의 정의에서 읽는다(끝 커밋의 정의에는 없다).
        _plan_fixed_ac(pipeline)
        wt = _finish_with_a_fix_commit(pipeline, **{how: [AC_FILE]})
        error = rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline))
        assert error and "고정 AC" in error and AC_FILE in error
        assert self._is_untouched(pipeline, AC_FILE) and (pipeline / AC_FILE).exists()

    def test_acceptance_test_outside_the_list_is_fixed_when_its_folder_is_named_in_the_settings(self, pipeline):
        # AC 커맨드는 ac_files에 적지 않은 파일의 테스트도 돌린다. 그 파일들이 모인 폴더는 설정(fixed_ac_paths)으로 지킨다.
        shared = "tests/ac/test_shared.py"
        _plan_fixed_ac(pipeline, others=[shared])
        wt = _finish_with_a_fix_commit(pipeline, edited=[shared])
        target = rp.current_branch(pipeline)
        error = rp.merge_phase(pipeline, "a", wt, target, fixed_paths=["tests/ac/"])
        assert error and "고정 AC" in error and shared in error and AC_FILE not in error
        assert self._is_untouched(pipeline, shared)
        # 목록에도 설정에도 없는 파일은 고정 AC가 아니다.
        assert rp.merge_phase(pipeline, "a", wt, target) is None

    def test_fixed_folders_are_read_from_the_settings_the_phase_started_from(self, pipeline):
        # --watch를 띄울 때 읽은 설정만 쓰면, 도는 동안 합쳐진 phase가 보호할 폴더를 더했을 때 그 뒤에 시작한 phase를
        # 옛 목록으로 본다. phase가 시작한 커밋의 설정을 읽는다(부른 쪽은 옛 목록인 빈 목록을 넘긴다).
        shared = "tests/ac/test_shared.py"
        (pipeline / "harness.config.json").write_text(json.dumps({"fixed_ac_paths": ["tests/ac/"]}))
        _plan_fixed_ac(pipeline, others=[shared])
        wt = _finish_with_a_fix_commit(pipeline, edited=[shared])
        error = rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline), fixed_paths=[])
        assert error and "고정 AC" in error and shared in error
        assert self._is_untouched(pipeline, shared)

    @pytest.mark.parametrize("settings", ["{not json", json.dumps({"fixed_ac_paths": "tests/ac/"}),
                                          json.dumps({"fixed_ac_paths": ["tests/ac/", 3]}), json.dumps(["tests/ac/"])])
    def test_settings_that_cannot_be_read_where_the_phase_started_leave_it_for_a_person(self, pipeline, settings):
        # 읽을 수 없는 설정을 '보호할 폴더 없음'으로 읽으면 확인하지 못한 채 합친다.
        (pipeline / "harness.config.json").write_text(settings)
        _plan_fixed_ac(pipeline)
        wt = _finish_with_a_fix_commit(pipeline, edited=["tests/unit/test_a.py"])
        error = rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline))
        assert error and "harness.config.json" in error
        assert not (pipeline / "src" / "a.txt").exists()

    def test_file_added_under_a_fixed_folder_counts_as_a_change(self, pipeline):
        _plan_fixed_ac(pipeline)
        wt = _finish_with_a_fix_commit(pipeline, added=["tests/ac/nested/test_new.py"])
        error = rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline), fixed_paths=["tests/ac"])
        assert error and "tests/ac/nested/test_new.py" in error
        assert self._is_untouched(pipeline, "tests/ac/nested/test_new.py")

    def test_fixed_acceptance_test_that_was_moved_is_named_by_both_its_names(self, pipeline):
        # 옮기기만 해도 AC 커맨드가 그 테스트를 더는 찾지 못할 수 있다. 사람이 무엇이 어디로 갔는지 보게 두 이름을 다 낸다.
        _plan_fixed_ac(pipeline)
        wt = _start_work(pipeline, "a")
        _git(wt, "mv", AC_FILE, "tests/ac/renamed_test.py")
        _git(wt, "commit", "-q", "-m", "fix(a): address review findings")
        _settle(pipeline, "a")
        error = rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline), fixed_paths=["tests/ac/"])
        assert error and AC_FILE in error and "tests/ac/renamed_test.py" in error
        assert self._is_untouched(pipeline, AC_FILE) and (pipeline / AC_FILE).exists()

    def test_fixed_path_git_cannot_compare_is_not_taken_for_unchanged(self, pipeline):
        # 저장소 밖을 가리키는 경로처럼 git이 견주지 못하는 값은 "바뀐 것이 없다"가 아니다.
        _plan_fixed_ac(pipeline, ac_files=["../outside/test_a.py"])
        wt = _finish_with_a_fix_commit(pipeline)
        error = rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline))
        assert error and "고정 AC" in error and "확인하지 못했다" in error
        assert not (pipeline / "src" / "a.txt").exists()

    def test_phase_that_left_the_fixed_acceptance_tests_alone_is_merged(self, pipeline):
        _plan_fixed_ac(pipeline, others=["tests/ac/test_shared.py"])
        wt = _finish_with_a_fix_commit(pipeline, edited=["tests/unit/test_a.py"])
        assert rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline), fixed_paths=["tests/ac/"]) is None
        assert (pipeline / "src" / "a.txt").exists() and (pipeline / "tests" / "unit" / "test_a.py").exists()

    @pytest.mark.parametrize("edited, is_merged", [("tests/ac/[id].test.tsx", False), ("tests/ac/i.test.tsx", True)])
    def test_fixed_file_is_matched_by_its_name_as_written(self, pipeline, edited, is_merged):
        # 이름의 [ ] * ? 를 git이 패턴으로 읽으면 `[id].test.tsx`는 `i.test.tsx`를 가리키고 정작 그 파일은 놓친다.
        _plan_fixed_ac(pipeline, ac_files=["tests/ac/[id].test.tsx"], others=["tests/ac/i.test.tsx"])
        wt = _finish_with_a_fix_commit(pipeline, edited=[edited])
        error = rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline))
        assert (error is None) is is_merged
        assert is_merged or ("고정 AC" in error and edited in error)

    @pytest.mark.parametrize("definition", [
        "{",                                                              # JSON이 아니다
        "[]",                                                             # 정의가 아니라 목록이다
        json.dumps({"phase": "a"}),                                       # steps가 없다
        json.dumps({"phase": "a", "steps": {"0": {"ac_files": [AC_FILE]}}}),
        json.dumps({"phase": "a", "steps": ["step 0"]}),
        json.dumps({"phase": "a", "steps": [{"ac_files": AC_FILE}]}),     # 목록이 아니라 글자 하나
        json.dumps({"phase": "a", "steps": [{"ac_files": [AC_FILE, 3]}]}),
        None,                                                             # 파일이 없다
    ])
    def test_phase_whose_definition_cannot_be_read_at_its_start_is_left_for_a_person(self, pipeline, definition):
        # 어느 파일이 고정 AC인지 모르면 그것이 그대로인지도 알 수 없다. 모르는 채 합치지 않는다.
        index = pipeline / "phases" / "a" / "index.json"
        if definition is None:
            index.unlink()
        else:
            index.write_text(definition)
        _git(pipeline, "add", "-A")
        _git(pipeline, "commit", "-q", "-m", "plan: a definition nobody can read")
        wt = _start_work(pipeline, "a")
        (wt / "phases" / "a").mkdir(exist_ok=True)
        _settle(pipeline, "a")
        error = rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline))
        assert error and "phases/a/index.json" in error and "고정 AC" in error
        assert not (pipeline / "src" / "a.txt").exists()

    def test_merges_the_commit_that_was_checked_not_what_the_branch_points_to_later(self, pipeline, monkeypatch):
        # 확인과 merge 사이에 브랜치에 커밋이 더 붙어도, 합쳐지는 것은 리뷰어가 본 그 커밋이다.
        _start_work(pipeline, "a")
        wt = _settle(pipeline, "a")
        checked = _git(wt, "rev-parse", "HEAD").strip()
        (wt / "src" / "late.txt").write_text("unreviewed\n")
        _git(wt, "add", "-A")
        _git(wt, "commit", "-q", "-m", "feat(a): slipped in after the check")
        monkeypatch.setattr(rp, "reviewed_tip", lambda root, name, target: checked)
        assert rp.merge_phase(pipeline, "a", wt, rp.current_branch(pipeline)) is None
        assert (pipeline / "src" / "a.txt").exists() and not (pipeline / "src" / "late.txt").exists()
        assert _git(pipeline, "rev-parse", "HEAD^2").strip() == checked

    def test_does_not_merge_into_a_branch_the_phases_did_not_start_from(self, pipeline):
        target = rp.current_branch(pipeline)
        _start_work(pipeline, "a")
        wt = _settle(pipeline, "a")
        _git(pipeline, "checkout", "-q", "-b", "other")
        assert target in rp.merge_phase(pipeline, "a", wt, target)
        assert not (pipeline / "src" / "a.txt").exists()


class TestWatch:
    """끝날 때까지 돈다: 띄우기 → 기다리기 → 통과한 phase merge → 다음 묶음. 사람이 정해야 하는 것만 남기고 끝난다."""

    @pytest.fixture(autouse=True)
    def _wired(self, monkeypatch):
        self.alive = set()
        self.started = []
        self.naps = []
        monkeypatch.setattr(rp.phase_marker, "is_running", lambda worktree, name: name in self.alive)
        monkeypatch.setattr(rp, "launch", self._launch)
        monkeypatch.setattr(rp, "_clock", lambda: 0.0)
        self.outcome = {}       # phase → _settle에 넘길 인자(없으면 통과)
        self.files = {}

    def _launch(self, phase, root):
        """띄우자마자 끝나는 execute.py."""
        name = phase["dir"]
        self.started.append(name)
        _start_work(root, name, self.files.get(name))
        _settle(root, name, **self.outcome.get(name, {}))

    def _watch(self, root, limit=3):
        return rp.watch(root, limit, 0, sleep=self.naps.append)

    def test_merges_what_passed_and_starts_what_was_waiting(self, pipeline, capsys):
        assert self._watch(pipeline) == 0
        assert self.started == ["a", "b", "c"]
        assert _statuses(pipeline) == {"a": "completed", "b": "completed", "c": "completed"}
        assert all((pipeline / "src" / f"{name}.txt").exists() for name in "abc")
        assert "merge됨(3): a, b, c" in capsys.readouterr().out

    def test_waiting_phase_starts_from_the_merged_work_it_depends_on(self, pipeline):
        seen = {}
        real = self._launch

        def launch(phase, root):
            real(phase, root)
            seen[phase["dir"]] = (root.parent / f"wt-{phase['dir']}" / "src" / "a.txt").exists()
        rp.launch = launch
        self._watch(pipeline)
        assert seen["c"] is True

    def test_waits_while_a_phase_is_still_running(self, pipeline):
        def launch(phase, root):
            self.started.append(phase["dir"])
            _start_work(root, phase["dir"])
            self.alive.add(phase["dir"])
        rp.launch = launch

        def nap(seconds):
            self.naps.append(seconds)
            if len(self.naps) >= 3:   # 세 번째로 들여다볼 때부터는 돌던 phase가 끝나 있다
                for name in sorted(self.alive):
                    _settle(pipeline, name)
                self.alive.clear()
        assert rp.watch(pipeline, 3, 7, sleep=nap) == 0
        assert self.naps[:3] == [7, 7, 7] and _statuses(pipeline)["c"] == "completed"

    def test_phase_that_finishes_between_two_looks_is_still_merged(self, pipeline, monkeypatch):
        # 상태를 읽은 직후에도 phase는 끝날 수 있다. merge할 것을 고른 상태와 끝낼지를 정한 상태가 서로 다르면,
        # 그 사이에 끝난 phase를 합치지 않은 채 "돌고 있는 것도 띄울 것도 없다"로 끝나고 그것을 기다리던 phase도 뜨지 않는다.
        looks = {}

        def launch(phase, root):
            self.started.append(phase["dir"])
            _start_work(root, phase["dir"])

        def is_running(worktree, name):
            looks[name] = looks.get(name, 0) + 1
            if looks[name] == 2:      # 두 번째로 들여다보는 바로 그때 끝난다
                _settle(pipeline, name)
            return looks[name] < 2
        monkeypatch.setattr(rp, "launch", launch)
        monkeypatch.setattr(rp.phase_marker, "is_running", is_running)
        assert self._watch(pipeline) == 0
        assert self.started == ["a", "b", "c"]
        assert _statuses(pipeline) == {"a": "completed", "b": "completed", "c": "completed"}

    def test_merge_of_a_phase_is_tried_once_even_when_it_stays_pending_here(self, pipeline, capsys, monkeypatch):
        # merge는 됐는데 이 폴더의 index에 끝난 것으로 적히지 않는 브랜치가 있다(완료 표시가 커밋에 들어가지 않았다).
        # 그 phase는 계속 "끝나서 merge를 기다리는" 것으로 보인다. 볼 때마다 다시 합치면 끝나지 않는다.
        merges = []

        def merge_that_leaves_it_pending(root, name, worktree, target, max_risk, fixed_paths):
            merges.append(name)
            assert len(merges) < 10, "같은 phase를 되풀이해 merge한다"

        def launch(phase, root):
            if phase["dir"] != "b":
                return self._launch(phase, root)
            self.started.append("b")
            _start_work(root, "b")
            self.alive.add("b")          # b는 a가 끝난 뒤에도 얼마 동안 돈다

        def nap(seconds):
            self.naps.append(seconds)
            assert len(self.naps) < 10, "끝나지 않는다"
            if len(self.naps) == 3:
                _settle(pipeline, "b")
                self.alive.clear()
        monkeypatch.setattr(rp, "merge_phase", merge_that_leaves_it_pending)
        monkeypatch.setattr(rp, "launch", launch)
        assert rp.watch(pipeline, 3, 0, sleep=nap) == 1
        assert sorted(merges) == ["a", "b"]
        # 사람에게는 "merge한 뒤 다시 실행한다"가 아니라 실제로 일어난 일을 알린다. 이미 합친 것을 다시 합치라고 하면 같은 자리를 돈다.
        out = capsys.readouterr().out
        assert "merge됨(2): a, b" in out and "내 결정 필요(2)" in out
        assert out.count("merge했는데") == 2 and "merge한 뒤 다시 실행" not in out

    def test_phase_held_back_by_uncommitted_files_starts_once_they_are_committed(self, pipeline, monkeypatch):
        # --watch가 도는 동안 오케스트레이터는 다음 계획과 인수 테스트를 쓰고 커밋한다. 아직 커밋 전이라 못 띄운 phase를
        # 이번 실행 내내 빼 두면, 커밋한 뒤에도 뜨지 않는다.
        (pipeline / "phases" / "b" / "note.md").write_text("draft\n")

        def launch(phase, root):
            name = phase["dir"]
            self.started.append(name)
            _start_work(root, name)
            if name == "a":
                self.alive.add("a")          # a는 얼마 동안 돈다
            else:
                _settle(root, name)

        def nap(seconds):
            self.naps.append(seconds)
            assert len(self.naps) < 10, "끝나지 않는다"
            if len(self.naps) == 1:
                _git(pipeline, "add", "-A")
                _git(pipeline, "commit", "-q", "-m", "plan: b note")
            if len(self.naps) == 2:
                _settle(pipeline, "a")
                self.alive.clear()
        monkeypatch.setattr(rp, "launch", launch)
        assert rp.watch(pipeline, 3, 0, sleep=nap) == 0
        assert sorted(self.started) == ["a", "b", "c"]
        assert _statuses(pipeline) == {"a": "completed", "b": "completed", "c": "completed"}

    def test_phase_still_uncommitted_when_nothing_else_runs_is_left_for_a_person(self, pipeline, capsys):
        (pipeline / "phases" / "b" / "note.md").write_text("draft\n")
        assert self._watch(pipeline) == 1
        assert "b" not in self.started and _statuses(pipeline)["a"] == "completed"
        out = capsys.readouterr().out
        assert "커밋되지 않은" in out and "phases/b/note.md" in out
        assert out.count("띄우지 못함: b") == 1

    def test_stuck_phase_is_left_for_a_person_and_the_rest_goes_on(self, pipeline, capsys):
        self.outcome["a"] = {"status": "blocked", "review": {**PASSED, "blocking": 2}}
        assert self._watch(pipeline) == 1
        assert self.started == ["a", "b"] and _statuses(pipeline) == {"a": "pending", "b": "completed", "c": "pending"}
        out = capsys.readouterr().out
        assert "내 결정 필요(1)" in out and "a: " in out and "c: a 끝나기를 기다림" in out

    def test_stuck_phases_do_not_hold_slots(self, pipeline):
        self.outcome["a"] = {"status": "error", "review": None}
        assert self._watch(pipeline, limit=1) == 1
        assert self.started == ["a", "b"]

    def test_phase_that_finished_without_review_is_not_merged(self, pipeline, capsys):
        self.outcome["a"] = {"review": None}
        assert self._watch(pipeline) == 1
        assert _statuses(pipeline)["a"] == "pending" and "리뷰" in capsys.readouterr().out

    def test_conflicting_phase_is_reported_and_the_other_is_kept(self, pipeline, capsys):
        self.files = {"a": {"shared.txt": "a\n"}, "b": {"shared.txt": "b\n"}}
        assert self._watch(pipeline) == 1
        assert _statuses(pipeline) == {"a": "completed", "b": "pending", "c": "completed"}
        assert _git(pipeline, "status", "--porcelain") == ""
        assert "충돌" in capsys.readouterr().out

    def test_uncommitted_phase_is_reported_once_and_the_watch_ends(self, repo, capsys):
        # 띄울 수 없는 phase를 띄우려고 끝없이 돌지 않는다.
        _git(repo, "config", "user.name", "t")
        _git(repo, "config", "user.email", "t@t")
        assert self._watch(repo) == 1
        assert self.started == [] and self.naps == []
        assert capsys.readouterr().out.count("커밋되지 않은") == 2   # a, b 한 번씩

    def test_freshly_launched_phase_counts_as_running_until_it_marks_itself(self, pipeline, monkeypatch):
        # herdr pane에서 띄운 execute.py는 조금 뒤에 실행 표시를 남긴다. 그 사이를 '죽었다'로 읽으면 안 된다.
        clock = [0.0]
        monkeypatch.setattr(rp, "_clock", lambda: clock[0])

        def launch(phase, root):
            self.started.append(phase["dir"])
            _start_work(root, phase["dir"])            # 표시도 마무리 기록도 아직 없다
        rp.launch = launch

        def nap(seconds):
            self.naps.append(seconds)
            clock[0] += rp.LAUNCH_GRACE_SEC            # 여유 시간이 지나도 표시가 없으면 죽은 것이다
        assert rp.watch(pipeline, 3, 1, sleep=nap) == 1
        assert len(self.naps) == 1

    def test_high_risk_merges_are_listed_for_a_look_before_push(self, pipeline, capsys):
        self.outcome["b"] = {"review": {**PASSED, "risk_level": "high", "risk_score": 41}}
        assert self._watch(pipeline) == 0
        assert "b(high 41)" in capsys.readouterr().out

    def test_critical_phase_waits_for_a_person_and_so_do_its_dependents(self, pipeline, capsys):
        self.outcome["a"] = {"review": {**PASSED, "risk_level": "critical", "risk_score": 80}}
        assert self._watch(pipeline) == 1
        assert self.started == ["a", "b"] and _statuses(pipeline) == {"a": "pending", "b": "completed", "c": "pending"}
        out = capsys.readouterr().out
        assert "위험도 critical" in out and "c: a 끝나기를 기다림" in out

    def test_phase_that_changed_fixed_acceptance_tests_waits_for_a_person(self, pipeline, capsys):
        # 고정 AC를 바꾼 phase는 리뷰를 통과했어도 합치지 않는다. 그것을 기다리던 phase도 그 위에서 시작하지 않는다.
        _plan_fixed_ac(pipeline, others=["tests/ac/test_shared.py"])
        self.files["a"] = {"src/a.txt": "a\n", "tests/ac/test_shared.py": WEAKENED}
        assert rp.watch(pipeline, 3, 0, sleep=self.naps.append, fixed_paths=["tests/ac/"]) == 1
        assert self.started == ["a", "b"] and _statuses(pipeline) == {"a": "pending", "b": "completed", "c": "pending"}
        out = capsys.readouterr().out
        assert "고정 AC" in out and "tests/ac/test_shared.py" in out and "c: a 끝나기를 기다림" in out
        assert (pipeline / "tests" / "ac" / "test_shared.py").read_text() == AC_TEXT

    def test_risk_limit_from_the_settings_is_respected(self, pipeline):
        self.outcome["a"] = {"review": {**PASSED, "risk_level": "high", "risk_score": 41}}
        assert rp.watch(pipeline, 3, 0, "medium", sleep=self.naps.append) == 1
        assert _statuses(pipeline)["a"] == "pending"

    @pytest.mark.parametrize("failure, shown", [
        (RuntimeError("worktree 생성 실패: already exists"), "already exists"),
        (subprocess.CalledProcessError(1, ["herdr", "pane", "run", "p9", "python3 scripts/execute.py a"]), "herdr"),
        (OSError(28, "No space left on device"), "No space left"),
    ])
    def test_phase_that_could_not_start_frees_its_slot_for_the_next(self, pipeline, capsys, failure, shown):
        # 자리가 하나일 때 첫 phase를 띄우지 못했다고 끝내면, 띄울 수 있는 다음 phase가 '상한 도달'이라는 틀린 이유로 남는다.
        # 띄우다 난 예외가 그대로 올라가면 더 나쁘다. 돌고 있던 phase를 지켜보는 것까지 함께 끝난다.
        real = self._launch

        def launch(phase, root):
            if phase["dir"] == "a":
                raise failure
            real(phase, root)
        rp.launch = launch
        assert self._watch(pipeline, limit=1) == 1
        assert self.started == ["b"] and _statuses(pipeline)["b"] == "completed"
        out = capsys.readouterr().out
        assert shown in out and "상한" not in out

    @pytest.mark.parametrize("status", ["blocked", "error"])
    def test_phase_stuck_in_this_folder_is_not_reported_as_done(self, pipeline, capsys, status):
        # execute.py를 이 폴더에서 직접 돌리다 막힌 phase는 worktree가 없다. 빼놓고 '할 일 없음, 성공'으로 끝내면 안 된다.
        top = json.loads((pipeline / "phases" / "index.json").read_text())
        top["phases"] = [{"dir": "a", "status": status}]
        (pipeline / "phases" / "index.json").write_text(json.dumps(top, indent=2))
        _git(pipeline, "commit", "-q", "-am", "a stuck here")
        assert self._watch(pipeline) == 1
        out = capsys.readouterr().out
        assert "내 결정 필요(1)" in out and f"a: 이 폴더에서 {status}" in out

    def test_nothing_to_do_ends_quietly(self, pipeline, capsys):
        self._watch(pipeline)
        capsys.readouterr()
        assert self._watch(pipeline) == 0
        assert "시작할 phase 없음" in capsys.readouterr().out
