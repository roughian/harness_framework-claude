"""
execute.py 리팩터링 안전망 테스트.
리팩터링 전후 동작이 동일한지 검증한다.
"""

import json
import os
import subprocess
import sys
import textwrap
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import execute as ex


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _isolated_review_cache(tmp_path, monkeypatch):
    """리뷰 결과는 임시 폴더에 쓴다."""
    monkeypatch.setattr(ex.review, "RESULTS_DIR", tmp_path / "results")


@pytest.fixture
def tmp_project(tmp_path):
    """phases/, CLAUDE.md, docs/ 를 갖춘 임시 프로젝트 구조."""
    phases_dir = tmp_path / "phases"
    phases_dir.mkdir()

    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Rules\n- rule one\n- rule two")

    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    (docs_dir / "arch.md").write_text("# Architecture\nSome content")
    (docs_dir / "guide.md").write_text("# Guide\nAnother doc")

    return tmp_path


@pytest.fixture
def phase_dir(tmp_project):
    """step 3개를 가진 phase 디렉토리."""
    d = tmp_project / "phases" / "0-mvp"
    d.mkdir()

    index = {
        "project": "TestProject",
        "phase": "mvp",
        "steps": [
            {"step": 0, "name": "setup", "status": "completed", "summary": "프로젝트 초기화 완료"},
            {"step": 1, "name": "core", "status": "completed", "summary": "핵심 로직 구현"},
            {"step": 2, "name": "ui", "status": "pending"},
        ],
    }
    (d / "index.json").write_text(json.dumps(index, indent=2, ensure_ascii=False))
    (d / "step2.md").write_text("# Step 2: UI\n\nUI를 구현하세요.")

    return d


@pytest.fixture
def top_index(tmp_project):
    """phases/index.json (top-level)."""
    top = {
        "phases": [
            {"dir": "0-mvp", "status": "pending"},
            {"dir": "1-polish", "status": "pending"},
        ]
    }
    p = tmp_project / "phases" / "index.json"
    p.write_text(json.dumps(top, indent=2))
    return p


@pytest.fixture
def executor(tmp_project, phase_dir):
    """테스트용 StepExecutor 인스턴스. git 호출은 별도 mock 필요."""
    with patch.object(ex, "ROOT", tmp_project):
        inst = ex.StepExecutor("0-mvp")
    # 내부 경로를 tmp_project 기준으로 재설정
    inst._root = str(tmp_project)
    inst._phases_dir = tmp_project / "phases"
    inst._phase_dir = phase_dir
    inst._phase_dir_name = "0-mvp"
    inst._index_file = phase_dir / "index.json"
    inst._top_index_file = tmp_project / "phases" / "index.json"
    return inst


# ---------------------------------------------------------------------------
# _stamp (= 이전 now_iso)
# ---------------------------------------------------------------------------

class TestStamp:
    def test_returns_kst_timestamp(self, executor):
        result = executor._stamp()
        assert "+0900" in result

    def test_format_is_iso(self, executor):
        result = executor._stamp()
        dt = datetime.strptime(result, "%Y-%m-%dT%H:%M:%S%z")
        assert dt.tzinfo is not None

    def test_is_current_time(self, executor):
        before = datetime.now(ex.StepExecutor.TZ).replace(microsecond=0)
        result = executor._stamp()
        after = datetime.now(ex.StepExecutor.TZ).replace(microsecond=0) + timedelta(seconds=1)
        parsed = datetime.strptime(result, "%Y-%m-%dT%H:%M:%S%z")
        assert before <= parsed <= after


# ---------------------------------------------------------------------------
# _read_json / _write_json
# ---------------------------------------------------------------------------

class TestJsonHelpers:
    def test_roundtrip(self, tmp_path):
        data = {"key": "값", "nested": [1, 2, 3]}
        p = tmp_path / "test.json"
        ex.StepExecutor._write_json(p, data)
        loaded = ex.StepExecutor._read_json(p)
        assert loaded == data

    def test_save_ensures_ascii_false(self, tmp_path):
        p = tmp_path / "test.json"
        ex.StepExecutor._write_json(p, {"한글": "테스트"})
        raw = p.read_text()
        assert "한글" in raw
        assert "\\u" not in raw

    def test_save_indented(self, tmp_path):
        p = tmp_path / "test.json"
        ex.StepExecutor._write_json(p, {"a": 1})
        raw = p.read_text()
        assert "\n" in raw

    def test_load_nonexistent_raises(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            ex.StepExecutor._read_json(tmp_path / "nope.json")


# ---------------------------------------------------------------------------
# 문서 주입 (CLAUDE.md @import로 대체됨)
# ---------------------------------------------------------------------------

class TestPreambleDocs:
    def test_docs_and_claude_md_not_injected(self, executor):
        result = executor._build_preamble("")
        assert "rule one" not in result
        assert "# Architecture" not in result

    def test_includes_lessons_rule(self, executor):
        assert "docs/LESSONS.md" in executor._build_preamble("")


# ---------------------------------------------------------------------------
# _build_step_context
# ---------------------------------------------------------------------------

class TestBuildStepContext:
    def test_includes_completed_with_summary(self, phase_dir):
        index = json.loads((phase_dir / "index.json").read_text())
        result = ex.StepExecutor._build_step_context(index)
        assert "Step 0 (setup): 프로젝트 초기화 완료" in result
        assert "Step 1 (core): 핵심 로직 구현" in result

    def test_excludes_pending(self, phase_dir):
        index = json.loads((phase_dir / "index.json").read_text())
        result = ex.StepExecutor._build_step_context(index)
        assert "ui" not in result

    def test_excludes_completed_without_summary(self, phase_dir):
        index = json.loads((phase_dir / "index.json").read_text())
        del index["steps"][0]["summary"]
        result = ex.StepExecutor._build_step_context(index)
        assert "setup" not in result
        assert "core" in result

    def test_empty_when_no_completed(self):
        index = {"steps": [{"step": 0, "name": "a", "status": "pending"}]}
        result = ex.StepExecutor._build_step_context(index)
        assert result == ""

    def test_has_header(self, phase_dir):
        index = json.loads((phase_dir / "index.json").read_text())
        result = ex.StepExecutor._build_step_context(index)
        assert result.startswith("## 이전 Step 산출물")


# ---------------------------------------------------------------------------
# _build_preamble
# ---------------------------------------------------------------------------

class TestBuildPreamble:
    def test_includes_project_name(self, executor):
        result = executor._build_preamble("")
        assert "TestProject" in result

    def test_includes_step_context(self, executor):
        ctx = "## 이전 Step 산출물\n\n- Step 0: done"
        result = executor._build_preamble(ctx)
        assert "이전 Step 산출물" in result

    def test_includes_commit_example(self, executor):
        result = executor._build_preamble("")
        assert "feat(mvp):" in result

    def test_includes_rules(self, executor):
        result = executor._build_preamble("")
        assert "작업 규칙" in result
        assert "AC" in result

    def test_no_retry_section_by_default(self, executor):
        result = executor._build_preamble("")
        assert "이전 시도 실패" not in result

    def test_retry_section_with_prev_error(self, executor):
        result = executor._build_preamble("", prev_error="타입 에러 발생")
        assert "이전 시도 실패" in result
        assert "타입 에러 발생" in result

    def test_includes_max_retries(self, executor):
        result = executor._build_preamble("")
        assert str(ex.StepExecutor.MAX_RETRIES) in result

    def test_includes_index_path(self, executor):
        result = executor._build_preamble("")
        assert "/phases/0-mvp/index.json" in result

    def test_names_the_finish_line_and_the_time_limit(self, executor):
        # 끝내는 기준이 없으면 세션이 제한 시간까지 다듬다가 끊긴다(실측: step의 44%가 60분 제한에 걸렸다).
        executor._config["timeouts_sec"]["step"] = 1800
        result = executor._build_preamble("")
        assert "## 끝내는 기준" in result and "30분" in result
        assert result.index("## 작업 규칙") < result.index("## 끝내는 기준")


# ---------------------------------------------------------------------------
# _update_top_index
# ---------------------------------------------------------------------------

class TestUpdateTopIndex:
    def test_completed(self, executor, top_index):
        executor._top_index_file = top_index
        executor._update_top_index("completed")
        data = json.loads(top_index.read_text())
        mvp = next(p for p in data["phases"] if p["dir"] == "0-mvp")
        assert mvp["status"] == "completed"
        assert "completed_at" in mvp

    def test_error(self, executor, top_index):
        executor._top_index_file = top_index
        executor._update_top_index("error")
        data = json.loads(top_index.read_text())
        mvp = next(p for p in data["phases"] if p["dir"] == "0-mvp")
        assert mvp["status"] == "error"
        assert "failed_at" in mvp

    def test_blocked(self, executor, top_index):
        executor._top_index_file = top_index
        executor._update_top_index("blocked")
        data = json.loads(top_index.read_text())
        mvp = next(p for p in data["phases"] if p["dir"] == "0-mvp")
        assert mvp["status"] == "blocked"
        assert "blocked_at" in mvp

    def test_other_phases_unchanged(self, executor, top_index):
        executor._top_index_file = top_index
        executor._update_top_index("completed")
        data = json.loads(top_index.read_text())
        polish = next(p for p in data["phases"] if p["dir"] == "1-polish")
        assert polish["status"] == "pending"

    def test_nonexistent_dir_is_noop(self, executor, top_index):
        executor._top_index_file = top_index
        executor._phase_dir_name = "no-such-dir"
        original = json.loads(top_index.read_text())
        executor._update_top_index("completed")
        after = json.loads(top_index.read_text())
        for p_before, p_after in zip(original["phases"], after["phases"]):
            assert p_before["status"] == p_after["status"]

    def test_no_top_index_file(self, executor, tmp_path):
        executor._top_index_file = tmp_path / "nonexistent.json"
        executor._update_top_index("completed")  # should not raise


# ---------------------------------------------------------------------------
# _checkout_branch (mocked)
# ---------------------------------------------------------------------------

class TestRunGitSkipsReviewHooks:
    def test_git_calls_skip_git_review_hooks(self, executor):
        with patch("subprocess.run", return_value=MagicMock(returncode=0)) as run:
            executor._run_git("commit", "-m", "x")
        assert run.call_args.kwargs["env"]["HARNESS_SKIP_GIT_REVIEW"] == "1"


class TestCheckoutBranch:
    def _mock_git(self, executor, responses):
        call_idx = {"i": 0}
        def fake_git(*args):
            idx = call_idx["i"]
            call_idx["i"] += 1
            if idx < len(responses):
                return responses[idx]
            return MagicMock(returncode=0, stdout="", stderr="")
        executor._run_git = fake_git

    def test_already_on_branch(self, executor):
        self._mock_git(executor, [
            MagicMock(returncode=0, stdout="feat-mvp\n", stderr=""),
        ])
        executor._checkout_branch()  # should return without checkout

    def test_branch_exists_checkout(self, executor):
        self._mock_git(executor, [
            MagicMock(returncode=0, stdout="main\n", stderr=""),
            MagicMock(returncode=0, stdout="", stderr=""),
            MagicMock(returncode=0, stdout="", stderr=""),
        ])
        executor._checkout_branch()

    def test_branch_not_exists_create(self, executor):
        self._mock_git(executor, [
            MagicMock(returncode=0, stdout="main\n", stderr=""),
            MagicMock(returncode=1, stdout="", stderr="not found"),
            MagicMock(returncode=0, stdout="", stderr=""),
        ])
        executor._checkout_branch()

    def test_records_base_branch(self, executor):
        self._mock_git(executor, [
            MagicMock(returncode=0, stdout="develop\n", stderr=""),
            MagicMock(returncode=1, stdout="", stderr=""),
            MagicMock(returncode=0, stdout="", stderr=""),
        ])
        executor._checkout_branch()
        assert executor._base_branch == "develop"

    def test_checkout_fails_exits(self, executor):
        self._mock_git(executor, [
            MagicMock(returncode=0, stdout="main\n", stderr=""),
            MagicMock(returncode=1, stdout="", stderr=""),
            MagicMock(returncode=1, stdout="", stderr="dirty tree"),
        ])
        with pytest.raises(SystemExit) as exc_info:
            executor._checkout_branch()
        assert exc_info.value.code == 1

    def test_no_git_exits(self, executor):
        self._mock_git(executor, [
            MagicMock(returncode=1, stdout="", stderr="not a git repo"),
        ])
        with pytest.raises(SystemExit) as exc_info:
            executor._checkout_branch()
        assert exc_info.value.code == 1


# ---------------------------------------------------------------------------
# _commit_step (mocked)
# ---------------------------------------------------------------------------

class TestCommitStep:
    def test_two_phase_commit(self, executor):
        calls = []
        def fake_git(*args):
            calls.append(args)
            if args[:2] == ("diff", "--cached"):
                return MagicMock(returncode=1)
            return MagicMock(returncode=0, stdout="", stderr="")
        executor._run_git = fake_git

        executor._commit_step(2, "ui")

        commit_calls = [c for c in calls if c[0] == "commit"]
        assert len(commit_calls) == 2
        assert "feat(mvp):" in commit_calls[0][2]
        assert "chore(mvp):" in commit_calls[1][2]

    def test_no_code_changes_skips_feat_commit(self, executor):
        call_count = {"diff": 0}
        calls = []
        def fake_git(*args):
            calls.append(args)
            if args[:2] == ("diff", "--cached"):
                call_count["diff"] += 1
                if call_count["diff"] == 1:
                    return MagicMock(returncode=0)
                return MagicMock(returncode=1)
            return MagicMock(returncode=0, stdout="", stderr="")
        executor._run_git = fake_git

        executor._commit_step(2, "ui")

        commit_msgs = [c[2] for c in calls if c[0] == "commit"]
        assert len(commit_msgs) == 1
        assert "chore" in commit_msgs[0]


# ---------------------------------------------------------------------------
# _invoke_claude (mocked)
# ---------------------------------------------------------------------------

class TestInvokeClaude:
    def test_invokes_claude_with_correct_args(self, executor):
        mock_result = MagicMock(returncode=0, stdout='{"result": "ok"}', stderr="")
        step = {"step": 2, "name": "ui"}
        preamble = "PREAMBLE\n"

        with patch("subprocess.run", return_value=mock_result) as mock_run:
            output = executor._invoke_claude(step, preamble)

        cmd = mock_run.call_args[0][0]
        assert cmd[0] == "claude"
        assert "-p" in cmd
        assert "--permission-mode" in cmd and "--dangerously-skip-permissions" not in cmd
        assert "--output-format" in cmd
        assert "PREAMBLE" in cmd[-1]
        assert "UI를 구현하세요" in cmd[-1]

    def test_appends_lessons_matching_step_file(self, executor):
        docs = Path(executor._root) / "docs"
        (docs / "LESSONS.md").write_text("- [2026-10-10] UI 규칙 [키: UI를 구현]\n- [2026-10-11] 무관 [키: db/]\n")
        with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="{}", stderr="")) as mock_run:
            executor._invoke_claude({"step": 2, "name": "ui"}, "preamble")
        prompt = mock_run.call_args[0][0][-1]
        assert "## 지켜야 할 LESSONS" in prompt and "UI 규칙" in prompt and "무관" not in prompt

    def test_no_lessons_section_without_match(self, executor):
        with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="{}", stderr="")) as mock_run:
            executor._invoke_claude({"step": 2, "name": "ui"}, "preamble")
        assert "지켜야 할 LESSONS" not in mock_run.call_args[0][0][-1]

    def test_saves_output_json(self, executor):
        mock_result = MagicMock(returncode=0, stdout='{"ok": true}', stderr="")
        step = {"step": 2, "name": "ui"}

        with patch("subprocess.run", return_value=mock_result):
            executor._invoke_claude(step, "preamble")

        output_file = executor._phase_dir / "step2-output.json"
        assert output_file.exists()
        data = json.loads(output_file.read_text())
        assert data["step"] == 2
        assert data["name"] == "ui"
        assert data["exitCode"] == 0

    def test_nonexistent_step_file_exits(self, executor):
        step = {"step": 99, "name": "nonexistent"}
        with pytest.raises(SystemExit) as exc_info:
            executor._invoke_claude(step, "preamble")
        assert exc_info.value.code == 1

    def test_timeout_from_config(self, executor):
        mock_result = MagicMock(returncode=0, stdout="{}", stderr="")
        step = {"step": 2, "name": "ui"}

        with patch("subprocess.run", return_value=mock_result) as mock_run:
            executor._invoke_claude(step, "preamble")

        assert mock_run.call_args[1]["timeout"] == executor._config["timeouts_sec"]["step"]

    def test_uses_worker_model_and_effort(self, executor):
        mock_result = MagicMock(returncode=0, stdout="{}", stderr="")
        worker = {"cli": "claude", "model": "picked-model", "effort": "max"}
        executor._config["roles"]["worker"] = worker

        with patch("subprocess.run", return_value=mock_result) as mock_run:
            executor._invoke_claude({"step": 2, "name": "ui"}, "preamble")

        cmd = mock_run.call_args[0][0]
        assert cmd[cmd.index("--model") + 1] == worker["model"]
        assert cmd[cmd.index("--effort") + 1] == worker["effort"]

    def test_empty_worker_model_uses_cli_default(self, executor):
        executor._config["roles"]["worker"] = {"cli": "claude", "model": "", "effort": "max"}
        with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="{}", stderr="")) as mock_run:
            executor._invoke_claude({"step": 2, "name": "ui"}, "preamble")
        assert "--model" not in mock_run.call_args[0][0]

    def test_timeout_expired_is_recorded_not_raised(self, executor):
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("claude", 1)):
            output = executor._invoke_claude({"step": 2, "name": "ui"}, "preamble")
        assert output["exitCode"] == -1
        assert "timeout" in output["stderr"]


# ---------------------------------------------------------------------------
# progress_indicator (= 이전 Spinner)
# ---------------------------------------------------------------------------

class TestProgressIndicator:
    def test_context_manager(self):
        import time
        with ex.progress_indicator("test") as pi:
            time.sleep(0.15)
        assert pi.elapsed >= 0.1

    def test_elapsed_increases(self):
        import time
        with ex.progress_indicator("test") as pi:
            time.sleep(0.2)
        assert pi.elapsed > 0


# ---------------------------------------------------------------------------
# main() CLI 파싱 (mocked)
# ---------------------------------------------------------------------------

class TestMainCli:
    def test_no_args_exits(self):
        with patch("sys.argv", ["execute.py"]):
            with pytest.raises(SystemExit) as exc_info:
                ex.main()
            assert exc_info.value.code == 2  # argparse exits with 2

    def test_invalid_phase_dir_exits(self):
        with patch("sys.argv", ["execute.py", "nonexistent"]):
            with patch.object(ex, "ROOT", Path("/tmp/fake_nonexistent")):
                with pytest.raises(SystemExit) as exc_info:
                    ex.main()
                assert exc_info.value.code == 1

    def test_no_review_flag(self):
        with patch("sys.argv", ["execute.py", "0-mvp", "--no-review"]):
            with patch.object(ex, "StepExecutor") as mock_cls:
                ex.main()
        assert mock_cls.call_args[1]["review_enabled"] is False

    def test_missing_index_exits(self, tmp_project):
        (tmp_project / "phases" / "empty").mkdir()
        with patch("sys.argv", ["execute.py", "empty"]):
            with patch.object(ex, "ROOT", tmp_project):
                with pytest.raises(SystemExit) as exc_info:
                    ex.main()
                assert exc_info.value.code == 1


# ---------------------------------------------------------------------------
# _check_blockers (= 이전 main() error/blocked 체크)
# ---------------------------------------------------------------------------

class TestCheckBlockers:
    def _make_executor_with_steps(self, tmp_project, steps):
        d = tmp_project / "phases" / "test-phase"
        d.mkdir(exist_ok=True)
        index = {"project": "T", "phase": "test", "steps": steps}
        (d / "index.json").write_text(json.dumps(index))

        with patch.object(ex, "ROOT", tmp_project):
            inst = ex.StepExecutor.__new__(ex.StepExecutor)
        inst._root = str(tmp_project)
        inst._phases_dir = tmp_project / "phases"
        inst._phase_dir = d
        inst._phase_dir_name = "test-phase"
        inst._index_file = d / "index.json"
        inst._top_index_file = tmp_project / "phases" / "index.json"
        inst._phase_name = "test"
        inst._total = len(steps)
        return inst

    def test_error_step_exits_1(self, tmp_project):
        steps = [
            {"step": 0, "name": "ok", "status": "completed"},
            {"step": 1, "name": "bad", "status": "error", "error_message": "fail"},
        ]
        inst = self._make_executor_with_steps(tmp_project, steps)
        with pytest.raises(SystemExit) as exc_info:
            inst._check_blockers()
        assert exc_info.value.code == 1

    def test_blocked_step_exits_2(self, tmp_project):
        steps = [
            {"step": 0, "name": "ok", "status": "completed"},
            {"step": 1, "name": "stuck", "status": "blocked", "blocked_reason": "API key"},
        ]
        inst = self._make_executor_with_steps(tmp_project, steps)
        with pytest.raises(SystemExit) as exc_info:
            inst._check_blockers()
        assert exc_info.value.code == 2


# ---------------------------------------------------------------------------
# 리뷰 게이트 / PROGRESS 기록 / push 정책
# ---------------------------------------------------------------------------

def _merged(blocking=0, level="low", score=10):
    findings = [
        {"title": "SQL injection", "body": "b", "priority": 0, "confidence": 0.9, "file": "src/a.ts",
         "line_start": 3, "line_end": 4, "pre_existing": False, "found_by": ["claude"]}
    ] * blocking
    return {
        "base": "main", "base_commit": "b" * 40, "reviewers": ["claude", "codex"], "failed": {}, "committed_only": True,
        "verdict": "patch is incorrect" if blocking else "patch is correct",
        "risk": {"score": score, "level": level, "axes": {}},
        "blocking": blocking, "findings": findings, "summaries": {}, "head": "h" * 40,
    }


HEAD_SHA = "a" * 40


@pytest.fixture
def git_log(executor):
    """_run_git 호출을 기록하고, 스테이징된 변경이 있는 것처럼 응답한다."""
    calls = []

    def fake_git(*args):
        calls.append(args)
        if args[:2] == ("diff", "--cached"):
            return MagicMock(returncode=1, stdout="", stderr="")
        # 커밋을 묻는 명령에만 해시로 답한다. 목록을 내는 명령(status, ls-files, diff --name-status)은 빈 목록이다:
        # 고정 AC 경로에 바뀐 것이 없는 작업 폴더.
        is_commit_query = args[0] in ("rev-parse", "merge-base")
        if args[0] == "show":   # 기준 커밋의 index.json: AC를 적은 step이 없는 phase
            return MagicMock(returncode=0, stdout=json.dumps({"steps": []}), stderr="")
        return MagicMock(returncode=0, stdout=f"{HEAD_SHA}\n" if is_commit_query else "", stderr="")

    executor._run_git = fake_git
    return calls


class TestReviewPhase:
    def test_clean_review_records_and_skips_fix(self, executor, git_log):
        executor._run_claude = MagicMock(return_value=subprocess.CompletedProcess("claude", 0, "{}", ""))
        with patch.object(ex.review, "run_review", return_value=_merged()):
            result = executor._review_phase()
        assert result["blocking"] == 0
        executor._run_claude.assert_not_called()
        index = json.loads(executor._index_file.read_text())
        assert index["review"] == {"risk_score": 10, "risk_level": "low", "blocking": 0, "rounds": 0}

    def test_blocking_fixed_then_rereviewed(self, executor, git_log):
        executor._run_claude = MagicMock(return_value=subprocess.CompletedProcess("claude", 0, "{}", ""))
        with patch.object(ex.review, "run_review", side_effect=[_merged(blocking=1), _merged()]):
            executor._review_phase()
        prompt = executor._run_claude.call_args[0][0]
        assert "SQL injection" in prompt
        commits = [c for c in git_log if c[0] == "commit"]
        assert any("fix(mvp)" in c[2] for c in commits)
        assert json.loads(executor._index_file.read_text())["review"]["rounds"] == 1

    def test_still_blocking_blocks_phase(self, executor, git_log, tmp_project):
        executor._run_claude = MagicMock(return_value=subprocess.CompletedProcess("claude", 0, "{}", ""))
        with patch.object(ex.review, "run_review", return_value=_merged(blocking=2)):
            with pytest.raises(SystemExit) as exc_info:
                executor._review_phase()
        assert exc_info.value.code == 2
        index = json.loads(executor._index_file.read_text())
        assert "P0/P1" in index["blocked_reason"]
        assert "blocked" in (tmp_project / "docs" / "PROGRESS.md").read_text()

    def test_all_reviewers_failed_blocks_phase(self, executor, git_log):
        with patch.object(ex.review, "run_review", side_effect=ex.review.ReviewError("x")):
            with pytest.raises(SystemExit) as exc_info:
                executor._review_phase()
        assert exc_info.value.code == 2

    def test_review_cost_is_summed_over_rounds(self, executor, git_log):
        # 첫 리뷰와 검증 리뷰의 비용을 합쳐 남긴다(claude 리뷰어만 비용을 알려 준다).
        executor._run_claude = MagicMock(return_value=subprocess.CompletedProcess("claude", 0, "{}", ""))
        first = {**_merged(blocking=1), "usage": {"claude": {"cost_usd": 1.0, "turns": 9, "duration_sec": 60}}}
        again = {**_merged(), "usage": {"claude": {"cost_usd": 0.5, "turns": 4, "duration_sec": 30}}}
        with patch.object(ex.review, "run_review", side_effect=[first, again]):
            executor._review_phase()
        assert json.loads(executor._index_file.read_text())["review"]["cost_usd"] == 1.5

    @staticmethod
    def _stored_review(executor, blocking, cost):
        """앞 실행의 리뷰 게이트가 남긴 기록: 결과(review)와, 리뷰가 돌 때마다 바로 쓰는 누적 비용."""
        index = json.loads(executor._index_file.read_text())
        index["review"] = {"risk_score": 10, "risk_level": "low", "blocking": blocking, "rounds": 2, "cost_usd": cost}
        index["review_cost_usd"] = cost
        executor._index_file.write_text(json.dumps(index))

    @staticmethod
    def _costing(result, cost):
        return {**result, "usage": {"claude": {"cost_usd": cost, "turns": 3, "duration_sec": 20}}}

    def test_cost_of_a_run_that_ends_mid_gate_is_kept_and_an_older_review_is_not_added(self, executor, git_log):
        # 리뷰 게이트는 도중에 phase를 막고 끝날 수 있다(검증 리뷰어 전원 실패). 비용을 끝에서만 쓰면 그 실행의 비용이
        # 빠지고, 재개할 때는 그 전에 통과했던 다른 리뷰의 옛 비용에서 이어 세게 된다.
        executor._run_claude = MagicMock(return_value=subprocess.CompletedProcess("claude", 0, "{}", ""))
        self._stored_review(executor, blocking=0, cost=3.0)   # 예전에 통과로 끝난 리뷰
        blocked = self._costing(_merged(blocking=1), 1.0)
        with patch.object(ex.review, "run_review", side_effect=[blocked, ex.review.ReviewError("all failed")]), \
             pytest.raises(SystemExit):
            executor._review_phase()   # 처음부터 다시 한 리뷰가 막히고, 검증 리뷰에서 리뷰어가 모두 실패
        assert json.loads(executor._index_file.read_text())["review_cost_usd"] == 1.0

        (executor._phase_dir / "review.json").write_text(json.dumps(blocked))   # 실제 run_review가 남기는 결과
        with patch.object(ex.review, "run_review", return_value=self._costing(_merged(), 0.25)):
            executor._review_phase()   # 재개: 남은 지적만 검증
        assert json.loads(executor._index_file.read_text())["review"]["cost_usd"] == 1.25

    def test_cost_is_kept_when_the_fix_session_blocks_the_phase(self, executor, git_log):
        # 수정 세션이 사용량 한도로 돌지 못하면 _fix_review_findings가 phase를 막고 끝난다.
        with patch.object(ex.review, "run_review", return_value=self._costing(_merged(blocking=1), 1.0)), \
             patch.object(executor, "_fix_review_findings", side_effect=SystemExit(2)), pytest.raises(SystemExit):
            executor._review_phase()
        assert json.loads(executor._index_file.read_text())["review_cost_usd"] == 1.0

    def test_cost_of_a_review_in_which_every_reviewer_failed_is_kept(self, executor, git_log):
        # 리뷰어가 모두 실패하면 결과는 없어도 그 실행이 쓴 비용은 있다(결과 형식을 끝내 못 맞춘 claude 등).
        # 그 비용을 남기고, 리뷰어를 고친 뒤 다시 실행한 리뷰는 거기서 이어 센다(교차 리뷰 지적).
        spent = {"claude": {"cost_usd": 2.5, "turns": 20, "duration_sec": 60}}
        with patch.object(ex.review, "run_review", side_effect=ex.review.ReviewError("all failed", usage=spent)), \
             pytest.raises(SystemExit):
            executor._review_phase()
        assert json.loads(executor._index_file.read_text())["review_cost_usd"] == 2.5

        with patch.object(ex.review, "run_review", return_value=self._costing(_merged(), 0.5)):
            executor._review_phase()   # 다시 실행: 남은 리뷰 결과가 없으니 처음부터 리뷰한다
        assert json.loads(executor._index_file.read_text())["review"]["cost_usd"] == 3.0

    def test_review_without_cost_leaves_no_cost_record(self, executor, git_log):
        # 비용을 알려 주지 않는 리뷰어(codex)만 돌았으면 0을 적지 않는다. 예전 리뷰의 누적값도 남기지 않는다.
        self._stored_review(executor, blocking=0, cost=3.0)
        with patch.object(ex.review, "run_review", return_value=_merged()):
            executor._review_phase()
        index = json.loads(executor._index_file.read_text())
        assert "review_cost_usd" not in index and "cost_usd" not in index["review"]

    def test_resumed_review_keeps_the_cost_already_spent(self, executor, git_log):
        # 차단 뒤 재실행은 남은 지적만 검증한다. 비용을 0부터 다시 세면 앞 실행의 리뷰 비용이 기록에서 사라진다.
        (executor._phase_dir / "review.json").write_text(json.dumps(_merged(blocking=1)))
        self._stored_review(executor, blocking=1, cost=3.0)
        again = {**_merged(), "usage": {"claude": {"cost_usd": 0.25, "turns": 3, "duration_sec": 20}}}
        with patch.object(ex.review, "run_review", return_value=again):
            executor._review_phase()
        assert json.loads(executor._index_file.read_text())["review"]["cost_usd"] == 3.25

    def test_blocked_review_that_kept_no_base_commit_is_reviewed_from_the_start(self, executor, git_log):
        # 기준 커밋을 남기지 않은 옛 결과(base가 브랜치 이름뿐)는 검증 리뷰로 이어받을 수 없다: 그 이름이 첫 리뷰 때 가리킨
        # 커밋을 알 수 없다. 그 결과를 넘기면 review가 거절해 "모든 리뷰어 실패"로 잘못 막힌다. 처음부터 다시 리뷰한다.
        old_result = {key: value for key, value in _merged(blocking=1).items() if key != "base_commit"}
        (executor._phase_dir / "review.json").write_text(json.dumps(old_result))
        with patch.object(ex.review, "run_review", return_value=_merged()) as run_review:
            executor._review_phase()
        assert run_review.call_args.kwargs["previous"] is None

    def test_review_started_over_does_not_carry_an_old_cost(self, executor, git_log):
        # 지난 리뷰가 통과로 끝났으면 이번 리뷰는 처음부터 다시 하는 것이다. 지난 비용을 얹지 않는다.
        self._stored_review(executor, blocking=0, cost=3.0)
        fresh = {**_merged(), "usage": {"claude": {"cost_usd": 0.25, "turns": 3, "duration_sec": 20}}}
        with patch.object(ex.review, "run_review", return_value=fresh):
            executor._review_phase()
        assert json.loads(executor._index_file.read_text())["review"]["cost_usd"] == 0.25


class TestProgress:
    def test_completed_entry_lists_steps_and_commit_range(self, executor, git_log, tmp_project):
        executor._record_progress("completed")
        text = (tmp_project / "docs" / "PROGRESS.md").read_text()
        assert "mvp — completed" in text
        assert "- step 0 setup: 프로젝트 초기화 완료" in text
        assert f"main..{HEAD_SHA[:7]}" in text

    def test_includes_review_risk(self, executor, git_log, tmp_project):
        index = json.loads(executor._index_file.read_text())
        index["review"] = {"risk_score": 12, "risk_level": "low", "blocking": 0, "rounds": 1}
        executor._index_file.write_text(json.dumps(index))
        executor._record_progress("completed")
        assert "risk low 12" in (tmp_project / "docs" / "PROGRESS.md").read_text()

    def test_includes_review_cost(self, executor, git_log, tmp_project):
        index = json.loads(executor._index_file.read_text())
        index["review"] = {"risk_score": 12, "risk_level": "low", "blocking": 0, "rounds": 1, "cost_usd": 1.5}
        executor._index_file.write_text(json.dumps(index))
        executor._record_progress("completed")
        assert "- 리뷰 사용량: 약 $1.50" in (tmp_project / "docs" / "PROGRESS.md").read_text()

    def test_appends_not_overwrites(self, executor, git_log, tmp_project):
        executor._record_progress("blocked", "API key")
        executor._record_progress("completed")
        text = (tmp_project / "docs" / "PROGRESS.md").read_text()
        assert text.count("\n## ") == 2
        assert "blocked: API key" in text

    def test_commits_only_progress_file(self, executor, git_log):
        executor._record_progress("completed")
        commit = next(c for c in git_log if c[0] == "commit")
        assert commit[-2:] == ("--", "docs/PROGRESS.md")


class TestFinalizePush:
    def test_high_risk_skips_push(self, executor, git_log):
        executor._auto_push = True
        executor._finalize(_merged(level="high", score=40))
        assert not any(c[0] == "push" for c in git_log)

    def test_low_risk_pushes(self, executor, git_log):
        executor._auto_push = True
        executor._finalize(_merged())
        assert any(c[0] == "push" for c in git_log)

    def test_review_that_could_not_be_recorded_as_passed_is_not_pushed(self, executor, git_log, capsys):
        # execute.py의 push는 pre-push 리뷰를 건너뛴다. 통과로 남기지 못한 리뷰(커밋되지 않은 변경에서 이어진 사슬)까지
        # 보내면 커밋 전체를 본 리뷰 없이 원격에 올라간다.
        executor._auto_push = True
        executor._finalize({**_merged(), "committed_only": False})
        assert not any(c[0] == "push" for c in git_log)
        assert "push를 생략" in capsys.readouterr().out

    def test_no_review_pushes(self, executor, git_log):
        executor._auto_push = True
        executor._finalize(None)
        assert any(c[0] == "push" for c in git_log)


class TestReviewBaseAndWorkDir:
    def test_first_run_persists_base_branch(self, executor):
        TestCheckoutBranch()._mock_git(executor, [
            MagicMock(returncode=0, stdout="develop\n", stderr=""),
            MagicMock(returncode=1, stdout="", stderr=""),
            MagicMock(returncode=0, stdout="", stderr=""),
        ])
        executor._checkout_branch()
        assert json.loads(executor._index_file.read_text())["base_branch"] == "develop"

    def test_rerun_on_feature_branch_restores_base(self, executor):
        index = json.loads(executor._index_file.read_text())
        index["base_branch"] = "develop"
        executor._index_file.write_text(json.dumps(index))
        TestCheckoutBranch()._mock_git(executor, [MagicMock(returncode=0, stdout="feat-mvp\n", stderr="")])
        executor._checkout_branch()
        assert executor._base_branch == "develop"



class TestVerifyReview:
    def test_rereview_after_fix_is_verify_mode(self, executor, git_log):
        executor._run_claude = MagicMock(return_value=subprocess.CompletedProcess("claude", 0, "{}", ""))
        first = _merged(blocking=1)
        with patch.object(ex.review, "run_review", side_effect=[first, _merged()]) as mock_review:
            executor._review_phase()
        assert mock_review.call_args_list[0].kwargs["previous"] is None
        assert mock_review.call_args_list[1].kwargs["previous"] is first

    def test_rerun_after_blocked_starts_with_verify(self, executor, git_log):
        # blocked 뒤 재실행은 전체를 다시 보지 않고 지난 차단 지적만 검증한다.
        previous = _merged(blocking=1)
        (executor._phase_dir / "review.json").write_text(json.dumps(previous))
        with patch.object(ex.review, "run_review", return_value=_merged()) as mock_review:
            executor._review_phase()
        assert mock_review.call_args.kwargs["previous"] == previous

    def test_stops_after_max_rounds(self, executor, git_log):
        executor._run_claude = MagicMock(return_value=subprocess.CompletedProcess("claude", 0, "{}", ""))
        with patch.object(ex.review, "run_review", return_value=_merged(blocking=1)) as mock_review:
            with pytest.raises(SystemExit):
                executor._review_phase()
        assert mock_review.call_count == 1 + executor.MAX_REVIEW_FIX_ROUNDS

    def test_finalize_records_head_as_passed(self, executor, git_log):
        executor._finalize(_merged())
        assert ex.review.is_passed(HEAD_SHA, HEAD_SHA)
        # PR 단계가 다시 리뷰하지 않도록 최종 커밋에 결과를 남긴다.
        assert ex.review.load_result(HEAD_SHA)["blocking"] == 0

    @pytest.mark.parametrize("mark", [{"committed_only": False}, None])
    def test_finalize_records_no_pass_for_a_review_chain_that_began_on_uncommitted_changes(self, executor, git_log,
                                                                                             mark, capsys):
        # 검증 리뷰는 수정분만 본다. 첫 리뷰가 커밋되지 않은 변경을 봤으면(또는 그것을 남기지 않은 옛 결과면) 차단 0건이어도
        # 커밋 전체를 본 리뷰가 없다. 통과로 남기면 --watch가 그 phase를 합치고 pre-push가 리뷰를 건너뛴다.
        result = _merged()
        del result["committed_only"]
        executor._finalize({**result, **(mark or {})})
        assert ex.review.load_result(HEAD_SHA) is None
        out = capsys.readouterr().out
        assert "커밋되지 않은 변경" in out
        # review.json은 이미 커밋돼 있다. 지우라고 하면 그 삭제가 다시 '커밋되지 않은 변경'이 된다.
        assert "지우" not in out and "다시 실행" in out

    def test_finalize_keeps_the_pass_when_the_review_base_has_moved_on(self, executor, git_log):
        # 커밋을 준 리뷰는 `기준...head`, 둘이 갈라진 곳부터를 본다. 기준 브랜치가 따로 나아가 기준이 이 브랜치의 조상이
        # 아니어도 범위는 정해져 있다. 통과를 남기고 push도 한다.
        fake = executor._run_git
        executor._run_git = lambda *args: (MagicMock(returncode=1, stdout="", stderr="")
                                           if args[:2] == ("merge-base", "--is-ancestor") else fake(*args))
        executor._auto_push = True
        executor._finalize(_merged())
        assert ex.review.is_passed(HEAD_SHA, HEAD_SHA)
        assert ex.review.load_result(HEAD_SHA)["range_start"] == HEAD_SHA
        assert any(c[0] == "push" for c in git_log)

    def test_finalize_records_the_pass_from_the_commit_the_review_was_based_on(self, executor, git_log):
        # 통과로 남기는 범위는 리뷰가 기준으로 삼은 그 커밋에서 구한다. 브랜치 이름으로 다시 구하면, 리뷰 뒤에 그 브랜치가
        # 움직였을 때 리뷰가 보지 않은 범위가 통과로 남을 수 있다. 그 커밋을 남기지 않은 옛 결과는 이름으로 구한다.
        executor._finalize(_merged())
        assert ("merge-base", "b" * 40, HEAD_SHA) in git_log and ("merge-base", "main", HEAD_SHA) not in git_log
        git_log.clear()
        executor._finalize({key: value for key, value in _merged().items() if key != "base_commit"})
        assert ("merge-base", "main", HEAD_SHA) in git_log


class TestReviewSeesCommitsOnly:
    """phase 리뷰 게이트는 작업 폴더가 아니라 커밋을 본다. 작업 폴더를 보면, AC 실행이 남긴 파일 하나로 리뷰가
    '커밋되지 않은 변경을 본 리뷰'가 되어 통과가 남지 않고, 다시 실행해도 같은 파일 때문에 똑같이 막힌다."""

    @staticmethod
    def _status(ac_repo):
        return ac_repo("status", "--porcelain", "--untracked-files=all").splitlines()

    def test_run_review_gets_the_head_commit(self, executor, git_log):
        with patch.object(ex.review, "run_review", return_value=_merged()) as run_review:
            executor._run_review(executor._phase_dir / "review.json")
        assert run_review.call_args.kwargs["head"] == HEAD_SHA
        assert ("rev-parse", "HEAD") in git_log

    def test_commit_records_makes_no_commit_when_the_records_are_unchanged(self, executor, ac_repo):
        before = ac_repo("rev-parse", "HEAD")
        assert executor._commit_records("chore(mvp): records") is False
        assert ac_repo("rev-parse", "HEAD") == before

    def test_commit_records_commits_exactly_the_record_files(self, executor, ac_repo, tmp_project):
        (executor._phase_dir / "review.json").write_text(json.dumps(_merged(blocking=1)))
        executor._write_json(executor._index_file, {**json.loads(executor._index_file.read_text()), "x": 1})
        executor._update_top_index("completed")
        (tmp_project / "stray.txt").write_text("a person's work\n")
        assert executor._commit_records("chore(mvp): records") is True
        assert ac_repo("log", "-1", "--format=%s") == "chore(mvp): records"
        assert sorted(ac_repo("show", "--name-only", "--format=", "HEAD").splitlines()) == [
            "phases/0-mvp/index.json", "phases/0-mvp/review.json", "phases/index.json"]
        assert self._status(ac_repo) == ["?? stray.txt"]

    def test_finalize_commits_only_its_record_files(self, executor, ac_repo, tmp_project, capsys):
        # git add -A로 커밋하면 리뷰가 보지 않은 파일(사람의 작업, AC가 남긴 파일)이 통과가 남는 커밋에 실린다.
        (tmp_project / "stray.txt").write_text("a person's work\n")
        executor._finalize(None)
        assert ac_repo("log", "-2", "--format=%s").splitlines() == ["docs(progress): mvp completed",
                                                                   "chore(mvp): mark phase completed"]
        assert sorted(ac_repo("show", "--name-only", "--format=", "HEAD~1").splitlines()) == [
            "phases/0-mvp/index.json", "phases/index.json"]
        assert self._status(ac_repo) == ["?? stray.txt"]
        assert "✓ chore(mvp): mark phase completed" in capsys.readouterr().out

    def test_resumed_review_with_uncommitted_changes_outside_phases_notes_them_and_still_reviews(
            self, executor, ac_repo, tmp_project, capsys):
        (executor._phase_dir / "review.json").write_text(json.dumps(_merged(blocking=1)))
        for name in "abcdefg":
            (tmp_project / f"{name}.txt").write_text("a person's work\n")
        with patch.object(ex.review, "run_review", return_value=_merged()) as run_review:
            executor._review_phase()
        assert run_review.called
        out = capsys.readouterr().out
        assert "커밋되지 않은 변경은 리뷰에 들어가지 않습니다" in out and "a.txt" in out and "f.txt" not in out

    def test_resumed_review_with_only_record_changes_prints_no_notice(self, executor, ac_repo, capsys):
        (executor._phase_dir / "review.json").write_text(json.dumps(_merged(blocking=1)))
        with patch.object(ex.review, "run_review", return_value=_merged()):
            executor._review_phase()
        assert "커밋되지 않은 변경" not in capsys.readouterr().out

    def test_files_the_ac_run_leaves_behind_neither_block_the_review_nor_withhold_its_pass(
            self, executor, ac_repo, tmp_project, tmp_path_factory, monkeypatch):
        # 처음부터 끝까지 진짜 리뷰 경로로 본다(run_review를 대신하면 이 문제를 놓친다): 다시 실행한 phase가 AC를 돌리고,
        # 그 실행이 추적하지 않는 파일을 남긴다. 리뷰는 커밋만 보므로 통과가 남고, 남은 파일은 그대로 있다.
        monkeypatch.setattr(ex.review, "ROOT", tmp_project)
        monkeypatch.setattr(ex.review, "REVIEW_DIR", tmp_path_factory.mktemp("review"))
        monkeypatch.setattr(ex.review, "STATUS_FILE", ex.review.REVIEW_DIR / "status.json")
        monkeypatch.setattr(ex.review, "RESULTS_DIR", tmp_path_factory.mktemp("results"))
        ac_repo("checkout", "-q", "-b", "feat-mvp")
        (tmp_project / "feature.txt").write_text("the phase's work\n")
        ac_repo("add", "-A")
        ac_repo("commit", "-q", "-m", "feat(mvp): work")
        index = json.loads(executor._index_file.read_text())
        index["blocked_reason"] = "review: 모든 리뷰어 실패"   # 막혔다가 다시 실행한 phase
        executor._index_file.write_text(json.dumps(index))
        clean = {"findings": [], "summary": "ok", "verdict": "patch is correct",
                 "risk": {"score": 5, "axes": {"security": 0, "scope": 5, "breaking": 0, "tests": 0, "migration": 0}}}
        monkeypatch.setattr(ex.review, "_run_reviewers",
                            lambda reviewers, prompt, timeout, work_dir: ({name: clean for name in reviewers}, {}, {}))
        check = executor._check_fixed_ac_on_rerun

        def ac_run_leaves_a_file():
            check()
            (tmp_project / "coverage.out").write_text("left by the AC run\n")

        executor._check_fixed_ac_on_rerun = ac_run_leaves_a_file
        result = executor._review_phase()
        assert result["blocking"] == 0 and result["committed_only"] is True
        executor._finalize(result)
        head = ac_repo("rev-parse", "HEAD")
        assert ex.review.load_result(head)["committed_only"] is True
        assert ex.review.is_passed(ac_repo("merge-base", "main", head), head)
        assert "?? coverage.out" in self._status(ac_repo)


class TestHeaderModelSelection:
    def _config(self, executor, selected_at, worker_model=""):
        executor._config = {
            "selection": {"selected_at": selected_at},
            "roles": {
                "worker": {"cli": "claude", "model": worker_model, "effort": "max"},
                "reviewers": [{"name": "codex", "cli": "codex", "model": "", "effort": "max"}],
            },
        }

    def test_prints_models_and_cli_default(self, executor, capsys):
        self._config(executor, "2026-10-10", worker_model="claude-sonnet-5-5")
        with patch.object(ex, "_today", return_value=ex.date(2026, 10, 11)):
            executor._print_header()
        out = capsys.readouterr().out
        assert "worker: claude-sonnet-5-5" in out
        assert "codex: CLI 기본" in out
        assert "2026-10-10" in out
        assert "WARN" not in out

    def test_warns_when_selection_stale(self, executor, capsys):
        self._config(executor, "2026-10-01")
        with patch.object(ex, "_today", return_value=ex.date(2026, 10, 10)):
            executor._print_header()
        assert "WARN" in capsys.readouterr().out

    def test_warns_when_never_selected(self, executor, capsys):
        self._config(executor, "")
        executor._print_header()
        assert "WARN" in capsys.readouterr().out

    def test_prints_effort_permission_mode_and_retry_ladder(self, executor, capsys):
        self._config(executor, "2026-10-10", worker_model="claude-sonnet-5-5")
        executor._config["roles"]["worker"].update(effort="high", escalation=[{"effort": "xhigh"}])
        with patch.object(ex, "_today", return_value=ex.date(2026, 10, 11)):
            executor._print_header()
        out = capsys.readouterr().out
        assert "worker: claude-sonnet-5-5 (high)" in out
        assert "권한 auto" in out and "claude-sonnet-5-5 (xhigh)" in out

    def _worker_line(self, executor, capsys, **worker):
        executor._config["roles"]["worker"].update(worker)
        with patch.object(ex, "_today", return_value=ex.date(2026, 10, 11)):
            executor._print_header()
        return next(line for line in capsys.readouterr().out.splitlines() if "권한" in line)

    def test_retry_ladder_shows_only_the_rungs_a_retry_will_use(self, executor, capsys):
        # worker의 effort보다 올리지 않는 칸은 재시도에 쓰이지 않는다. 그 칸까지 그리면 같은 단계가 되풀이되어
        # 오르지 않는 재시도가 오르는 것처럼 보인다(교차 리뷰 지적).
        self._config(executor, "2026-10-10", worker_model="m")
        ladder = [{"effort": "xhigh"}, {"effort": "max"}]
        assert self._worker_line(executor, capsys, effort="high", escalation=ladder).endswith("재시도 m (xhigh) → m (max)")
        assert self._worker_line(executor, capsys, effort="xhigh", escalation=ladder).endswith("재시도 m (max)")
        assert "재시도" not in self._worker_line(executor, capsys, effort="max", escalation=ladder)


# ---------------------------------------------------------------------------
# worker 세션을 띄우는 방식: 권한 모드, MCP, 표준 입력, 환경
# ---------------------------------------------------------------------------

class TestWorkerLaunch:
    def _launch(self, executor, **worker):
        executor._config["roles"]["worker"] = {"cli": "claude", "model": "m", "effort": "high", **worker}
        with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="{}", stderr="")) as run:
            executor._invoke_claude({"step": 2, "name": "ui"}, "preamble")
        return run.call_args[0][0], run.call_args[1]

    def test_permission_mode_defaults_to_auto(self, executor):
        # bypassPermissions는 격리된 컨테이너·VM용이다. 개발자 Mac에서 도는 worker는 호출마다 분류기를 거친다.
        cmd, _ = self._launch(executor)
        assert cmd[cmd.index("--permission-mode") + 1] == "auto"

    def test_permission_mode_from_config(self, executor):
        cmd, _ = self._launch(executor, permission_mode="bypassPermissions")
        assert cmd[cmd.index("--permission-mode") + 1] == "bypassPermissions"

    def test_personal_mcp_servers_are_left_out(self, executor):
        # 사람 없이 도는 worker에 사용자의 개인 MCP(브라우저 조작, 문헌 관리 등)를 붙이지 않는다.
        cmd, _ = self._launch(executor)
        assert "--strict-mcp-config" in cmd and "--mcp-config" not in cmd

    def test_project_mcp_servers_are_kept(self, executor, tmp_project):
        (tmp_project / ".mcp.json").write_text('{"mcpServers": {}}')
        cmd, _ = self._launch(executor)
        assert cmd[cmd.index("--mcp-config") + 1] == str(tmp_project / ".mcp.json")

    def test_prompt_is_not_read_as_an_option_value(self, executor, tmp_project):
        # --mcp-config처럼 값을 여러 개 받는 옵션 바로 뒤에 프롬프트를 두면 그 옵션의 값으로 읽힌다.
        (tmp_project / ".mcp.json").write_text('{"mcpServers": {}}')
        cmd, _ = self._launch(executor)
        assert cmd[-3:-1] == ["--output-format", "json"] and "preamble" in cmd[-1]

    def test_stdin_is_closed(self, executor):
        # 물려받은 stdin이 터미널이 아니면 claude -p가 입력을 3초 기다리고, 들어온 내용을 프롬프트에 붙인다.
        _, kwargs = self._launch(executor)
        assert kwargs["stdin"] == subprocess.DEVNULL

    def test_effort_env_var_does_not_override_the_role(self, executor, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_EFFORT_LEVEL", "max")
        _, kwargs = self._launch(executor)
        assert "CLAUDE_CODE_EFFORT_LEVEL" not in kwargs["env"]


# ---------------------------------------------------------------------------
# 재시도 사다리: 실패한 재시도만 effort(또는 모델)를 올린다
# ---------------------------------------------------------------------------

class TestEscalation:
    LADDER = {"cli": "claude", "model": "m", "effort": "high", "escalation": [{"effort": "xhigh"}, {"effort": "max"}]}
    OK = MagicMock(returncode=0, stdout="{}", stderr="")

    @staticmethod
    def _effort(call):
        cmd = call.args[0]
        return cmd[cmd.index("--effort") + 1]

    def _efforts(self, executor, claude_results, worker=None, step=None):
        """AC가 계속 실패하는 step을 끝까지 돌리고, 시도마다 worker가 받은 effort를 돌려준다."""
        executor._config["roles"]["worker"] = dict(worker or self.LADDER)
        executor._run_git = _git()
        with patch("subprocess.run", side_effect=claude_results) as run, _ac_run(1, "FAILED test_ui"), \
             patch.object(executor, "_record_progress"), pytest.raises(SystemExit):
            executor._execute_single_step(step or AC_STEP)
        return [self._effort(call) for call in run.call_args_list]

    def test_failed_attempts_climb_the_ladder(self, executor):
        assert self._efforts(executor, [self.OK] * 3) == ["high", "xhigh", "max"]

    def test_step_that_starts_at_max_is_never_retried_below_it(self, executor):
        # 사다리 칸에 worker와 같은 모델 이름이 적혀 있어도 그 칸은 effort로 견준다. 이름만 보고 올리는 칸으로 치면
        # max로 시작한 step이 실패했을 때 xhigh로 내려가 다시 돈다(교차 리뷰 지적).
        worker = {**self.LADDER, "escalation": [{"model": "m", "effort": "xhigh"}, {"model": "m", "effort": "max"}]}
        efforts = self._efforts(executor, [self.OK] * 3, worker=worker, step={**AC_STEP, "effort": "max"})
        assert efforts == ["max", "max", "max"]

    def test_timed_out_attempt_stays_on_its_level(self, executor):
        # 시간이 모자랐던 시도를 더 오래 생각하는 단계로 올리면 또 시간 초과로 끝난다.
        results = [subprocess.TimeoutExpired("claude", 1), self.OK, self.OK]
        assert self._efforts(executor, results) == ["high", "high", "xhigh"]

    def test_sessions_after_the_step_are_back_on_the_base_role(self, executor):
        # 리뷰 수정 세션까지 마지막 재시도의 단계로 돌지 않게 한다.
        self._efforts(executor, [self.OK] * 3)
        with patch("subprocess.run", return_value=self.OK) as run:
            executor._run_claude("fix prompt")
        assert self._effort(run.call_args) == "high"

    def test_retry_tag_names_the_raised_role(self, executor):
        tags = []

        @ex.contextlib.contextmanager
        def indicator(label):
            tags.append(label)
            yield ex.types.SimpleNamespace(elapsed=0.0)

        with patch.object(ex, "progress_indicator", indicator):
            self._efforts(executor, [self.OK] * 3)
        assert "xhigh" not in tags[0] and "m (xhigh)" in tags[1] and "m (max)" in tags[2]


# ---------------------------------------------------------------------------
# 사용량 기록: effort·모델을 바꿨을 때 무엇이 달라졌는지 재려고 시도마다 비용·턴·시간을 남긴다
# ---------------------------------------------------------------------------

def _claude_result(cost, turns, duration_ms):
    return _out(0, json.dumps({"total_cost_usd": cost, "num_turns": turns, "duration_ms": duration_ms}))


def _step(phase_dir, number=2):
    return json.loads((phase_dir / "index.json").read_text())["steps"][number]


class TestUsage:
    def test_usage_is_summed_over_attempts(self, executor, phase_dir):
        executor._record_usage(2, _claude_result(0.5, 10, 60000), {"model": "m", "effort": "high"})
        executor._record_usage(2, _claude_result(0.25, 5, 30500), {"model": "m", "effort": "xhigh"})
        assert _step(phase_dir)["usage"] == {
            "attempts": 2, "cost_usd": 0.75, "turns": 15, "duration_sec": 90, "model": "m", "effort": "xhigh"}

    def test_attempt_without_a_result_is_still_counted(self, executor, phase_dir):
        executor._record_usage(2, _out(-1, stderr="timeout after 3600s"), {"model": "m", "effort": "high"})
        usage = _step(phase_dir)["usage"]
        assert (usage["attempts"], usage["cost_usd"], usage["turns"]) == (1, 0, 0)

    def test_attempt_cut_off_by_the_time_limit_keeps_the_time_it_ran(self, executor, phase_dir):
        # 시간 초과로 끊긴 실행은 claude 결과가 없다. 0초로 적히면 제한 시간을 다 쓴 step이 가장 빨리 끝난 것처럼 보인다.
        timeout = subprocess.TimeoutExpired("claude", 3600)
        with patch.object(ex.subprocess, "run", side_effect=timeout), \
             patch.object(ex, "_clock", side_effect=[100.0, 3700.0]):
            executor._invoke_claude({"step": 2, "name": "ui"}, "p")
        usage = _step(phase_dir)["usage"]
        assert (usage["attempts"], usage["duration_sec"]) == (1, 3600)

    def test_time_reported_by_claude_is_used_when_there_is_one(self, executor, phase_dir):
        done = subprocess.CompletedProcess("claude", 0, _claude_result(0.5, 10, 60000)["stdout"], "")
        with patch.object(ex.subprocess, "run", return_value=done), \
             patch.object(ex, "_clock", side_effect=[100.0, 190.0]):
            executor._invoke_claude({"step": 2, "name": "ui"}, "p")
        assert _step(phase_dir)["usage"]["duration_sec"] == 60

    def test_every_run_of_a_step_is_recorded_once(self, executor, phase_dir):
        executor._run_git = _git()

        def run(prompt):
            _set_status(phase_dir, status="completed", summary="done")
            return subprocess.CompletedProcess("claude", 0, _claude_result(0.5, 10, 60000)["stdout"], "")

        with patch.object(executor, "_run_claude", side_effect=run), patch.object(executor, "_record_progress"):
            assert executor._execute_single_step({"step": 2, "name": "ui"}) is True
        step = _step(phase_dir)
        assert step["status"] == "completed"
        assert (step["usage"]["attempts"], step["usage"]["turns"], step["usage"]["cost_usd"]) == (1, 10, 0.5)

    def test_run_cut_short_by_a_usage_limit_is_counted_too(self, executor, phase_dir):
        # 한도에 걸리기 전에 쓴 비용·턴도 그 step에 든 것이다. 기다렸다가 다시 돌린 마지막 결과만 세면
        # 한도를 넘나든 step이 실제보다 싸 보여, effort·모델을 비교하는 자료가 틀어진다.
        limited = json.dumps({"is_error": True, "api_error_status": 429, "total_cost_usd": 2.0, "num_turns": 20,
                              "duration_ms": 90000})
        runs = [subprocess.CompletedProcess("claude", 1, limited, ""),
                subprocess.CompletedProcess("claude", 0, _claude_result(0.5, 5, 30000)["stdout"], "")]
        with patch.object(executor, "_run_claude", side_effect=runs), patch.object(ex.time, "sleep"):
            executor._invoke_until_unlimited({"step": 2, "name": "ui"}, "p")
        usage = _step(phase_dir)["usage"]
        assert (usage["attempts"], usage["cost_usd"], usage["turns"], usage["duration_sec"]) == (2, 2.5, 25, 120)

    def test_progress_entry_totals_worker_usage(self, executor, git_log, tmp_project):
        index = json.loads(executor._index_file.read_text())
        index["steps"][0]["usage"] = {"attempts": 1, "cost_usd": 0.5, "turns": 10, "duration_sec": 60}
        index["steps"][1]["usage"] = {"attempts": 2, "cost_usd": 1.25, "turns": 30, "duration_sec": 600}
        executor._index_file.write_text(json.dumps(index))
        executor._record_progress("completed")
        assert "- worker 사용량: 3회 실행, 40턴, 약 $1.75" in (tmp_project / "docs" / "PROGRESS.md").read_text()

    def test_progress_entry_has_no_usage_line_without_records(self, executor, git_log, tmp_project):
        executor._record_progress("completed")
        assert "사용량" not in (tmp_project / "docs" / "PROGRESS.md").read_text()


class TestLimitWaitRecord:
    """사용량 한도에서 기다린 시간을 남긴다. 동시에 돌리는 phase 수를 올릴지 내릴지는 이 숫자로 정한다.
    기다린 시간이 쌓이면 더 많이 함께 돌려도 한도에 먼저 닿을 뿐이다."""

    def test_wait_is_added_to_the_step_and_the_phase(self, executor, phase_dir):
        with patch.object(executor, "_invoke_claude", side_effect=[LIMITED, LIMITED, _out(0, "{}")]), \
             patch.object(ex.time, "sleep"):
            executor._invoke_until_unlimited({"step": 2, "name": "ui"}, "p")
        assert _step(phase_dir)["usage"]["limit_wait_sec"] == 900
        assert json.loads((phase_dir / "index.json").read_text())["limit_wait_sec"] == 900

    def test_counting_the_next_run_keeps_the_wait(self, executor, phase_dir):
        executor._note_limit_wait(300, 2)
        executor._record_usage(2, _claude_result(0.5, 10, 60000), {"model": "m", "effort": "high"})
        usage = _step(phase_dir)["usage"]
        assert (usage["limit_wait_sec"], usage["attempts"]) == (300, 1)

    def test_review_fix_wait_counts_toward_the_phase(self, executor, phase_dir):
        limited = subprocess.CompletedProcess("claude", 1, "", "Claude AI usage limit reached|1760000000")
        ok = subprocess.CompletedProcess("claude", 0, "{}", "")
        executor._run_git = _git()
        with patch.object(executor, "_run_claude", side_effect=[limited, ok]), patch.object(ex.time, "sleep"), \
             patch.object(ex.review, "build_fix_prompt", return_value="fix"):
            executor._fix_review_findings({})
        index = json.loads((phase_dir / "index.json").read_text())
        assert index["limit_wait_sec"] == 300 and all("usage" not in step for step in index["steps"])

    def test_progress_entry_shows_time_lost_to_usage_limits(self, executor, git_log, tmp_project):
        index = json.loads(executor._index_file.read_text())
        index["limit_wait_sec"] = 2700
        executor._index_file.write_text(json.dumps(index))
        executor._record_progress("completed")
        assert "- 사용량 한도 대기: 45분" in (tmp_project / "docs" / "PROGRESS.md").read_text()


class TestStepEffort:
    """step마다 effort를 달리할 수 있다(index.json의 steps[].effort). 적지 않으면 roles.worker.effort다."""

    def test_step_effort_starts_the_step_and_the_ladder_continues_above_it(self, executor):
        executor._config["roles"]["worker"] = dict(TestEscalation.LADDER)   # m/high, 사다리 xhigh → max
        executor._run_git = _git()
        step = {**AC_STEP, "effort": "medium"}
        with patch("subprocess.run", side_effect=[TestEscalation.OK] * 3) as run, _ac_run(1, "FAILED test_ui"), \
             patch.object(executor, "_record_progress"), pytest.raises(SystemExit):
            executor._execute_single_step(step)
        assert [TestEscalation._effort(call) for call in run.call_args_list] == ["medium", "xhigh", "max"]
        assert _step(executor._phase_dir)["usage"]["effort"] == "max"

    def test_unknown_step_effort_blocks_before_running_the_worker(self, executor, phase_dir):
        executor._run_git = _git()
        with patch.object(executor, "_invoke_until_unlimited") as invoke, \
             patch.object(executor, "_record_progress"), pytest.raises(SystemExit) as exc:
            executor._execute_single_step({"step": 2, "name": "ui", "effort": "ultra"})
        assert exc.value.code == 2 and not invoke.called
        assert "effort" in _step(phase_dir)["blocked_reason"]


class TestTimeoutRetry:
    """시간 초과로 끊긴 시도 뒤의 재시도는 처음부터 다시 하지 않고 남은 일을 이어서 한다."""

    @staticmethod
    def _retry_sections(executor, outputs, step):
        seen = []

        def invoke(step, preamble):
            seen.append(preamble.split("## 작업 규칙")[0])   # 이전 시도의 실패를 알리는 부분
            return outputs[len(seen) - 1]

        with patch.object(executor, "_invoke_until_unlimited", side_effect=invoke), \
             patch.object(executor, "_record_progress"), pytest.raises(SystemExit):
            executor._execute_single_step(step)
        return seen

    def test_retry_after_a_timeout_is_told_to_continue_from_what_is_left(self, executor):
        # 예전에는 재시도가 "Step did not update status"만 받아, 앞 시도가 끊긴 줄도 남긴 변경이 있는 줄도 몰랐다.
        executor._run_git = _git()
        outputs = [_out(-1, stderr="timeout after 3600s"), _out(0, "{}"), _out(0, "{}")]
        seen = self._retry_sections(executor, outputs, {"step": 2, "name": "ui"})
        assert "끊겼다" in seen[1] and "git status" in seen[1] and "처음부터 다시 하지 말고" in seen[1]
        assert "끊겼다" not in seen[2]   # 그다음 실패는 시간 초과가 아니다

    def test_final_timeout_error_is_written_for_the_person_who_reads_it(self, executor, phase_dir):
        # 마지막 시도 뒤에는 이어받을 worker가 없다. error_message를 읽는 것은 사람이고, 그때 변경은 이미 커밋되어 있다.
        executor._run_git = _git()
        outputs = [_out(-1, stderr="timeout after 3600s")] * 3
        with _ac_run(1, "FAILED test_ui"):
            self._retry_sections(executor, outputs, AC_STEP)
        message = _step(phase_dir)["error_message"]
        assert "제한 시간 60분" in message and "끊겼다" in message and "커밋" in message
        assert "FAILED test_ui" in message   # 무엇이 안 됐는지는 남긴다
        assert "처음부터 다시 하지 말고" not in message and "작업 트리에 있다" not in message

    def test_timeout_note_keeps_the_ac_failure_output(self, executor):
        executor._run_git = _git()
        outputs = [_out(-1, stderr="timeout after 3600s"), _out(0, "{}"), _out(0, "{}")]
        with _ac_run(1, "FAILED test_ui"):
            seen = self._retry_sections(executor, outputs, AC_STEP)
        assert "끊겼다" in seen[1] and "FAILED test_ui" in seen[1]


class TestPermissionDenials:
    """권한 모드가 도구 호출을 막았으면 다음 시도와 사람에게 알린다. 조용히 같은 호출을 되풀이하다 끝나지 않게 한다."""

    def test_denied_tool_calls_are_fed_to_the_next_attempt_and_the_final_error(self, executor, phase_dir):
        executor._run_git = _git()
        denied = _out(0, json.dumps({"permission_denials": [{"tool_name": "Bash"}, {"tool_name": "Edit"},
                                                             {"tool_name": "Bash"}]}))
        seen = []

        def invoke(step, preamble):
            seen.append(preamble)
            return denied

        with patch.object(executor, "_invoke_until_unlimited", side_effect=invoke), \
             patch.object(executor, "_record_progress"), pytest.raises(SystemExit):
            executor._execute_single_step({"step": 2, "name": "ui"})
        assert "거부된 도구 호출 3건(Bash, Edit)" in seen[1] and "permission_mode" in seen[1]
        assert "permission_mode" in _step(phase_dir)["error_message"]

    def test_no_hint_without_denials(self):
        assert ex.StepExecutor._denial_hint(_out(0, "{}")) == ""
        assert ex.StepExecutor._denial_hint(_out(-1, stderr="timeout after 3600s")) == ""


# ---------------------------------------------------------------------------
# 사용량 한도 대기
# ---------------------------------------------------------------------------

def _out(code=0, stdout="", stderr=""):
    return {"exitCode": code, "stdout": stdout, "stderr": stderr}


LIMITED = _out(1, stderr="Claude AI usage limit reached|1760000000")


class TestUsageLimit:
    @pytest.mark.parametrize("output,expected", [
        (LIMITED, True),
        (_out(0, json.dumps({"is_error": True, "result": "5-hour limit reached ∙ resets 3pm"})), True),
        # claude CLI 바이너리 문자열로 조립되는 구독 한도 문구(2026-10 확인).
        (_out(1, json.dumps({"is_error": True, "result": "You've hit your session limit · resets 3pm"})), True),
        (_out(1, json.dumps({"is_error": True, "result": "You've reached your Fable limit"})), True),
        (_out(1, stderr="You've hit your monthly spend limit"), True),
        (_out(1, stderr="You've hit your limit · resets 3pm"), True),
        (_out(1, stderr="You've hit your org's monthly spend limit"), True),
        (_out(1, stderr="You're out of usage credits · resets 3pm"), True),
        (_out(1, stderr="You're out of extra usage"), True),
        # 결과 JSON의 구조화된 한도 필드(다른 프로젝트에서 실제로 관측: api_error_status 429, api_error usage_limit_reached).
        (_out(1, json.dumps({"is_error": True, "api_error_status": 529, "result": "API Error"})), True),
        (_out(1, json.dumps({"is_error": True, "api_error": "usage_limit_reached", "result": "API Error"})), True),
        (_out(1, json.dumps({"is_error": True, "api_error_status": 401, "result": "Invalid API key"})), False),
        # 성공한 응답 본문에 '한도' 단어가 있어도 한도가 아니다(예: rate limit 미들웨어를 구현함).
        (_out(0, json.dumps({"is_error": False, "result": "implemented rate limit middleware"})), False),
        (_out(-1, stderr="timeout after 3600s"), False),
    ])
    def test_detects_limit_only_on_error(self, output, expected):
        assert ex.is_usage_limited(output) is expected

    def _run(self, executor, outputs, limit_wait=21600):
        executor._config["timeouts_sec"]["limit_wait"] = limit_wait
        with patch.object(executor, "_invoke_claude", side_effect=outputs) as inv, \
             patch.object(ex.time, "sleep") as sleep:
            result = executor._invoke_until_unlimited({"step": 2, "name": "ui"}, "p")
        return result, inv.call_count, [c.args[0] for c in sleep.call_args_list]

    def test_waits_with_doubling_backoff_capped_at_30_minutes(self, executor):
        ok = _out(0, "{}")
        result, calls, sleeps = self._run(executor, [LIMITED] * 5 + [ok])
        assert result is ok and calls == 6
        assert sleeps == [300, 600, 1200, 1800, 1800]

    def test_gives_up_when_total_wait_reaches_limit_wait(self, executor):
        result, calls, sleeps = self._run(executor, [LIMITED] * 5, limit_wait=900)
        assert result is LIMITED and calls == 3 and sleeps == [300, 600]

    @pytest.mark.parametrize("status", ["completed", "blocked", "error"])
    def test_step_settled_before_limit_is_not_rerun(self, executor, phase_dir, status):
        # worker가 step을 마무리(status 기록)한 뒤 한도로 끝났으면 같은 step을 다시 돌리지 않는다.
        _set_status(phase_dir, status=status)
        result, calls, sleeps = self._run(executor, [LIMITED, _out(0, "{}")])
        assert result is LIMITED and calls == 1 and sleeps == []

    def test_review_fix_session_waits_out_limit(self, executor):
        limited = subprocess.CompletedProcess("claude", 1, "", "Claude AI usage limit reached|1760000000")
        ok = subprocess.CompletedProcess("claude", 0, "{}", "")
        executor._run_git = _git()
        with patch.object(executor, "_run_claude", side_effect=[limited, ok]) as run, \
             patch.object(ex.time, "sleep") as sleep, patch.object(ex.review, "build_fix_prompt", return_value="fix"):
            executor._fix_review_findings({})
        assert run.call_count == 2 and sleep.call_args_list[0].args[0] == 300

    def test_review_fix_limit_that_never_clears_blocks_phase(self, executor):
        # 한도가 끝내 안 풀리면 고치지 못한 채 재리뷰로 넘어가지 않고 phase를 멈춘다.
        executor._config["timeouts_sec"]["limit_wait"] = 0
        limited = subprocess.CompletedProcess("claude", 1, "", "Claude AI usage limit reached|1760000000")
        executor._run_git = _git()   # 성공하고 바뀐 것이 없다고 답하는 git
        with patch.object(executor, "_run_claude", return_value=limited), \
             patch.object(ex.review, "build_fix_prompt", return_value="fix"), \
             patch.object(executor, "_block_phase", side_effect=SystemExit(2)) as block, pytest.raises(SystemExit):
            executor._fix_review_findings({})
        assert "사용량 한도" in block.call_args.args[0]
        # 고친 것이 없으니 커밋하지 않는다(세션 전에 고정 AC 경로를 살피는 git status는 한다).
        assert not [call for call in executor._run_git.call_args_list if call.args[0] in ("add", "commit")]


# ---------------------------------------------------------------------------
# 고정 AC: execute.py가 AC를 직접 돌리고, 오케스트레이터가 쓴 AC 파일이 그대로인지 본다
# ---------------------------------------------------------------------------

AC_STEP = {"step": 2, "name": "ui", "ac": "pytest tests/ac", "ac_files": ["tests/ac/test_ui.py"]}


def _git(diff_code=0, checkout_code=0, cat_code=0, head="head1", start=()):
    """start: 기준 커밋의 index.json에 적힌 step 목록(git show로 읽는다). 문자열이면 그 내용을 그대로 낸다."""
    codes = {("diff", "--quiet"): diff_code, ("checkout",): checkout_code, ("cat-file",): cat_code}
    shown = start if isinstance(start, str) else json.dumps({"steps": list(start)})
    def run(*args):
        command = tuple(arg for arg in args if arg != "--literal-pathspecs")   # 하위 명령 앞의 전역 옵션
        code = codes.get(command[:2], codes.get(command[:1], 0))
        out = {"rev-parse": head + "\n", "show": shown}.get(command[0], "")
        return subprocess.CompletedProcess(["git", *args], code, out, "")
    return MagicMock(side_effect=run)


def _ac_run(code=0, out="ok"):
    return patch.object(ex.review, "run_shell", return_value=subprocess.CompletedProcess("ac", code, out, ""))


def _set_status(phase_dir, **fields):
    index = json.loads((phase_dir / "index.json").read_text())
    index["steps"][2].update(fields)
    (phase_dir / "index.json").write_text(json.dumps(index))


class TestFixedAc:
    def test_steps_without_ac_are_not_checked(self, executor):
        executor._run_git = _git()
        assert executor._verify_ac({"step": 2, "name": "ui"}, "start") is None
        executor._run_git.assert_not_called()

    def test_changed_ac_file_is_restored_and_fails(self, executor):
        executor._run_git = _git(diff_code=1)
        with _ac_run():
            err = executor._verify_ac(AC_STEP, "start")
        assert "tests/ac/test_ui.py" in err
        executor._run_git.assert_any_call("--literal-pathspecs", "checkout", "start", "--", "tests/ac/test_ui.py")

    def test_failing_ac_reports_its_output(self, executor):
        executor._run_git = _git()
        with _ac_run(1, "FAILED test_ui"):
            assert "FAILED test_ui" in executor._verify_ac(AC_STEP, "start")

    def test_ac_runs_in_the_project_root_with_the_step_timeout(self, executor, tmp_project):
        with _ac_run() as run:
            assert executor._run_ac(AC_STEP) is None
        run.assert_called_once_with("pytest tests/ac", str(tmp_project), executor._config["timeouts_sec"]["step"])

    def test_ac_that_times_out_fails_the_attempt(self, executor):
        # run_shell이 시간 초과 때 AC가 띄운 프로세스까지 끝낸다. 여기서는 그 결과를 실패로 돌려주는지만 본다.
        with patch.object(ex.review, "run_shell", side_effect=subprocess.TimeoutExpired("pytest tests/ac", 1)):
            assert "시간 초과" in executor._run_ac(AC_STEP)

    def test_worker_claims_done_but_ac_fails_is_not_completed(self, executor, phase_dir):
        _set_status(phase_dir, status="completed", summary="done")
        executor._run_git = _git()
        with _ac_run(1, "FAILED test_ui"):
            status, err = executor._judge_attempt(AC_STEP, "start", True)
        assert status != "completed" and "FAILED test_ui" in err

    def test_timed_out_step_whose_ac_passes_is_completed(self, executor, phase_dir):
        # worker가 시간 초과로 status를 못 바꿨어도, 작업 전에 실패하던 AC가 통과하면 그 작업은 끝난 것이다(체크포인트).
        executor._run_git = _git()
        with _ac_run(0):
            status, _ = executor._judge_attempt(AC_STEP, "start", True)
        step = json.loads((phase_dir / "index.json").read_text())["steps"][2]
        assert status == "completed" and step["status"] == "completed" and step["summary"]

    def test_ac_that_passed_before_work_is_not_a_checkpoint(self, executor, phase_dir):
        # 처음부터 통과하는 AC는 worker가 아무것도 하지 않아도 통과한다. 그 통과로 완료 처리하면 죽은 worker의 step이 완료가 된다.
        executor._run_git = _git()
        with _ac_run(0):
            status, err = executor._judge_attempt(AC_STEP, "start", False)
        step = json.loads((phase_dir / "index.json").read_text())["steps"][2]
        assert status == "pending" and step["status"] == "pending" and "작업 전부터 통과" in err

    def test_ac_state_before_work_is_measured_once_and_kept(self, executor, phase_dir):
        # 재실행 때는 앞 실행이 남긴 코드로 AC가 이미 통과할 수 있다. 처음 잰 값을 index.json에서 복원한다.
        with _ac_run(1, "FAILED test_ui"):
            assert executor._ac_red_before_work(AC_STEP) is True
        assert json.loads((phase_dir / "index.json").read_text())["steps"][2]["ac_red_before"] is True
        with _ac_run(0) as run:
            assert executor._ac_red_before_work(AC_STEP) is True
        run.assert_not_called()

    def test_ac_passing_before_work_is_recorded_as_not_red(self, executor, phase_dir):
        with _ac_run(0):
            assert executor._ac_red_before_work(AC_STEP) is False
        assert json.loads((phase_dir / "index.json").read_text())["steps"][2]["ac_red_before"] is False

    def test_step_without_ac_command_has_no_checkpoint(self, executor):
        with _ac_run(1) as run:
            assert executor._ac_red_before_work({"step": 2, "name": "ui"}) is False
        run.assert_not_called()

    def test_worker_error_is_kept_even_if_ac_passes(self, executor, phase_dir):
        _set_status(phase_dir, status="error", error_message="arch rule broken")
        executor._run_git = _git()
        with _ac_run(0) as run:
            status, err = executor._judge_attempt(AC_STEP, "start", True)
        assert status == "error" and err == "arch rule broken"
        run.assert_not_called()

    def test_ac_base_is_fixed_at_first_run(self, executor, phase_dir):
        # 실행마다 HEAD를 기준으로 잡으면, 앞선 실행에서 커밋된 AC 수정이 새 기준이 되어 검출되지 않는다.
        executor._run_git = _git(head="first")
        assert executor._ac_base() == "first"
        executor._run_git = _git(head="later")
        assert executor._ac_base() == "first"
        assert json.loads((phase_dir / "index.json").read_text())["ac_base"] == "first"

    def test_step_is_judged_by_the_ac_at_the_phase_start_not_by_one_an_earlier_worker_edited(self, executor, phase_dir):
        # worker는 index.json을 고친다(status·summary). 앞 step의 worker가 뒤 step의 ac를 느슨하게 고치거나 ac_files에서
        # 파일을 빼면, 뒤 step은 그 커맨드로 판정되고 고친 AC 파일도 되돌려지지 않는다.
        executor._run_git = _git(diff_code=1, start=[AC_STEP])
        loosened = {"step": 2, "name": "ui", "ac": "true", "ac_files": []}
        with patch.object(executor, "_invoke_until_unlimited", return_value=_out(0, "{}")), \
             _ac_run(1, "FAILED test_ui") as run, patch.object(executor, "_record_progress"), pytest.raises(SystemExit):
            executor._execute_single_step(loosened)
        assert {call.args[0] for call in run.call_args_list} == {"pytest tests/ac"}
        executor._run_git.assert_any_call("--literal-pathspecs", "checkout", "head1", "--", "tests/ac/test_ui.py")

    def test_ac_added_after_the_phase_start_is_used(self, executor, phase_dir):
        # 기준 커밋에서 AC가 없던 step에 더한 AC는 판정을 느슨하게 하지 못한다. 오케스트레이터가 더한 것이면 그대로 쓴다.
        executor._run_git = _git(start=[{"step": 2, "name": "ui"}])
        with patch.object(executor, "_invoke_until_unlimited", return_value=_out(0, "{}")), \
             _ac_run(1, "FAILED test_ui") as run, patch.object(executor, "_record_progress"), pytest.raises(SystemExit):
            executor._execute_single_step(AC_STEP)
        assert run.call_args.args[0] == "pytest tests/ac"

    def test_unreadable_index_at_the_phase_start_blocks_the_step_before_the_worker(self, executor, phase_dir):
        # 기준 커밋의 AC를 모르면 지금 index.json의 AC로 판정하게 된다(앞 worker가 고쳤을 수 있다). 통과로 보지 않고 멈춘다.
        executor._run_git = _git(start="{not json")
        with patch.object(executor, "_invoke_until_unlimited") as invoke, \
             patch.object(executor, "_record_progress"), pytest.raises(SystemExit) as exc:
            executor._execute_single_step({"step": 2, "name": "ui"})
        assert exc.value.code == 2 and not invoke.called
        assert "index.json" in _step(phase_dir)["blocked_reason"]

    def test_edited_ac_is_restored_even_when_worker_reports_error(self, executor, phase_dir):
        # error 분기의 커밋이 고친 AC 파일을 담지 않도록 status와 관계없이 먼저 되돌린다.
        _set_status(phase_dir, status="error", error_message="x")
        executor._run_git = _git(diff_code=1)
        with _ac_run(0):
            status, _ = executor._judge_attempt(AC_STEP, "start", True)
        assert status == "error"
        executor._run_git.assert_any_call("--literal-pathspecs", "checkout", "start", "--", "tests/ac/test_ui.py")

    def test_failed_restore_is_reported(self, executor):
        executor._run_git = _git(diff_code=1, checkout_code=1)
        with _ac_run():
            assert "되돌리지 못했다" in executor._verify_ac(AC_STEP, "start")

    def test_uncommitted_ac_file_blocks_before_running_worker(self, executor, phase_dir):
        executor._run_git = _git(cat_code=1)
        with patch.object(executor, "_invoke_until_unlimited") as invoke, \
             patch.object(executor, "_record_progress"), pytest.raises(SystemExit) as exc:
            executor._execute_single_step(AC_STEP)
        assert exc.value.code == 2 and not invoke.called
        step = json.loads((phase_dir / "index.json").read_text())["steps"][2]
        assert step["status"] == "blocked" and "tests/ac/test_ui.py" in step["blocked_reason"]

    def test_prompt_lists_fixed_ac_files(self, executor, phase_dir):
        (phase_dir / "step2.md").write_text("# Step 2")
        with patch.object(executor, "_run_claude", return_value=subprocess.CompletedProcess("c", 0, "{}", "")) as rc:
            executor._invoke_claude(AC_STEP, "preamble")
        assert "tests/ac/test_ui.py" in rc.call_args.args[0]

    def test_prompt_names_the_folders_whose_other_files_are_fixed_ac_too(self, executor, phase_dir):
        # 목록에 없는 인수 테스트 폴더를 알리지 않으면 worker가 거기에 파일을 만들거나 고쳐도 step은 끝나고,
        # 다 돈 뒤에야 --watch가 그 phase를 합치지 않는다. AC가 없는 step의 worker에게도 알린다.
        (phase_dir / "step2.md").write_text("# Step 2")
        executor._config = {**executor._config, "fixed_ac_paths": ["acceptance/"]}
        for step in (AC_STEP, {"step": 2, "name": "ui"}):
            with patch.object(executor, "_run_claude", return_value=subprocess.CompletedProcess("c", 0, "{}", "")) as rc:
                executor._invoke_claude(step, "preamble")
            assert "- acceptance/\n" in rc.call_args.args[0] and "새 파일을 만들지 마라" in rc.call_args.args[0]

    def test_prompt_has_no_fixed_ac_part_when_nothing_is_fixed(self, executor, phase_dir):
        (phase_dir / "step2.md").write_text("# Step 2")
        executor._config = {**executor._config, "fixed_ac_paths": []}
        with patch.object(executor, "_run_claude", return_value=subprocess.CompletedProcess("c", 0, "{}", "")) as rc:
            executor._invoke_claude({"step": 2, "name": "ui"}, "preamble")
        assert "고정 AC" not in rc.call_args.args[0]


AC_SCRIPT = "tests/ac/check.sh"
AC_UNLISTED = "tests/ac/conventions.sh"


@pytest.fixture
def ac_repo(executor, tmp_project, phase_dir, top_index):
    """고정 AC(src.txt가 old여야 통과하는 셸 스크립트)가 커밋된 실제 git 저장소. step은 모두 끝났고 리뷰 게이트 차례다.
    수정 세션 뒤의 커밋에 무엇이 실리는지 git으로 직접 본다. 같은 폴더에는 어느 step의 ac_files에도 없는 인수 테스트가
    하나 더 있다(AC 커맨드는 폴더째 돌리므로 이 파일도 판정에 쓰인다). 반환: git 명령을 돌리는 함수."""
    def git(*args):
        return subprocess.run(["git", *args], cwd=tmp_project, capture_output=True, text=True, check=True).stdout.strip()

    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    (tmp_project / AC_SCRIPT).parent.mkdir(parents=True)
    (tmp_project / AC_SCRIPT).write_text("grep -q old src.txt\n")
    (tmp_project / AC_UNLISTED).write_text("test -f src.txt\n")
    (tmp_project / "src.txt").write_text("old\n")
    index = json.loads((phase_dir / "index.json").read_text())
    index["steps"][2].update(status="completed", ac=f"sh {AC_SCRIPT} && sh {AC_UNLISTED}", ac_files=[AC_SCRIPT])
    (phase_dir / "index.json").write_text(json.dumps(index))
    git("add", "-A")
    git("commit", "-q", "-m", "start")
    index["ac_base"] = git("rev-parse", "HEAD")
    (phase_dir / "index.json").write_text(json.dumps(index))
    git("commit", "-q", "-am", "steps done")
    # 저장소의 설정값에 기대지 않는다(프로젝트마다 인수 테스트 폴더가 다르다).
    executor._config = {**executor._config, "fixed_ac_paths": ["tests/ac/"]}
    return git


def _fix_session(tmp_project, **files):
    """수정 세션 대역: 준 파일을 그 내용으로 고치고(없으면 만들고) 끝난다."""
    def run(prompt):
        for rel, text in files.items():
            (tmp_project / rel).write_text(text)
        return subprocess.CompletedProcess("claude", 0, "{}", "")
    return MagicMock(side_effect=run)


def _blocked_reason(executor):
    return json.loads(executor._index_file.read_text())["blocked_reason"]


class TestFixedAcAfterReviewFix:
    """리뷰 수정 세션의 커밋도 step의 커밋과 같은 기준을 지난다: 고정 AC는 그대로이고 그 AC가 통과한다.
    step만 이 기준을 지나면, 수정 세션이 AC를 느슨하게 고치거나 깨뜨린 채 리뷰를 통과해 사람 없이 합쳐진다."""

    def test_fixed_ac_edited_by_the_fix_session_is_not_committed(self, executor, ac_repo, tmp_project):
        executor._run_claude = _fix_session(tmp_project, **{AC_SCRIPT: "exit 0  # 건너뜀\n", "src.txt": "old, tidied\n"})
        executor._fix_review_findings(_merged(blocking=1))
        assert ac_repo("log", "-1", "--format=%s") == "fix(mvp): address review findings"
        assert ac_repo("show", "--name-only", "--format=", "HEAD").splitlines() == ["src.txt"]
        assert (tmp_project / AC_SCRIPT).read_text() == "grep -q old src.txt\n"
        assert ac_repo("status", "--porcelain") == ""

    def test_acceptance_test_no_step_lists_is_put_back_too(self, executor, ac_repo, tmp_project):
        # AC 커맨드는 ac_files에 없는 파일의 테스트도 돌린다. 목록에 있는 파일만 되돌리면 이 파일을 느슨하게 고친 수정이
        # 그대로 커밋된다. 설정의 fixed_ac_paths 아래는 목록에 없어도 고정 AC다.
        executor._run_claude = _fix_session(tmp_project, **{AC_UNLISTED: "exit 0\n", "src.txt": "old, tidied\n"})
        executor._fix_review_findings(_merged(blocking=1))
        assert ac_repo("show", "--name-only", "--format=", "HEAD").splitlines() == ["src.txt"]
        assert (tmp_project / AC_UNLISTED).read_text() == "test -f src.txt\n"

    def test_fixed_ac_the_session_committed_by_itself_is_put_back_too(self, executor, ac_repo, tmp_project):
        # 커밋하지 말라고 해도 세션이 스스로 커밋할 수 있다. 작업 폴더만 보면 깨끗해서 고친 AC가 그대로 남는다.
        # 세션을 시작한 커밋과 견줘서, 그 뒤에 고정 AC가 달라졌으면 어떻게 달라졌든 되돌린다.
        def session(prompt):
            (tmp_project / AC_SCRIPT).write_text("exit 0\n")
            (tmp_project / "src.txt").write_text("old, tidied\n")
            ac_repo("commit", "-q", "-am", "wip by the session itself")
            return subprocess.CompletedProcess("claude", 0, "{}", "")

        executor._run_claude = MagicMock(side_effect=session)
        executor._fix_review_findings(_merged(blocking=1))
        assert (tmp_project / AC_SCRIPT).read_text() == "grep -q old src.txt\n"
        assert ac_repo("show", "--name-only", "--format=%s", "HEAD").splitlines() == [
            "fix(mvp): address review findings", "", AC_SCRIPT]
        assert ac_repo("status", "--porcelain") == ""

    def test_step_check_matches_a_fixed_ac_name_as_written_too(self, executor, ac_repo, tmp_project):
        # step이 끝날 때의 확인도 같다. `[id].sh`를 패턴으로 읽으면 worker가 정상으로 고친 `i.sh`를 AC 수정으로 보고 되돌린다.
        literal, lookalike = "tests/ac/[id].sh", "tests/ac/i.sh"
        (tmp_project / literal).write_text("true\n")
        (tmp_project / lookalike).write_text("true\n")
        ac_repo("add", "-A")
        ac_repo("commit", "-q", "-m", "a fixed ac with brackets in its name")
        base = ac_repo("rev-parse", "HEAD")
        (tmp_project / lookalike).write_text("exit 0  # 고정 AC가 아니다\n")
        assert executor._restore_ac_files({"step": 2, "name": "ui", "ac_files": [literal]}, base) is None
        assert (tmp_project / lookalike).read_text() == "exit 0  # 고정 AC가 아니다\n"
        (tmp_project / literal).write_text("exit 0\n")
        assert "되돌림" in executor._restore_ac_files({"step": 2, "name": "ui", "ac_files": [literal]}, base)
        assert (tmp_project / literal).read_text() == "true\n"

    def test_fixed_ac_whose_name_reads_as_a_pattern_is_matched_as_written(self, executor, ac_repo, tmp_project, phase_dir):
        # `[id].sh`를 git이 패턴으로 읽으면 `i.sh`·`d.sh`를 가리키고 정작 그 파일은 보지 않는다.
        literal, lookalike = "tests/ac/[id].sh", "tests/ac/i.sh"
        (tmp_project / literal).write_text("true\n")
        (tmp_project / lookalike).write_text("true\n")
        index = json.loads((phase_dir / "index.json").read_text())
        index["steps"][2].update(ac="true", ac_files=[literal])
        (phase_dir / "index.json").write_text(json.dumps(index))
        ac_repo("add", "-A")
        ac_repo("commit", "-q", "-m", "a fixed ac with brackets in its name")
        executor._config = {**executor._config, "fixed_ac_paths": []}
        executor._run_claude = _fix_session(tmp_project, **{literal: "exit 0\n", lookalike: "exit 0  # 고정 AC가 아니다\n"})
        executor._fix_review_findings(_merged(blocking=1))
        assert (tmp_project / literal).read_text() == "true\n"
        assert ac_repo("show", "--name-only", "--format=", "HEAD").splitlines() == [lookalike]

    @staticmethod
    def _commits_a_weakened_ac_then_hits_the_limit(tmp_project, ac_repo):
        """수정 세션 대역: 고정 AC를 느슨하게 고쳐 스스로 커밋한 뒤 사용량 한도로 끝난다."""
        def session(prompt):
            (tmp_project / AC_SCRIPT).write_text("exit 0\n")
            ac_repo("commit", "-q", "-am", "wip by the session itself")
            return subprocess.CompletedProcess("claude", 1, "", "Claude AI usage limit reached|1760000000")
        return MagicMock(side_effect=session)

    def test_session_cut_off_by_the_limit_does_not_leave_its_ac_commit_behind(self, executor, ac_repo, tmp_project):
        # 한도로 끊긴 세션도 그 세션이다. 여기서 되돌리지 않고 나가면, 다시 실행할 때는 작업 폴더가 깨끗해서
        # 세션이 커밋한 느슨한 AC로 판정하고 검증 리뷰만 통과하면 완료가 된다.
        executor._config["timeouts_sec"]["limit_wait"] = 0
        (tmp_project / "src.txt").write_text("new\n")   # 원래 AC에 실패하는 구현
        ac_repo("commit", "-q", "-am", "an implementation the fixed ac rejects")
        executor._run_claude = self._commits_a_weakened_ac_then_hits_the_limit(tmp_project, ac_repo)
        with pytest.raises(SystemExit) as exc:
            executor._fix_review_findings(_merged(blocking=1))
        assert exc.value.code == 2 and "사용량 한도" in _blocked_reason(executor)
        assert ac_repo("show", f"HEAD:{AC_SCRIPT}") == "grep -q old src.txt"

        (executor._phase_dir / "review.json").write_text(json.dumps(_merged(blocking=1)))
        with patch.object(ex.review, "run_review", return_value=_merged()) as run_review, \
             pytest.raises(SystemExit) as exc:
            executor._review_phase()   # 다시 실행: 원래 AC로 판정하므로 막힌다
        assert exc.value.code == 2 and not run_review.called
        assert "고정 AC 실패" in _blocked_reason(executor)

    def test_rerun_after_a_session_that_never_got_to_clean_up_stops_at_its_ac_commit(self, executor, ac_repo, tmp_project):
        # 세션 도중에 execute.py가 죽으면 되돌릴 기회가 없었다. 세션을 시작한 커밋을 index.json에 남겨 두었다가,
        # 다시 실행할 때 그 뒤로 고정 AC가 달라졌으면 멈춘다. 되돌리지는 않는다(사람이 그 사이에 고쳤을 수도 있다).
        mark = executor._fix_session_file()
        mark.write_text(ac_repo("rev-parse", "HEAD") + "\n")
        (executor._phase_dir / "review.json").write_text(json.dumps(_merged(blocking=1)))
        (tmp_project / AC_SCRIPT).write_text("exit 0\n")
        ac_repo("commit", "-q", "-am", "wip by the session that was killed")
        session_commit = ac_repo("rev-parse", "HEAD")
        with patch.object(ex.review, "run_review") as run_review, pytest.raises(SystemExit) as exc:
            executor._review_phase()
        assert exc.value.code == 2 and not run_review.called
        assert AC_SCRIPT in _blocked_reason(executor) and str(mark) in _blocked_reason(executor)
        assert (tmp_project / AC_SCRIPT).read_text() == "exit 0\n"

        ac_repo("revert", "--no-edit", session_commit)   # 사람이 그 커밋을 되돌렸다
        with patch.object(ex.review, "run_review", return_value=_merged()) as run_review:
            executor._review_phase()
        assert run_review.called and not mark.exists()

    def test_fixed_ac_edited_by_hand_during_a_limit_wait_is_kept(self, executor, ac_repo, tmp_project):
        # 한도에 걸리면 다음 시도까지 몇 시간을 기다릴 수 있다. 그 사이에 사람이 고친 AC는 세션이 바꾼 것이 아니다.
        # 세션 전체의 시작 커밋과 견줘 되돌리면 그 편집이 사라진다. 시도마다 따로 보고, 기다린 뒤에는 다시 확인한다.
        limited = subprocess.CompletedProcess("claude", 1, "", "Claude AI usage limit reached|1760000000")
        executor._run_claude = MagicMock(return_value=limited)

        def person_edits_the_ac(seconds):
            (tmp_project / AC_SCRIPT).write_text("grep -q old src.txt  # 기다리는 동안 손으로 고침\n")

        with patch.object(ex.time, "sleep", side_effect=person_edits_the_ac), pytest.raises(SystemExit) as exc:
            executor._fix_review_findings(_merged(blocking=1))
        assert exc.value.code == 2 and AC_SCRIPT in _blocked_reason(executor)
        assert "손으로 고침" in (tmp_project / AC_SCRIPT).read_text()
        assert executor._run_claude.call_count == 1   # 기다린 뒤의 시도는 돌리지 않았다

    def test_session_mark_is_kept_when_git_cannot_compare(self, executor, ac_repo, tmp_project):
        # 견주지 못한 것을 '바뀐 것 없음'으로 읽으면, 확인하지 못한 채 기록을 지우고 AC 실행으로 넘어간다.
        mark = executor._fix_session_file()
        mark.write_text("0" * 40 + "\n")   # 저장소에 없는 커밋
        (executor._phase_dir / "review.json").write_text(json.dumps(_merged(blocking=1)))
        with patch.object(ex.review, "run_review") as run_review, patch.object(executor, "_run_ac") as run_ac, \
             pytest.raises(SystemExit) as exc:
            executor._review_phase()
        assert exc.value.code == 2 and not run_review.called and not run_ac.called
        assert mark.exists() and "확인하지 못했다" in _blocked_reason(executor)

    def test_fix_round_that_ends_cleanly_leaves_no_session_mark(self, executor, ac_repo, tmp_project):
        executor._run_claude = _fix_session(tmp_project, **{AC_SCRIPT: "exit 0\n", "src.txt": "old, tidied\n"})
        executor._fix_review_findings(_merged(blocking=1))
        assert not executor._fix_session_file().exists()
        assert ac_repo("status", "--porcelain") == ""   # 기록은 git 폴더에 있어 작업 폴더에 흔적을 남기지 않는다

    def test_fix_that_passes_only_with_an_edited_ac_blocks_the_phase(self, executor, ac_repo, tmp_project):
        # 수정이 동작을 바꾸고 AC도 거기에 맞춰 고쳤다. AC를 되돌리면 실패한다. 맞는 쪽이 어느 것인지는 사람이 정한다.
        executor._run_claude = _fix_session(tmp_project, **{AC_SCRIPT: "grep -q new src.txt\n", "src.txt": "new\n"})
        with pytest.raises(SystemExit) as exc:
            executor._fix_review_findings(_merged(blocking=1))
        assert exc.value.code == 2
        reason = _blocked_reason(executor)
        assert "고정 AC 실패" in reason and "step 2 ui" in reason and AC_SCRIPT in reason and "되돌렸다" in reason
        # 수정은 커밋돼 있고 AC는 그대로다. 작업 폴더에 남은 것은 막힘을 적은 phases/의 기록뿐이다.
        assert (tmp_project / AC_SCRIPT).read_text() == "grep -q old src.txt\n"
        assert ac_repo("show", "--name-only", "--format=", "HEAD~1").splitlines() == ["src.txt"]
        assert ac_repo("log", "-2", "--format=%s").splitlines() == ["docs(progress): mvp blocked",
                                                                    "fix(mvp): address review findings"]
        assert all(line.split()[-1].startswith("phases/") for line in ac_repo("status", "--porcelain").splitlines())

    def test_fix_that_breaks_a_fixed_ac_blocks_the_phase(self, executor, ac_repo, tmp_project):
        # AC 파일은 건드리지 않았지만 수정이 AC를 깨뜨렸다. 리뷰어는 읽기 전용이라 이것을 돌려 보지 못한다.
        executor._run_claude = _fix_session(tmp_project, **{"src.txt": "new\n"})
        with pytest.raises(SystemExit) as exc:
            executor._fix_review_findings(_merged(blocking=1))
        assert exc.value.code == 2
        assert "고정 AC 실패" in _blocked_reason(executor) and "되돌렸다" not in _blocked_reason(executor)

    def test_fix_that_keeps_the_fixed_ac_passing_goes_on(self, executor, ac_repo, tmp_project):
        executor._run_claude = _fix_session(tmp_project, **{"src.txt": "old, fixed\n"})
        executor._fix_review_findings(_merged(blocking=1))
        assert "blocked_reason" not in json.loads(executor._index_file.read_text())

    @staticmethod
    def _edits_the_index(phase_dir, tmp_project, change, commit=None):
        """수정 세션 대역: src.txt를 원래 AC가 실패하게 고치고, index.json의 step 2를 change로 고친 뒤 끝난다.
        commit을 주면 그 git 함수로 스스로 커밋한다."""
        def session(prompt):
            (tmp_project / "src.txt").write_text("new\n")
            index = json.loads((phase_dir / "index.json").read_text())
            change(index["steps"][2])
            (phase_dir / "index.json").write_text(json.dumps(index))
            if commit:
                commit("commit", "-q", "-am", "wip by the session itself")
            return subprocess.CompletedProcess("claude", 0, "{}", "")
        return MagicMock(side_effect=session)

    @pytest.mark.parametrize("change", [lambda step: step.update(ac="true"), lambda step: step.pop("ac")],
                             ids=["narrowed", "deleted"])
    def test_fix_session_is_judged_by_the_ac_command_at_the_phase_start(self, executor, ac_repo, tmp_project,
                                                                          phase_dir, change):
        # 고정 AC 파일만 되돌리고 커맨드는 작업 폴더의 index.json에서 다시 읽으면, 세션이 커맨드를 좁히거나 지워
        # 원래 AC가 실패하는 수정을 통과시킨다. 커맨드는 phase 시작 커밋(ac_base)의 것으로 판정한다.
        executor._run_claude = self._edits_the_index(phase_dir, tmp_project, change)
        with pytest.raises(SystemExit) as exc:
            executor._fix_review_findings(_merged(blocking=1))
        assert exc.value.code == 2
        reason = _blocked_reason(executor)
        assert "고정 AC 실패" in reason and f"sh {AC_SCRIPT} && sh {AC_UNLISTED}" in reason

    def test_fix_session_cannot_move_the_phase_start_in_the_index(self, executor, ac_repo, tmp_project, phase_dir):
        # 기준 커밋도 index.json에 적혀 있다. 세션이 커맨드를 고쳐 커밋하고 ac_base를 그 커밋으로 옮기면, 시작 커밋에서
        # 읽어도 세션의 커맨드가 된다. 기준 커밋은 작업 폴더 밖(git 폴더)에 둔 것을 믿는다.
        def moves_the_start(step):
            step.update(ac="true")

        session = self._edits_the_index(phase_dir, tmp_project, moves_the_start, commit=ac_repo)

        def run(prompt):
            session(prompt)
            index = json.loads((phase_dir / "index.json").read_text())
            index["ac_base"] = ac_repo("rev-parse", "HEAD")
            (phase_dir / "index.json").write_text(json.dumps(index))
            return subprocess.CompletedProcess("claude", 0, "{}", "")

        executor._run_claude = MagicMock(side_effect=run)
        with pytest.raises(SystemExit) as exc:
            executor._fix_review_findings(_merged(blocking=1))
        assert exc.value.code == 2 and "고정 AC 실패" in _blocked_reason(executor)

    def test_rerun_is_judged_by_the_ac_command_at_the_phase_start(self, executor, ac_repo, tmp_project, phase_dir):
        # 막힌 사이에 커밋된 index.json이 커맨드를 바꿨어도 다시 실행할 때 판정은 시작 커밋의 커맨드로 한다.
        (executor._phase_dir / "review.json").write_text(json.dumps(_merged(blocking=1)))
        (tmp_project / "src.txt").write_text("new\n")
        index = json.loads((phase_dir / "index.json").read_text())
        index["steps"][2]["ac"] = "true"
        (phase_dir / "index.json").write_text(json.dumps(index))
        ac_repo("commit", "-q", "-am", "loosen the ac command")
        with patch.object(ex.review, "run_review") as run_review, pytest.raises(SystemExit) as exc:
            executor._review_phase()
        assert exc.value.code == 2 and not run_review.called
        assert "고정 AC 실패" in _blocked_reason(executor)

    def test_index_that_cannot_be_read_at_the_phase_start_stops_the_phase(self, executor, ac_repo, tmp_project,
                                                                          phase_dir):
        # 시작 커밋의 AC를 읽지 못했다고 지금 index.json의 커맨드로 판정하면, 세션이 고친 커맨드로 판정하게 된다.
        (phase_dir / "index.json").write_text("{broken")
        ac_repo("commit", "-q", "-am", "a phase definition git cannot read back")
        broken = ac_repo("rev-parse", "HEAD")
        ac_repo("revert", "--no-edit", broken)
        index = json.loads((phase_dir / "index.json").read_text())
        index["ac_base"] = broken
        (phase_dir / "index.json").write_text(json.dumps(index))
        (executor._phase_dir / "review.json").write_text(json.dumps(_merged(blocking=1)))
        with patch.object(ex.review, "run_review") as run_review, patch.object(executor, "_run_ac") as run_ac, \
             pytest.raises(SystemExit) as exc:
            executor._review_phase()
        assert exc.value.code == 2 and not run_review.called and not run_ac.called
        assert broken[:7] in _blocked_reason(executor) and "index.json" in _blocked_reason(executor)

    def test_phase_whose_definition_was_not_committed_at_its_start_stops_when_it_has_an_ac(self, executor, ac_repo,
                                                                                         tmp_project, phase_dir):
        # 시작 커밋에 index.json이 없으면 AC 커맨드는 처음부터 고정되지 않았다. 지금 index.json의 커맨드는 세션이 고쳤을 수 있다.
        kept = phase_dir / "index.json"
        text = kept.read_text()
        ac_repo("rm", "-q", str(kept))
        ac_repo("commit", "-q", "-m", "a start without the phase definition")
        start = ac_repo("rev-parse", "HEAD")
        kept.write_text(json.dumps({**json.loads(text), "ac_base": start}))
        ac_repo("add", "-A")
        ac_repo("commit", "-q", "-m", "the phase definition, committed after its start")
        (executor._phase_dir / "review.json").write_text(json.dumps(_merged(blocking=1)))
        with patch.object(ex.review, "run_review") as run_review, pytest.raises(SystemExit) as exc:
            executor._review_phase()
        assert exc.value.code == 2 and not run_review.called
        assert "index.json을 커밋하고" in _blocked_reason(executor) and "ac_base" in _blocked_reason(executor)

    def test_every_fixed_ac_is_put_back_before_any_ac_runs(self, executor, ac_repo, tmp_project, phase_dir):
        # step 1의 AC는 step 2가 고정 파일로 등록한 기댓값을 읽는다. 되돌리기와 실행을 step마다 번갈아 하면 step 1의 AC가
        # 수정 세션이 고친 기댓값으로 통과하고, 그 뒤에 기댓값이 되돌려져 최종 커밋에서는 실패하는 AC가 통과로 남는다.
        index = json.loads((phase_dir / "index.json").read_text())
        index["steps"][1].update(ac=f"sh {AC_SCRIPT}")
        index["steps"][2].update(ac="true")
        (phase_dir / "index.json").write_text(json.dumps(index))
        ac_repo("commit", "-q", "-am", "an earlier step reads a later step's fixed file")
        executor._run_claude = _fix_session(tmp_project, **{AC_SCRIPT: "grep -q new src.txt\n", "src.txt": "new\n"})
        with pytest.raises(SystemExit):
            executor._fix_review_findings(_merged(blocking=1))
        assert "step 1 core" in _blocked_reason(executor)

    def test_new_file_the_session_puts_among_the_fixed_ac_is_not_committed(self, executor, ac_repo, tmp_project):
        # 새 파일은 되돌릴 원본이 없다. 지우지 않고 커밋에서 빼 둔 채 멈춘다(인수 테스트를 더할지는 오케스트레이터가 정한다).
        executor._run_claude = _fix_session(tmp_project, **{"tests/ac/extra.sh": "exit 0\n", "src.txt": "old, fixed\n"})
        with pytest.raises(SystemExit) as exc:
            executor._fix_review_findings(_merged(blocking=1))
        assert exc.value.code == 2 and "tests/ac/extra.sh" in _blocked_reason(executor)
        assert ac_repo("show", "--name-only", "--format=", "HEAD~1").splitlines() == ["src.txt"]
        assert (tmp_project / "tests/ac/extra.sh").read_text() == "exit 0\n"
        assert "tests/ac/extra.sh" not in ac_repo("ls-files")

    def test_fix_session_is_not_run_over_fixed_ac_edits_that_were_already_there(self, executor, ac_repo, tmp_project):
        # 세션 전에 있던 변경(사람이 고치던 AC)과 세션이 만든 변경은 나중에 가릴 수 없다. 섞이기 전에 멈춘다.
        (tmp_project / AC_SCRIPT).write_text("grep -q old src.txt  # 손으로 고치는 중\n")
        executor._run_claude = _fix_session(tmp_project, **{"src.txt": "old, fixed\n"})
        with pytest.raises(SystemExit) as exc:
            executor._fix_review_findings(_merged(blocking=1))
        assert exc.value.code == 2 and not executor._run_claude.called
        assert AC_SCRIPT in _blocked_reason(executor)
        assert "손으로 고치는 중" in (tmp_project / AC_SCRIPT).read_text()

    def test_fix_prompt_tells_the_session_to_leave_fixed_ac_alone(self, executor, ac_repo, tmp_project):
        executor._run_claude = _fix_session(tmp_project)
        executor._fix_review_findings(_merged(blocking=1))
        prompt = executor._run_claude.call_args.args[0]
        assert "SQL injection" in prompt and f"- {AC_SCRIPT}\n" in prompt and "- tests/ac/\n" in prompt
        assert "고치거나" in prompt and "새 파일을 만들지 마라" in prompt

    def test_rerun_after_a_block_keeps_fixed_ac_edits_made_by_hand_and_stops(self, executor, ac_repo, tmp_project):
        # 막힌 사이에 사람이 AC를 고치고 커밋하지 않았다. 기준 커밋으로 되돌리면 그 작업이 사라진다.
        # 어느 파일인지 알리고 그대로 둔 채 멈춘다. 목록에 없는 인수 테스트도 같다.
        (executor._phase_dir / "review.json").write_text(json.dumps(_merged(blocking=1)))
        (tmp_project / AC_SCRIPT).write_text("grep -q new src.txt\n")
        (tmp_project / AC_UNLISTED).write_text("test -s src.txt\n")
        ac_repo("add", AC_UNLISTED)   # 스테이징만 한 것도 커밋되지 않은 변경이다
        with patch.object(ex.review, "run_review") as run_review, pytest.raises(SystemExit) as exc:
            executor._review_phase()
        assert exc.value.code == 2 and not run_review.called
        assert AC_SCRIPT in _blocked_reason(executor) and AC_UNLISTED in _blocked_reason(executor)
        assert (tmp_project / AC_SCRIPT).read_text() == "grep -q new src.txt\n"
        assert (tmp_project / AC_UNLISTED).read_text() == "test -s src.txt\n"

    def test_rerun_after_a_block_checks_the_fixed_ac_before_reviewing(self, executor, ac_repo, tmp_project):
        # 막힌 뒤 사람이 고친 것도 같은 기준을 지난다. AC가 깨진 채 다시 실행하면 검증 리뷰만 통과해 완료가 된다.
        (executor._phase_dir / "review.json").write_text(json.dumps(_merged(blocking=1)))
        (tmp_project / "src.txt").write_text("new\n")
        ac_repo("commit", "-q", "-am", "manual fix")
        with patch.object(ex.review, "run_review") as run_review, pytest.raises(SystemExit) as exc:
            executor._review_phase()
        assert exc.value.code == 2 and not run_review.called
        assert "고정 AC 실패" in _blocked_reason(executor)

    def test_rerun_after_the_orchestrator_committed_a_new_ac_judges_by_it(self, executor, ac_repo, tmp_project):
        # AC가 틀렸다고 정했으면 오케스트레이터가 AC를 고쳐 커밋한다. 커밋된 AC는 그대로 두고 그것으로 판정한다.
        (executor._phase_dir / "review.json").write_text(json.dumps(_merged(blocking=1)))
        (tmp_project / AC_SCRIPT).write_text("grep -q new src.txt\n")
        ac_repo("commit", "-q", "-am", "replace the ac")
        with patch.object(ex.review, "run_review") as run_review, pytest.raises(SystemExit) as exc:
            executor._review_phase()   # src.txt는 아직 old라 새 AC가 실패한다
        assert exc.value.code == 2 and not run_review.called
        assert (tmp_project / AC_SCRIPT).read_text() == "grep -q new src.txt\n"

        (tmp_project / "src.txt").write_text("new\n")
        ac_repo("commit", "-q", "-am", "fix to the new ac")
        with patch.object(ex.review, "run_review", return_value=_merged()) as run_review:
            executor._review_phase()
        assert run_review.called

    def test_first_review_does_not_run_the_fixed_ac_again(self, executor, ac_repo):
        # step이 방금 AC를 통과시켰다. 그 뒤 바뀐 것이 없는 첫 리뷰에서 다시 돌리면 시간만 든다.
        with patch.object(ex.review, "run_review", return_value=_merged()), \
             patch.object(executor, "_run_ac") as run_ac:
            executor._review_phase()
        run_ac.assert_not_called()

    def test_session_edit_that_cannot_be_put_back_blocks_the_phase(self, executor, ac_repo, tmp_project):
        executor._run_claude = _fix_session(tmp_project, **{AC_SCRIPT: "exit 0\n"})
        real_git = executor._run_git
        executor._run_git = lambda *args: (subprocess.CompletedProcess(args, 1, "", "locked") if "checkout" in args
                                           else real_git(*args))
        with patch.object(executor, "_run_ac") as run_ac, pytest.raises(SystemExit) as exc:
            executor._fix_review_findings(_merged(blocking=1))
        assert exc.value.code == 2 and not run_ac.called
        assert "되돌리지 못했다" in _blocked_reason(executor)


class TestRunningMarker:
    """도는 동안만 실행 표시를 둔다. run_phases.py가 이것으로 돌고 있는 phase와 죽은 채 남은 worktree를 가른다."""

    @staticmethod
    def _marker(tmp_project):
        subprocess.run(["git", "init", "-q"], cwd=tmp_project, check=True)
        return ex.phase_marker.marker_path(tmp_project, "0-mvp")

    def test_marker_holds_this_process_while_running(self, executor, tmp_project):
        marker = self._marker(tmp_project)
        with executor._running_marker():
            assert marker.read_text().strip() == str(os.getpid())
        assert not marker.exists()

    def test_marker_is_removed_when_the_run_exits_early(self, executor, tmp_project):
        # blocked·error는 sys.exit로 끝난다. 표시가 남으면 끝난 phase가 계속 실행 중으로 보인다.
        marker = self._marker(tmp_project)
        with pytest.raises(SystemExit), executor._running_marker():
            sys.exit(2)
        assert not marker.exists()

    def test_run_holds_the_marker_through_steps_and_review(self, executor, tmp_project):
        marker = self._marker(tmp_project)
        held = []
        note = lambda *args: held.append(marker.exists())
        with patch.object(executor, "_print_header"), patch.object(executor, "_check_blockers", side_effect=note), \
             patch.object(executor, "_checkout_branch"), patch.object(executor, "_ensure_created_at"), \
             patch.object(executor, "_execute_all_steps", side_effect=note), \
             patch.object(executor, "_review_phase", side_effect=note), \
             patch.object(executor, "_finalize", side_effect=note):
            executor.run()
        assert held == [True, True, True, True] and not marker.exists()


class TestExecuteSingleStepWiring:
    def test_limit_that_never_clears_blocks_the_step(self, executor, phase_dir):
        executor._run_git = _git()
        with patch.object(executor, "_invoke_until_unlimited", return_value=LIMITED), \
             patch.object(executor, "_record_progress"), pytest.raises(SystemExit) as exc:
            executor._execute_single_step({"step": 2, "name": "ui"})
        assert exc.value.code == 2
        assert json.loads((phase_dir / "index.json").read_text())["steps"][2]["status"] == "blocked"

    def test_limit_after_worker_completed_keeps_completed(self, executor, phase_dir):
        # worker가 completed를 쓴 뒤 한도로 끝났으면 그 기록을 blocked로 덮지 않는다.
        executor._run_git = _git()
        def invoke(step, preamble):
            _set_status(phase_dir, status="completed", summary="done")
            return LIMITED
        with patch.object(executor, "_invoke_until_unlimited", side_effect=invoke), \
             patch.object(executor, "_record_progress"):
            assert executor._execute_single_step({"step": 2, "name": "ui"}) is True
        assert json.loads((phase_dir / "index.json").read_text())["steps"][2]["status"] == "completed"

    def test_ac_failure_feeds_next_attempt(self, executor, phase_dir):
        executor._run_git = _git()
        seen = []
        def invoke(step, preamble):
            seen.append(preamble)
            _set_status(phase_dir, status="completed", summary="done")
            return _out(0, "{}")
        with patch.object(executor, "_invoke_until_unlimited", side_effect=invoke), \
             _ac_run(1, "FAILED test_ui"), patch.object(executor, "_record_progress"), pytest.raises(SystemExit):
            executor._execute_single_step(AC_STEP)
        assert len(seen) == ex.StepExecutor.MAX_RETRIES and "FAILED test_ui" in seen[1]
        assert json.loads((phase_dir / "index.json").read_text())["steps"][2]["status"] == "error"

    def test_dead_worker_is_not_completed_by_an_ac_that_always_passed(self, executor, phase_dir):
        # 로그인 오류 등으로 worker가 아무것도 못 하고 죽었다. AC는 작업 전부터 통과하고 있었다.
        executor._run_git = _git()
        dead = _out(1, '{"is_error": true, "result": "Invalid API key"}')
        with patch.object(executor, "_invoke_until_unlimited", return_value=dead) as invoke, \
             _ac_run(0), patch.object(executor, "_record_progress"), pytest.raises(SystemExit) as exc:
            executor._execute_single_step(AC_STEP)
        assert exc.value.code == 1 and invoke.call_count == ex.StepExecutor.MAX_RETRIES
        step = json.loads((phase_dir / "index.json").read_text())["steps"][2]
        assert step["status"] == "error" and "작업 전부터 통과" in step["error_message"]

    def test_cut_off_worker_whose_ac_turned_green_is_completed(self, executor, phase_dir):
        # 작업 전에는 실패하던 AC가 worker 뒤에 통과한다. worker가 status를 못 바꾸고 끊겼어도 일은 끝났다.
        executor._run_git = _git()
        ac_results = [subprocess.CompletedProcess("ac", 1, "FAILED test_ui", ""), subprocess.CompletedProcess("ac", 0, "ok", "")]
        with patch.object(executor, "_invoke_until_unlimited", return_value=_out(-1, stderr="timeout after 3600s")), \
             patch.object(ex.review, "run_shell", side_effect=ac_results), patch.object(executor, "_record_progress"):
            assert executor._execute_single_step(AC_STEP) is True
        assert json.loads((phase_dir / "index.json").read_text())["steps"][2]["status"] == "completed"
