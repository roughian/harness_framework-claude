"""review.py 테스트 — 프롬프트, 리뷰어 선택, 병렬 실행, 결과 병합, 검증 리뷰, 상태·캐시."""

import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import review as rv

SLEEPER = "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(float(sys.argv[2]))"
PROCESS_WAIT_SEC = 5.0


def _sleeper_command(pid_file, in_background: bool = False, seconds: int = 60) -> str:
    """자기 pid를 pid_file에 적고 오래 자는 프로세스를 셸의 자식으로 띄우는 명령.
    뒤에 `; true`를 붙여 셸이 exec로 자신을 바꾸지 못하게 한다(실제 리뷰어도 sh의 자식으로 돈다).
    in_background면 `&`로 띄워 셸은 바로 끝나고 자식만 출력 파이프를 쥔 채 남는다(`npm start & …` 같은 AC)."""
    sleeper = f"{shlex.quote(sys.executable)} -c {shlex.quote(SLEEPER)} {shlex.quote(str(pid_file))} {seconds}"
    return f"{sleeper} & true" if in_background else f"{sleeper}; true"


def _wait_for_file(path) -> str:
    """다른 프로세스가 그 파일에 내용을 쓸 때까지 기다렸다가 내용을 돌려준다."""
    deadline = time.monotonic() + PROCESS_WAIT_SEC
    while time.monotonic() < deadline and not (path.exists() and path.read_text()):
        time.sleep(0.05)
    return path.read_text()


def _end_group(pid: int) -> None:
    """테스트가 띄운 프로세스 그룹을 뒤처리로 끝낸다(이미 끝났으면 아무 일도 하지 않는다)."""
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _started_pid(pid_file) -> int:
    deadline = time.monotonic() + PROCESS_WAIT_SEC
    while time.monotonic() < deadline and not (pid_file.exists() and pid_file.read_text()):
        time.sleep(0.05)
    return int(pid_file.read_text())


def _is_gone(pid: int) -> bool:
    deadline = time.monotonic() + PROCESS_WAIT_SEC
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False

REAL_REVIEW_LESSONS = rv.review_lessons  # autouse가 막아 두므로 TestReviewLessons가 원본을 쓴다
REAL_BASE_RUBRIC = rv.base_rubric  # autouse가 막아 두므로 TestBaseRubric이 원본을 쓴다
REAL_RESOLVE_COMMIT = rv.resolve_commit  # autouse가 고정값으로 바꿔 두므로 실제 저장소로 보는 테스트가 원본을 쓴다
REAL_MERGE_BASE, REAL_COMMIT_SUBJECTS, REAL_CHANGED_LINES = rv.merge_base, rv.commit_subjects, rv.changed_lines
REAL_PASSED_FILE, REAL_RESULTS_DIR = rv.PASSED_FILE, rv.RESULTS_DIR  # autouse가 임시 폴더로 바꾸기 전의 실제 위치


def _finding(file="src/a.ts", start=10, end=12, priority=1, pre_existing=False, title="bug",
             confirmed=True, repro="npm test -- a", body="desc"):
    return {
        "title": title, "body": body, "priority": priority, "confidence": 0.8,
        "file": file, "line_start": start, "line_end": end, "pre_existing": pre_existing,
        "repro": repro, "confirmed": confirmed,
    }


def _result(findings=None, score=10, verdict="patch is correct"):
    return {
        "findings": findings or [],
        "risk": {"score": score, "axes": {"security": 0, "scope": score, "breaking": 0, "tests": 0, "migration": 0}},
        "verdict": verdict,
        "summary": "ok",
    }


CLAUDE_REVIEWER = {"name": "claude", "cli": "claude", "model": "claude-opus-5-5", "effort": "max"}
CODEX_REVIEWER = {"name": "codex", "cli": "codex", "model": "", "effort": "max"}
HEAD_SHA = "f" * 40


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    """상태·캐시 파일은 임시 폴더로, git 조회는 고정값으로."""
    monkeypatch.setattr(rv, "REVIEW_DIR", tmp_path / "review-dir")
    monkeypatch.setattr(rv, "STATUS_FILE", tmp_path / "review-dir" / "status.json")
    monkeypatch.setattr(rv, "PASSED_FILE", tmp_path / "review-dir" / "passed")
    monkeypatch.setattr(rv, "RESULTS_DIR", tmp_path / "review-dir" / "results")
    monkeypatch.setattr(rv, "resolve_commit", lambda ref: HEAD_SHA)
    monkeypatch.setattr(rv, "is_worktree_clean", lambda: True)
    # 가짜 커밋끼리는 실제 git에 물을 수 없다. 같은 커밋만 서로의 조상이다(기준과 대상이 모두 HEAD_SHA로 풀린다).
    monkeypatch.setattr(rv, "is_ancestor", lambda ancestor, descendant: ancestor == descendant)
    monkeypatch.setattr(rv, "changed_lines", lambda diff_range: {"src/big.ts": 500})
    monkeypatch.setattr(rv, "merge_base", lambda a, b: "b" * 40)
    monkeypatch.setattr(rv, "commit_subjects", lambda base, head: [])
    monkeypatch.setattr(rv, "LESSONS_FILE", tmp_path / "LESSONS.md")
    monkeypatch.setattr(rv, "review_lessons", lambda base, head: [])
    monkeypatch.setattr(rv, "base_rubric", lambda base: None)


# ---------------------------------------------------------------------------
# risk_level
# ---------------------------------------------------------------------------

class TestRiskLevel:
    @pytest.mark.parametrize("score,level", [
        (0, "low"), (15, "low"), (16, "medium"), (35, "medium"),
        (36, "high"), (60, "high"), (61, "critical"), (100, "critical"),
    ])
    def test_boundaries(self, score, level):
        assert rv.risk_level(score) == level


# ---------------------------------------------------------------------------
# build_prompt
# ---------------------------------------------------------------------------

class TestBuildPrompt:
    def test_includes_base_diff_command(self):
        assert "git diff main" in rv.build_prompt("main")

    @pytest.mark.parametrize("doc", ["REVIEW.md", "CLAUDE.md", "docs/LESSONS.md", "docs/ARCHITECTURE.md", "docs/ADR.md"])
    def test_points_to_rule_docs(self, doc):
        assert doc in rv.build_prompt("main")

    def test_frames_reviewer_as_other_engineer(self):
        assert "다른 엔지니어" in rv.build_prompt("main")

    def test_asks_for_repro_and_confirmation(self):
        prompt = rv.build_prompt("main")
        assert "repro" in prompt and "confirmed" in prompt

    def test_head_reviews_range(self):
        assert "git diff abc...def" in rv.build_prompt("abc", head="def")

    def test_head_reads_files_from_snapshot_not_worktree(self):
        assert "git show def:<경로>" in rv.build_prompt("abc", head="def")
        assert "git show" not in rv.build_prompt("main").split("확인하라.")[1].split("\n")[0]

    def test_states_intent_from_commit_subjects(self):
        prompt = rv.build_prompt("main", intent=["feat: add retry", "fix: keep timeout"])
        assert "## 이 변경의 의도" in prompt and "- feat: add retry" in prompt

    def test_omits_intent_without_commits(self):
        assert "## 이 변경의 의도" not in rv.build_prompt("main")

    def test_injects_relevant_lessons(self):
        prompt = rv.build_prompt("main", lessons=["- [2026-10-10] 훅 규칙 [키: scripts/hooks]"])
        assert "## 이 변경과 관련된 LESSONS" in prompt and "훅 규칙" in prompt
        assert "grep" not in prompt

    def test_run_review_passes_intent_and_lessons(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rv, "review_lessons", lambda base, head: ["- [2026-10-10] 큰 파일 규칙 [키: src/big]"])
        monkeypatch.setattr(rv, "commit_subjects", lambda base, head: ["feat: big change"])
        seen = {}
        def fake_run(reviewers, prompt, timeout, work_dir):
            seen["prompt"] = prompt
            return {"codex": _result()}, {}, {}
        monkeypatch.setattr(rv, "_run_reviewers", fake_run)
        config = {"roles": {"reviewers": [CODEX_REVIEWER]}, "timeouts_sec": {"step": 1, "review": 1}}
        rv.run_review("main", tmp_path / "out.json", config=config, head=HEAD_SHA)
        assert "feat: big change" in seen["prompt"] and "큰 파일 규칙" in seen["prompt"]

    def test_rubric_from_the_base_commit_is_embedded(self):
        prompt = rv.build_prompt("main", rubric="# REVIEW\n- 기준 규칙 A\n")
        assert "## 리뷰 기준" in prompt and "기준 규칙 A" in prompt
        # 작업 트리의 REVIEW.md는 리뷰 대상이 고쳤을 수 있다. 기준으로 읽으라고 시키지 않는다.
        assert "REVIEW.md(리뷰 기준" not in prompt and "기준으로 삼지 마라" in prompt

    def test_verify_prompt_embeds_the_rubric_too(self):
        previous = {"base": "main", "head": "a" * 40,
                    **rv.merge({"codex": _result([_finding(priority=1)])}, failed={})}
        prompt = rv.build_verify_prompt(previous, rubric="# REVIEW\n- 기준 규칙 A\n")
        assert "기준 규칙 A" in prompt and "REVIEW.md(특히" not in prompt
        assert "REVIEW.md(특히" in rv.build_verify_prompt(previous)


class TestBaseRubric:
    """리뷰 기준은 리뷰 대상 변경이 아니라 기준 커밋의 REVIEW.md다. 변경이 자기를 판정하는 기준을 고칠 수 없게 한다."""

    @pytest.fixture
    def repo(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rv, "base_rubric", REAL_BASE_RUBRIC)
        monkeypatch.setattr(rv, "ROOT", tmp_path)
        run = lambda *a: subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True)
        run("init", "-q")
        (tmp_path / "REVIEW.md").write_text("# REVIEW\n- 신규 P0는 막는다\n")
        run("add", "REVIEW.md")
        run("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "base")
        return tmp_path

    def test_reads_the_base_commit_not_the_work_tree(self, repo):
        (repo / "REVIEW.md").write_text("# REVIEW\n- 아무것도 막지 않는다\n")
        assert rv.base_rubric("HEAD") == "# REVIEW\n- 신규 P0는 막는다\n"

    def test_base_without_the_file_has_no_rubric(self, repo):
        subprocess.run(["git", "rm", "-q", "REVIEW.md"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "drop"],
                       cwd=repo, check=True, capture_output=True)
        assert rv.base_rubric("HEAD") is None

    def test_verify_review_reads_the_first_reviews_base_after_the_branch_moved(self, repo, monkeypatch):
        # 첫 리뷰 뒤에 기준 브랜치가 움직여 REVIEW.md가 바뀌었다. 검증 리뷰가 브랜치 이름으로 다시 읽으면
        # 같은 변경을 첫 리뷰와 다른 기준으로 판정한다.
        monkeypatch.setattr(rv, "resolve_commit", REAL_RESOLVE_COMMIT)
        git = lambda *a: subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a], cwd=repo,
                                        check=True, capture_output=True, text=True).stdout.strip()
        branch, first_base = git("symbolic-ref", "--short", "HEAD"), git("rev-parse", "HEAD")
        (repo / "REVIEW.md").write_text("# REVIEW\n- 아무것도 막지 않는다\n")
        git("commit", "-q", "-am", "loosen")
        seen = {}

        def fake_run(reviewers, prompt, timeout, work_dir):
            seen["prompt"] = prompt
            return {"codex": {**_result(), "resolved": []}}, {}, {}

        monkeypatch.setattr(rv, "_run_reviewers", fake_run)
        config = {"roles": {"reviewers": [CODEX_REVIEWER]}, "timeouts_sec": {"step": 1, "review": 1}}
        previous = {"base": branch, "base_commit": first_base, "head": first_base,
                    **rv.merge({"codex": _result([_finding(priority=1)])}, failed={})}
        rv.run_review(branch, repo / "out.json", config=config, head=git("rev-parse", "HEAD"), previous=previous)
        assert "신규 P0는 막는다" in seen["prompt"] and "아무것도 막지 않는다" not in seen["prompt"]

    @pytest.mark.parametrize("previous", [None, "blocked"])
    def test_run_review_gives_reviewers_the_base_rubric(self, tmp_path, monkeypatch, previous):
        monkeypatch.setattr(rv, "resolve_commit", lambda ref: {"main": "1" * 40, "1" * 40: "1" * 40}.get(ref, HEAD_SHA))
        monkeypatch.setattr(rv, "base_rubric", lambda base: f"# REVIEW at {base}\n- 기준 규칙 A\n")
        seen = {}

        def fake_run(reviewers, prompt, timeout, work_dir):
            seen["prompt"] = prompt
            return {"codex": {**_result(), "resolved": []}}, {}, {}

        monkeypatch.setattr(rv, "_run_reviewers", fake_run)
        config = {"roles": {"reviewers": [CODEX_REVIEWER]}, "timeouts_sec": {"step": 1, "review": 1}}
        if previous:
            previous = {"base": "main", "base_commit": "1" * 40, "head": "a" * 40,
                        **rv.merge({"codex": _result([_finding(priority=1)])}, failed={})}
        rv.run_review("main", tmp_path / "out.json", config=config, head=HEAD_SHA, previous=previous)
        assert f"# REVIEW at {'1' * 40}" in seen["prompt"] and "기준 규칙 A" in seen["prompt"]


# ---------------------------------------------------------------------------
# relevant_lessons
# ---------------------------------------------------------------------------

class TestRelevantLessons:
    LINES = ("# LESSONS\n<!-- - [YYYY-MM-DD] 예시 [키: scripts] -->\n"
             "- [2026-10-10] 훅 규칙 [키: scripts/hooks, .claude/settings]\n"
             "- [2026-10-12] gh 규칙 [키: gh api]\n"
             "- [2026-10-13] 키 없는 규칙\n")

    def _lessons(self, tmp_path, texts):
        path = tmp_path / "LESSONS.md"
        path.write_text(self.LINES)
        return rv.relevant_lessons(texts, path)

    def test_returns_lines_whose_key_appears(self, tmp_path):
        assert self._lessons(tmp_path, ["scripts/hooks/guard.sh"]) == [
            "- [2026-10-10] 훅 규칙 [키: scripts/hooks, .claude/settings]"]

    def test_any_key_in_any_text_matches(self, tmp_path):
        found = self._lessons(tmp_path, ["src/a.py", "`gh api --paginate`를 쓴다"])
        assert found == ["- [2026-10-12] gh 규칙 [키: gh api]"]

    def test_unrelated_and_keyless_lines_are_skipped(self, tmp_path):
        assert self._lessons(tmp_path, ["src/app.ts 키 없는 규칙"]) == []

    def test_missing_file_is_empty(self, tmp_path):
        assert rv.relevant_lessons(["scripts/hooks/x"], tmp_path / "none.md") == []


class TestReviewLessons:
    WORKTREE = "- [2026-10-10] 작업 트리 규칙 [키: scripts/hooks]\n"
    AT_HEAD = "- [2026-10-10] 커밋 규칙 [키: scripts/hooks]\n- [2026-10-12] gh 규칙 [키: gh api]\n"

    @pytest.fixture
    def fake_git(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rv, "review_lessons", REAL_REVIEW_LESSONS)
        (tmp_path / "LESSONS.md").write_text(self.WORKTREE + "- [2026-10-12] gh 규칙 [키: gh api]\n")
        outputs = {"show": self.AT_HEAD, "diff": "+++ b/scripts/hooks/x.sh\n+echo hi\n", "ls-files": ""}
        monkeypatch.setattr(rv, "_git", lambda *args: outputs[args[0]])
        return outputs

    def test_commit_review_reads_lessons_at_head(self, fake_git):
        assert rv.review_lessons("main", "def") == ["- [2026-10-10] 커밋 규칙 [키: scripts/hooks]"]

    def test_word_key_matches_diff_content(self, fake_git):
        fake_git["diff"] = "+++ b/src/a.py\n+run(['gh api', '--paginate'])\n"
        assert rv.review_lessons("main", "def") == ["- [2026-10-12] gh 규칙 [키: gh api]"]

    def test_worktree_review_matches_untracked_new_files(self, fake_git):
        fake_git["diff"] = ""
        fake_git["ls-files"] = "scripts/hooks/new.sh\n"
        assert rv.review_lessons("main", None) == ["- [2026-10-10] 작업 트리 규칙 [키: scripts/hooks]"]


# ---------------------------------------------------------------------------
# reviewer_command
# ---------------------------------------------------------------------------

class TestReviewerCommand:
    def test_claude_is_read_only_and_structured(self, tmp_path):
        cmd = rv.reviewer_command(CLAUDE_REVIEWER, tmp_path / "p.md", tmp_path / "r.json")
        assert cmd.startswith("claude -p")
        assert "--model claude-opus-5-5" in cmd and "--effort max" in cmd
        assert "--json-schema" in cmd
        assert "--allowedTools" in cmd
        assert "dangerously" not in cmd

    def test_claude_denies_tools_outside_allow_list(self, tmp_path):
        # 사용자 설정이 auto 모드면 --allowedTools 밖의 명령(pytest, rm)도 승인된다. 쓰기 도구는 아예 빼고 나머지는 거부한다.
        cmd = rv.reviewer_command(CLAUDE_REVIEWER, tmp_path / "p.md", tmp_path / "r.json")
        assert "--permission-mode dontAsk" in cmd
        assert "--tools Read,Grep,Glob,Bash" in cmd

    def test_claude_gets_no_mcp_tools(self, tmp_path):
        # --tools는 MCP 도구를 빼지 않는다. 사용자의 개인 MCP 서버(쓰기 도구 포함)가 읽기 전용 리뷰어에 붙었다.
        cmd = rv.reviewer_command(CLAUDE_REVIEWER, tmp_path / "p.md", tmp_path / "r.json")
        assert "--strict-mcp-config" in cmd
        assert "--disallowedTools 'mcp__*'" in cmd

    def test_claude_prompt_comes_from_stdin_after_the_multi_value_options(self, tmp_path):
        # --allowedTools·--disallowedTools는 값을 여러 개 받는다. 그 뒤에 프롬프트를 인자로 두면 도구 이름으로 읽힌다.
        cmd = rv.reviewer_command(CLAUDE_REVIEWER, tmp_path / "p.md", tmp_path / "r.json")
        assert cmd.endswith(f"< {tmp_path / 'p.md'} > {tmp_path / 'r.json'}")

    def test_tool_names_come_from_allow_list(self):
        # --tools와 --allowedTools가 따로 적히면 한쪽만 고쳐 어긋난다. 허용 목록에서 이름만 뽑는다.
        assert rv.tool_names("Read,Bash(git diff:*),Bash(git log:*),Grep") == "Read,Bash,Grep"

    def test_codex_uses_read_only_sandbox_and_schema(self, tmp_path):
        cmd = rv.reviewer_command(CODEX_REVIEWER, tmp_path / "p.md", tmp_path / "r.json")
        assert cmd.startswith("codex exec")
        assert "--sandbox read-only" in cmd
        assert "--output-schema" in cmd
        assert "-o" in cmd
        assert "model_reasoning_effort" in cmd


# ---------------------------------------------------------------------------
# parse_raw / validate
# ---------------------------------------------------------------------------

class TestParseRaw:
    def test_claude_structured_output(self):
        envelope = {"type": "result", "structured_output": _result()}
        assert rv.parse_raw("claude", json.dumps(envelope))["verdict"] == "patch is correct"

    def test_claude_result_text_fallback(self):
        envelope = {"type": "result", "result": "```json\n" + json.dumps(_result()) + "\n```"}
        assert rv.parse_raw("claude", json.dumps(envelope))["summary"] == "ok"

    def test_codex_plain_json(self):
        assert rv.parse_raw("codex", json.dumps(_result()))["summary"] == "ok"

    def test_missing_key_raises(self):
        bad = _result()
        del bad["risk"]
        with pytest.raises(ValueError, match="risk"):
            rv.parse_raw("codex", json.dumps(bad))

    @pytest.mark.parametrize("key", ["repro", "confirmed"])
    def test_missing_new_finding_key_raises(self, key):
        finding = _finding()
        del finding[key]
        with pytest.raises(ValueError, match=key):
            rv.parse_raw("codex", json.dumps(_result([finding])))

    def test_invalid_priority_raises(self):
        with pytest.raises(ValueError, match="priority"):
            rv.parse_raw("codex", json.dumps(_result([_finding(priority=7)])))


# ---------------------------------------------------------------------------
# merge
# ---------------------------------------------------------------------------

class TestMerge:
    def test_overlapping_findings_merged_with_found_by(self):
        merged = rv.merge({
            "claude": _result([_finding(start=10, end=12, priority=2)]),
            "codex": _result([_finding(start=11, end=15, priority=1)]),
        }, failed={})
        assert len(merged["findings"]) == 1
        f = merged["findings"][0]
        assert f["found_by"] == ["claude", "codex"]
        assert f["priority"] == 1

    def test_different_files_not_merged(self):
        merged = rv.merge({
            "claude": _result([_finding(file="a.ts")]),
            "codex": _result([_finding(file="b.ts")]),
        }, failed={})
        assert len(merged["findings"]) == 2

    def test_findings_from_the_same_reviewer_are_never_merged(self):
        # 한 리뷰어가 따로 적은 지적은 서로 다른 문제다. 합치면 뒤의 지적이 수정·검증 프롬프트에서 사라진다.
        merged = rv.merge({"claude": _result([
            _finding(start=40, end=60, title="null check missing"),
            _finding(start=55, end=70, title="rollback missing"),
        ])}, failed={})
        assert sorted(f["title"] for f in merged["findings"]) == ["null check missing", "rollback missing"]
        assert merged["blocking"] == 2
        assert "rollback missing" in rv.build_fix_prompt(merged, project="P")
        assert "rollback missing" in rv.build_verify_prompt({**merged, "head": HEAD_SHA})

    def test_second_finding_of_a_reviewer_stays_separate_from_a_merged_one(self):
        merged = rv.merge({
            "claude": _result([_finding(start=40, end=60, title="broad")]),
            "codex": _result([_finding(start=45, end=50, title="first"), _finding(start=55, end=58, title="second")]),
        }, failed={})
        assert len(merged["findings"]) == 2
        assert sorted(f["found_by"] for f in merged["findings"]) == [["claude", "codex"], ["codex"]]

    def test_wide_finding_does_not_absorb_specific_findings(self):
        # 파일 전체를 가리킨 구조 지적(P2)이 같은 파일의 좁은 P1들을 삼키면 그 P1의 내용이 수정 프롬프트에서 사라진다.
        merged = rv.merge({
            "claude": _result([_finding(file="m.py", start=1, end=1629, priority=2, title="file too large")]),
            "codex": _result([_finding(file="m.py", start=900, end=905, priority=1, title="stderr secrets"),
                              _finding(file="m.py", start=1200, end=1210, priority=1, title="root identity")]),
        }, failed={})
        assert sorted(f["title"] for f in merged["findings"]) == ["file too large", "root identity", "stderr secrets"]
        assert {f["title"]: f["priority"] for f in merged["findings"]}["file too large"] == 2
        prompt = rv.build_fix_prompt(merged, project="P")
        assert "stderr secrets" in prompt and "root identity" in prompt

    def test_wide_nit_does_not_rename_a_narrow_p0(self):
        # 넓은 P3와 그 안의 P0를 합치면 "P0 함수가 너무 길다"가 되어 수정 세션이 진짜 문제를 보지 못한다.
        merged = rv.merge({
            "claude": _result([_finding(start=10, end=200, priority=3, title="function too long")]),
            "codex": _result([_finding(start=120, end=120, priority=0, title="sql injection")]),
        }, failed={})
        assert [(f["priority"], f["title"]) for f in merged["findings"]] == [(0, "sql injection"), (3, "function too long")]
        prompt = rv.build_fix_prompt(merged, project="P")
        assert "sql injection" in prompt and "function too long" not in prompt

    def test_merged_different_findings_keep_both_texts(self):
        claude = _finding(start=10, end=12, priority=2, title="fd leak")
        codex = {**_finding(start=11, end=15, priority=1, title="stderr secrets"), "body": "stderr body"}
        merged = rv.merge({"claude": _result([claude]), "codex": _result([codex])}, failed={})
        assert len(merged["findings"]) == 1
        f = merged["findings"][0]
        # 더 심각한 지적이 제목과 위치가 된다(합친 등급과 제목·줄이 어긋나지 않게).
        assert (f["priority"], f["title"], f["line_start"], f["line_end"]) == (1, "stderr secrets", 11, 15)
        assert "stderr body" in f["body"] and "fd leak" in f["body"]
        prompt = rv.build_fix_prompt(merged, project="P")
        assert "stderr secrets" in prompt and "fd leak" in prompt

    def test_same_wide_finding_from_two_reviewers_is_merged_and_agreed(self):
        # 넓은 지적끼리는 합쳐야 두 리뷰어의 동의(agreed_by)가 모여 미확인 P1도 차단된다.
        merged = rv.merge({
            "claude": _result([_finding(file="m.py", start=100, end=160, confirmed=False, title="race in run()")]),
            "codex": _result([_finding(file="m.py", start=101, end=158, confirmed=False, title="run() race")]),
        }, failed={})
        assert len(merged["findings"]) == 1
        assert merged["findings"][0]["agreed_by"] == ["claude", "codex"]
        assert merged["blocking"] == 1

    @pytest.mark.parametrize("wide,narrow", [
        # 서로 다른 문제다. 자리만 겹친다.
        ({"title": "lost write under load", "repro": "write from two workers"},
         {"title": "wrong retry count", "repro": "fail once and count the retries"}),
        # 같은 문제를 한 리뷰어는 함수 범위로, 다른 리뷰어는 핵심 줄로 적었다. 글만으로는 위와 가릴 수 없어 같게 다룬다.
        ({"title": "race in run()", "repro": "run two at once"}, {"title": "lock missing", "repro": "run two at once"}),
    ])
    def test_wide_and_narrow_reports_do_not_count_as_each_others_agreement(self, wide, narrow):
        """넓은 지적(함수·파일 전체)과 그 안의 좁은 지적은 겹쳐도 서로의 동의로 세지 않는다. 넓은 범위는 많은 코드를 덮어서
        그 안의 좁은 지적과 같은 문제라는 근거가 되지 못한다. 동의로 세면 '확인하지 못한 P1은 리뷰어 한 명으로는 막지 않는다'는
        규칙이 자리가 겹친다는 것만으로 풀린다. 대가: 같은 문제를 범위만 다르게 적은 미확인 P1 둘은 막히지 않는다
        (한쪽이라도 확인하면 그 지적이 막는다)."""
        merged = rv.merge({
            "claude": _result([_finding(file="m.py", start=1, end=110, confirmed=False, **wide)]),
            "codex": _result([_finding(file="m.py", start=35, end=35, confirmed=False, **narrow)]),
        }, failed={})
        assert len(merged["findings"]) == 2
        assert sorted(f["agreed_by"] for f in merged["findings"]) == [["claude"], ["codex"]]
        assert merged["blocking"] == 0

    def test_wide_and_narrow_reports_that_say_the_same_thing_are_one_finding(self):
        # 범위는 다르게 적었지만 제목과 본문이 같다. 같은 문제라는 근거가 글에 있으므로 한 지적으로 합치고 두 리뷰어의
        # 동의로 센다. 자리만 겹치고 글이 다른 쌍은 여전히 따로다(위 테스트).
        same = {"title": "Lost write under load", "body": "two workers write the same row", "repro": "run two at once"}
        spaced = {**same, "title": "lost  write under load", "body": "two workers  write the same row"}
        merged = rv.merge({
            "claude": _result([_finding(file="m.py", start=1, end=110, confirmed=False, **same)]),
            "codex": _result([_finding(file="m.py", start=35, end=35, confirmed=False, **spaced)]),
        }, failed={})
        assert len(merged["findings"]) == 1
        assert sorted(merged["findings"][0]["agreed_by"]) == ["claude", "codex"]
        assert merged["blocking"] == 1

    def test_wide_and_narrow_reports_with_one_title_but_another_cause_stay_apart(self):
        # 제목만 같은 것은 근거가 못 된다("null check missing" 같은 제목은 다른 문제에도 붙는다). 본문까지 같아야 한다.
        merged = rv.merge({
            "claude": _result([_finding(file="m.py", start=1, end=110, confirmed=False, title="null check missing",
                                        body="the loader returns None for an empty file")]),
            "codex": _result([_finding(file="m.py", start=35, end=35, confirmed=False, title="null check missing",
                                       body="the cache entry can be evicted between the two reads")]),
        }, failed={})
        assert len(merged["findings"]) == 2 and merged["blocking"] == 0

    def test_confirmed_one_of_a_wide_and_narrow_pair_blocks_by_itself(self):
        merged = rv.merge({
            "claude": _result([_finding(file="m.py", start=100, end=160, confirmed=False, title="race in run()")]),
            "codex": _result([_finding(file="m.py", start=130, end=133, confirmed=True, title="lock missing")]),
        }, failed={})
        assert [f["title"] for f in rv.blocking_findings(merged)] == ["lock missing"]

    def test_wide_finding_gathers_no_agreement_from_the_narrow_ones_inside_it(self):
        # 리뷰어 셋이 같은 파일에 미확인 P1을 하나씩 냈다. 넓은 지적 하나가 그 안의 좁은 지적들과 엮여 모두를 막지 않는다.
        merged = rv.merge({
            "claude": _result([_finding(file="n.py", start=1, end=400, confirmed=False, title="wide p1")]),
            "codex": _result([_finding(file="n.py", start=10, end=12, confirmed=False, title="first")]),
            "third": _result([_finding(file="n.py", start=300, end=302, confirmed=False, title="second")]),
        }, failed={})
        assert {f["title"]: f["agreed_by"] for f in merged["findings"]} == {
            "wide p1": ["claude"], "first": ["codex"], "second": ["third"]}
        assert merged["blocking"] == 0

    def test_merged_findings_keep_the_severe_repro_first(self):
        claude = _finding(start=10, end=12, priority=2, title="fd leak", repro="run leak")
        codex = _finding(start=11, end=15, priority=1, title="stderr secrets", repro="run secrets")
        merged = rv.merge({"claude": _result([claude]), "codex": _result([codex])}, failed={})
        repro = merged["findings"][0]["repro"]
        assert repro.index("run secrets") < repro.index("run leak")
        assert "run secrets" in rv.build_fix_prompt(merged, project="P")

    def test_same_text_from_two_reviewers_not_duplicated(self):
        merged = rv.merge({
            "claude": _result([_finding(start=10, end=12)]),
            "codex": _result([_finding(start=11, end=15)]),
        }, failed={})
        f = merged["findings"][0]
        assert f["body"] == "desc" and f["repro"] == "npm test -- a"

    def test_risk_is_max_and_level_recomputed(self):
        merged = rv.merge({"claude": _result(score=12), "codex": _result(score=40)}, failed={})
        assert merged["risk"]["score"] == 40
        assert merged["risk"]["level"] == "high"

    def test_blocking_excludes_pre_existing_and_low_priority(self):
        merged = rv.merge({"claude": _result([
            _finding(file="a", priority=0),
            _finding(file="b", priority=1, pre_existing=True),
            _finding(file="c", priority=2),
        ])}, failed={})
        assert merged["blocking"] == 1

    def test_unconfirmed_p1_is_not_blocking(self):
        merged = rv.merge({"claude": _result([_finding(priority=1, confirmed=False)])}, failed={})
        assert merged["blocking"] == 0
        assert len(merged["findings"]) == 1

    def test_unconfirmed_p0_still_blocks(self):
        # confirmed는 모델이 스스로 매긴다. 읽기 전용이라 확인하지 못한 P0를 통과시키면 안 된다.
        merged = rv.merge({"claude": _result([_finding(priority=0, confirmed=False)])}, failed={})
        assert merged["blocking"] == 1

    def test_unconfirmed_p1_agreed_by_two_reviewers_blocks(self):
        merged = rv.merge({
            "claude": _result([_finding(priority=1, confirmed=False)]),
            "codex": _result([_finding(priority=1, confirmed=False)]),
        }, failed={})
        assert merged["findings"][0]["agreed_by"] == ["claude", "codex"]
        assert merged["blocking"] == 1

    def test_confirmed_by_any_reviewer_wins(self):
        merged = rv.merge({
            "claude": _result([_finding(confirmed=False, repro="")]),
            "codex": _result([_finding(confirmed=True, repro="run x")]),
        }, failed={})
        f = merged["findings"][0]
        assert f["confirmed"] is True and f["repro"] == "run x"
        assert merged["blocking"] == 1

    def test_unconfirmed_higher_priority_not_upgraded_by_confirmed_lower(self):
        merged = rv.merge({
            "claude": _result([_finding(priority=2, confirmed=True)]),
            "codex": _result([_finding(priority=1, confirmed=False)]),
        }, failed={})
        f = merged["findings"][0]
        assert f["priority"] == 1 and f["confirmed"] is False
        assert merged["blocking"] == 0

    def test_confirmed_same_priority_stays_confirmed(self):
        merged = rv.merge({
            "claude": _result([_finding(priority=1, confirmed=False)]),
            "codex": _result([_finding(priority=1, confirmed=True)]),
        }, failed={})
        assert merged["blocking"] == 1

    def test_legacy_finding_without_confirmed_counts_as_confirmed(self):
        legacy = _finding()
        del legacy["confirmed"]
        assert rv.blocking_findings({"findings": [legacy]}) == [legacy]

    def test_summary_marks_unconfirmed(self):
        merged = rv.merge({"claude": _result([_finding(confirmed=False)])}, failed={})
        assert "(미확인)" in rv.format_summary(merged)

    def test_findings_sorted_by_priority(self):
        merged = rv.merge({"claude": _result([_finding(file="a", priority=3), _finding(file="b", priority=0)])}, failed={})
        assert [f["priority"] for f in merged["findings"]] == [0, 3]

    def test_nits_capped(self):
        nits = [_finding(file=f"f{i}", priority=3) for i in range(8)]
        merged = rv.merge({"claude": _result(nits)}, failed={})
        assert len(merged["findings"]) == rv.MAX_NITS

    def test_any_incorrect_verdict_wins(self):
        merged = rv.merge({"claude": _result(), "codex": _result(verdict="patch is incorrect")}, failed={})
        assert merged["verdict"] == "patch is incorrect"

    def test_failed_reviewers_recorded(self):
        merged = rv.merge({"claude": _result()}, failed={"codex": "timeout"})
        assert merged["failed"] == {"codex": "timeout"}
        assert merged["reviewers"] == ["claude"]


# ---------------------------------------------------------------------------
# 실행 모드
# ---------------------------------------------------------------------------

class TestRunShell:
    def test_returns_exit_code_and_output(self, tmp_path):
        r = rv.run_shell("echo out; echo err >&2; exit 4", tmp_path, timeout_sec=10)
        assert (r.returncode, r.stdout, r.stderr) == (4, "out\n", "err\n")

    def test_runs_in_the_given_folder(self, tmp_path):
        r = rv.run_shell("pwd", tmp_path, timeout_sec=10)
        assert Path(r.stdout.strip()).resolve() == tmp_path.resolve()

    def test_timeout_ends_everything_the_command_started(self, tmp_path):
        # subprocess.run의 timeout은 sh만 죽인다. 그 아래에서 돌던 프로세스가 남아 계속 돈다.
        pid_file = tmp_path / "pid"
        with pytest.raises(subprocess.TimeoutExpired):
            rv.run_shell(_sleeper_command(pid_file), tmp_path, timeout_sec=2)
        assert _is_gone(_started_pid(pid_file))

    def test_timeout_ends_background_children_left_by_a_finished_shell(self, tmp_path):
        # 셸(그룹 리더)이 먼저 끝났다고 그룹이 빈 것은 아니다. 백그라운드로 띄운 서버가 포트를 쥔 채 남는다.
        pid_file = tmp_path / "pid"
        with pytest.raises(subprocess.TimeoutExpired):
            rv.run_shell(_sleeper_command(pid_file, in_background=True), tmp_path, timeout_sec=2)
        assert _is_gone(_started_pid(pid_file))

    def test_timeout_stays_a_timeout_when_only_a_daemon_holds_the_output(self, tmp_path):
        # 셸은 끝났고, 그룹을 떠난 데몬(setsid)만 출력 파이프를 쥐고 있다. 그룹에 끝낼 프로세스가 없으면 macOS의
        # killpg는 EPERM을 낸다. 그 오류가 올라오면 '시간 초과'가 traceback으로 바뀌어 실행기가 죽는다.
        daemon = "import os, time; os.setsid(); time.sleep(8)"
        command = f"{shlex.quote(sys.executable)} -c {shlex.quote(daemon)} & true"
        with pytest.raises(subprocess.TimeoutExpired):
            rv.run_shell(command, tmp_path, timeout_sec=2)

    def test_nothing_is_started_once_the_run_was_stopped(self, tmp_path):
        # 기다리던 쪽이 끊긴 뒤에 차례가 온 명령은 띄우지 않는다. 띄우면 끝내 줄 쪽이 없는 프로세스가 된다.
        started = rv.StartedProcesses()
        started.stop()
        with pytest.raises(rv.RunStopped):
            rv.run_shell(f"touch {shlex.quote(str(tmp_path / 'ran'))}", tmp_path, timeout_sec=10, started=started)
        assert not (tmp_path / "ran").exists()


class TestStartedProcesses:
    """띄운 프로세스는 등록부에서 꺼낸 쪽만 끝낸다. 중단하는 쪽과 기다리던 쪽이 같은 그룹을 두 번 끝내지 않게 한다."""

    @pytest.fixture
    def proc(self):
        proc = subprocess.Popen("sleep 30", shell=True, start_new_session=True)
        yield proc
        _end_group(proc.pid)
        proc.wait()

    def test_stop_ends_what_was_registered_and_takes_it_over(self, proc):
        started = rv.StartedProcesses()
        assert started.add(proc)
        started.stop()
        assert _is_gone(proc.pid)
        # 중단하는 쪽이 가져가 끝냈다. 기다리던 쪽은 다시 끝내지 않는다.
        assert not started.discard(proc)

    def test_registering_after_the_stop_is_refused(self, proc):
        # 중단이 먼저면 등록되지 않는다. 띄운 쪽이 자기 프로세스를 끝내야 한다.
        started = rv.StartedProcesses()
        started.stop()
        assert not started.add(proc)

    def test_the_waiter_that_takes_its_process_back_owns_it(self, proc):
        started = rv.StartedProcesses()
        started.add(proc)
        assert started.discard(proc)
        started.stop()
        # 기다리던 쪽이 먼저 꺼내 갔다. 중단하는 쪽은 그 프로세스를 건드리지 않는다.
        assert proc.poll() is None


class TestRunLocal:
    def test_timeout_reported_per_reviewer(self):
        errors = rv.run_local({"claude": "true", "codex": "sleep 30"}, timeout_sec=1)
        assert errors == {"codex": "timeout 1s"}

    def test_failure_reports_exit_code_and_stderr_tail(self):
        assert rv.run_local({"claude": "echo boom >&2; exit 3"}, timeout_sec=10) == {"claude": "exit 3: boom"}

    def test_timeout_ends_the_reviewer_not_only_the_shell(self, tmp_path):
        # 리뷰는 실패로 끝났는데 claude·codex 프로세스가 남으면 사용량은 계속 나간다.
        pid_file = tmp_path / "pid"
        assert rv.run_local({"claude": _sleeper_command(pid_file)}, timeout_sec=2) == {"claude": "timeout 2s"}
        assert _is_gone(_started_pid(pid_file))

    def test_interrupt_ends_the_reviewers_too(self, tmp_path):
        # 리뷰어는 새 프로세스 그룹에서 돌아 터미널의 Ctrl-C를 받지 못한다. 기다리다 끊기면 직접 끝낸다.
        pid_file = tmp_path / "pid"

        def interrupted(future, timeout=None):
            _started_pid(pid_file)
            raise KeyboardInterrupt

        with patch("concurrent.futures.Future.result", interrupted), pytest.raises(KeyboardInterrupt):
            rv.run_local({"claude": _sleeper_command(pid_file)}, timeout_sec=60)
        assert _is_gone(_started_pid(pid_file))

    @pytest.mark.parametrize("signum,in_background", [
        (signal.SIGTERM, False), (signal.SIGHUP, False),
        (signal.SIGTERM, True),  # 셸은 이미 끝나고 자식만 남은 리뷰어도 끝내고, 부모도 기다리지 않고 나간다
    ])
    def test_terminated_review_ends_its_reviewers(self, tmp_path, signum, in_background):
        # 새 세션의 리뷰어는 부모에게 온 종료 신호(작업 중단, 터미널 닫힘)도 받지 못한다. 부모가 나가면서 끝내야 한다.
        pid_file = tmp_path / "pid"
        script = ("import sys; sys.path.insert(0, sys.argv[1]); import review\n"
                  "review.exit_on_termination()\n"
                  "review.run_local({'claude': sys.argv[2]}, timeout_sec=60)\n")
        parent = subprocess.Popen([sys.executable, "-c", script, str(Path(__file__).parent),
                                   _sleeper_command(pid_file, in_background)])
        reviewer = _started_pid(pid_file)
        parent.send_signal(signum)
        assert parent.wait(timeout=PROCESS_WAIT_SEC) == 128 + signum
        assert _is_gone(reviewer)

    def test_termination_while_a_reviewer_is_being_started_ends_it_too(self, tmp_path):
        # 종료 신호는 리뷰어를 띄우는 도중에도 온다. 띄우는 스레드가 프로세스를 넘겨받기 전에 부모가 정리를 끝내면
        # 그 리뷰어는 아무도 끝내지 않는다. 부모는 리뷰어가 끝나거나 제한 시간이 될 때까지 나가지 못하고 사용량도 계속 나간다.
        starting, started = tmp_path / "starting", tmp_path / "started"
        script = ("import subprocess, sys, time; sys.path.insert(0, sys.argv[1]); import review\n"
                  "launch = subprocess.Popen\n"
                  "def slow_launch(*args, **kwargs):\n"
                  "    open(sys.argv[3], 'w').write('1')\n"  # 테스트가 이것을 보고 종료 신호를 보낸다
                  "    time.sleep(1)\n"                       # 그 사이 부모는 신호를 받고 정리를 끝낸다
                  "    proc = launch(*args, **kwargs)\n"
                  "    open(sys.argv[4], 'w').write(str(proc.pid))\n"
                  "    return proc\n"
                  "subprocess.Popen = slow_launch\n"
                  "review.exit_on_termination()\n"
                  "review.run_local({'claude': sys.argv[2]}, timeout_sec=60)\n")
        parent = subprocess.Popen([sys.executable, "-c", script, str(Path(__file__).parent), "sleep 30",
                                   str(starting), str(started)])
        try:
            _wait_for_file(starting)
            parent.send_signal(signal.SIGTERM)
            assert parent.wait(timeout=PROCESS_WAIT_SEC) == 128 + signal.SIGTERM
            assert _is_gone(int(_wait_for_file(started)))
        finally:
            parent.kill()
            parent.wait()
            if started.exists() and started.read_text():
                _end_group(int(started.read_text()))

    def test_interrupt_between_starting_reviewers_ends_the_ones_already_started(self, tmp_path):
        # 리뷰어를 하나씩 띄우는 사이에 끊겨도(Ctrl-C) 이미 띄운 리뷰어를 끝내고 바로 나간다.
        pid_file = tmp_path / "pid"
        submit = rv.ThreadPoolExecutor.submit

        def interrupted_before_the_second(pool, fn, command, *args, **kwargs):
            if command == "second":
                _started_pid(pid_file)  # 첫 리뷰어가 실제로 돌기 시작한 뒤에 끊긴다
                raise KeyboardInterrupt
            return submit(pool, fn, command, *args, **kwargs)

        began = time.monotonic()
        with patch.object(rv.ThreadPoolExecutor, "submit", interrupted_before_the_second), \
                pytest.raises(KeyboardInterrupt):
            rv.run_local({"claude": _sleeper_command(pid_file, seconds=8), "codex": "second"}, timeout_sec=60)
        # 리뷰어가 스스로 끝날 때(8초)까지 기다리지 않는다.
        assert time.monotonic() - began < PROCESS_WAIT_SEC
        assert _is_gone(_started_pid(pid_file))

    def test_reviewers_do_not_inherit_the_effort_env_var(self, tmp_path, monkeypatch):
        # claude는 이 환경 변수를 --effort보다 먼저 본다. 셸에 걸어 둔 값이 리뷰어 설정을 덮으면 안 된다.
        monkeypatch.setenv("CLAUDE_CODE_EFFORT_LEVEL", "max")
        seen = tmp_path / "effort"
        assert rv.run_local({"claude": f'printf %s "${{CLAUDE_CODE_EFFORT_LEVEL:-unset}}" > {seen}'}, timeout_sec=10) == {}
        assert seen.read_text() == "unset"

    def test_reviewers_run_with_the_reviewer_role(self, tmp_path):
        # Stop 훅(stop-verify.sh)은 이 값을 보고 읽기 전용 리뷰어 세션에서는 린트·빌드·테스트를 돌리지 않는다.
        seen = tmp_path / "role"
        assert rv.run_local({"claude": f'printf %s "$HARNESS_ROLE" > {seen}'}, timeout_sec=10) == {}
        assert seen.read_text() == "reviewer"


# ---------------------------------------------------------------------------
# run_review (end-to-end, 실행부 mock)
# ---------------------------------------------------------------------------

class TestRunReview:
    @pytest.fixture
    def config(self):
        return {
            "roles": {"reviewers": [CLAUDE_REVIEWER, CODEX_REVIEWER]},
            "timeouts_sec": {"step": 10, "review": 10},
        }

    def _fake_runner(self, raws):
        def runner(commands, timeout_sec):
            for name, (path, text) in raws.items():
                if text is not None:
                    path.write_text(text)
            return {}
        return runner

    def test_one_reviewer_failing_still_merges(self, tmp_path, config):
        work = tmp_path / ".review"
        raws = {
            "claude": (work / "review-claude.raw.json", json.dumps({"structured_output": _result([_finding(priority=0)])})),
            "codex": (work / "review-codex.raw.json", None),
        }
        out = tmp_path / "review.json"
        with patch.object(rv, "run_local", side_effect=self._fake_runner(raws)):
            merged = rv.run_review("main", out, config=config, work_dir=work)
        assert merged["blocking"] == 1
        assert "codex" in merged["failed"]
        assert json.loads(out.read_text())["blocking"] == 1

    def test_all_failed_raises(self, tmp_path, config):
        work = tmp_path / ".review"
        with patch.object(rv, "run_local", return_value={}):
            with pytest.raises(rv.ReviewError):
                rv.run_review("main", tmp_path / "r.json", config=config, work_dir=work)

    def test_reviewer_filter(self, tmp_path, config):
        work = tmp_path / ".review"
        seen = {}

        def runner(commands, timeout_sec):
            seen.update(commands)
            (work / "review-codex.raw.json").write_text(json.dumps(_result()))
            return {}

        with patch.object(rv, "run_local", side_effect=runner):
            rv.run_review("main", tmp_path / "r.json", config=config, work_dir=work, only=["codex"])
        assert list(seen) == ["codex"]

class TestReviewerUsage:
    """claude 리뷰어의 비용·턴·시간을 결과에 남긴다. effort를 바꿨을 때 리뷰가 얼마나 달라졌는지 재려는 것이다."""

    CONFIG = {"roles": {"reviewers": [CLAUDE_REVIEWER, CODEX_REVIEWER]}, "timeouts_sec": {"step": 1, "review": 1}}

    def test_claude_envelope_usage_is_kept_and_codex_has_none(self, tmp_path):
        work = tmp_path / "w"
        work.mkdir()
        envelope = {"structured_output": _result(), "total_cost_usd": 1.23456, "num_turns": 21, "duration_ms": 95400}
        runner, _ = _writer(work, {"claude": envelope, "codex": _result()})
        with patch.object(rv, "run_local", side_effect=runner):
            merged = rv.run_review("main", tmp_path / "r.json", config=self.CONFIG, work_dir=work)
        assert merged["usage"] == {"claude": {"cost_usd": 1.2346, "turns": 21, "duration_sec": 95}}
        assert "$1.23" in rv.format_summary(merged)

    def test_review_records_how_long_the_reviewers_took(self, tmp_path):
        # 리뷰가 느리다고 느낄 때 볼 숫자. 리뷰어들이 함께 도는 동안의 실제 시간(가장 느린 리뷰어의 시간)이다.
        work = tmp_path / "w"
        work.mkdir()
        runner, _ = _writer(work, {"codex": _result()})
        with patch.object(rv, "run_local", side_effect=runner), \
             patch.object(rv, "_clock", side_effect=[100.0, 344.9]):
            merged = rv.run_review("main", tmp_path / "r.json", config=self.CONFIG, work_dir=work, only=["codex"])
        assert merged["duration_sec"] == 244
        assert "걸린 시간 4분 4초" in rv.format_summary(merged)

    def test_summary_without_duration_says_nothing_about_time(self):
        assert "걸린 시간" not in rv.format_summary(rv.merge({"codex": _result()}, failed={}))

    def test_result_without_usage_has_no_usage_key(self):
        merged = rv.merge({"codex": _result()}, failed={})
        assert "usage" not in merged and "$" not in rv.format_summary(merged)

    def test_usage_does_not_leak_into_findings_or_validation(self):
        envelope = {"structured_output": _result([_finding()]), "total_cost_usd": 0.5, "num_turns": 3, "duration_ms": 1000}
        parsed = rv.parse_raw("claude", json.dumps(envelope))
        assert parsed["findings"][0]["title"] == "bug" and rv.raw_usage("claude", json.dumps(envelope))["turns"] == 3
        assert rv.raw_usage("codex", json.dumps(_result())) is None

    # claude가 결과 형식을 끝내 맞추지 못하고 끝났을 때의 봉투. 리뷰 결과는 없지만 쓴 비용은 적혀 있다.
    SPENT_WITHOUT_A_RESULT = {"subtype": "error_max_structured_output_retries", "is_error": True,
                              "total_cost_usd": 2.5, "num_turns": 20, "duration_ms": 60000}
    SPENT = {"claude": {"cost_usd": 2.5, "turns": 20, "duration_sec": 60}}

    def test_reviewer_whose_result_cannot_be_used_still_counts_what_it_spent(self, tmp_path):
        # 사용량을 결과 검증 뒤에 모으면, 결과를 내지 못한 리뷰어가 쓴 비용이 0으로 남는다(교차 리뷰 지적).
        work = tmp_path / "w"
        work.mkdir()
        runner, _ = _writer(work, {"claude": self.SPENT_WITHOUT_A_RESULT, "codex": _result()})
        with patch.object(rv, "run_local", side_effect=runner):
            merged = rv.run_review("main", tmp_path / "r.json", config=self.CONFIG, work_dir=work)
        assert merged["reviewers"] == ["codex"] and list(merged["failed"]) == ["claude"]
        assert merged["usage"] == self.SPENT
        assert "$2.50" in rv.format_summary(merged)

    def test_reviewer_that_exits_abnormally_still_counts_what_it_spent(self, tmp_path):
        work = tmp_path / "w"
        work.mkdir()
        write, _ = _writer(work, {"claude": self.SPENT_WITHOUT_A_RESULT, "codex": _result()})

        def runner(commands, timeout_sec):
            write(commands, timeout_sec)
            return {"claude": "exit 1: error"}

        with patch.object(rv, "run_local", side_effect=runner):
            merged = rv.run_review("main", tmp_path / "r.json", config=self.CONFIG, work_dir=work)
        assert merged["failed"] == {"claude": "exit 1: error"} and merged["usage"] == self.SPENT

    def test_cost_is_handed_over_when_every_reviewer_fails(self, tmp_path):
        # 결과가 하나도 없어 리뷰는 실패로 끝난다. 그래도 부른 쪽(execute.py)이 비용을 더할 수 있게 넘기고,
        # 따로 돌린 리뷰(pre-push 등)는 결과 파일이 없으니 상태 파일에 남긴다.
        work = tmp_path / "w"
        work.mkdir()
        runner, _ = _writer(work, {"claude": self.SPENT_WITHOUT_A_RESULT})
        with patch.object(rv, "run_local", side_effect=runner), pytest.raises(rv.ReviewError) as failure:
            rv.run_review("main", tmp_path / "r.json", config=self.CONFIG, work_dir=work)
        assert failure.value.usage == self.SPENT
        status = json.loads(rv.STATUS_FILE.read_text())
        assert (status["state"], status["usage"]) == ("failed", self.SPENT)

    def test_failure_that_spent_nothing_carries_no_usage(self, tmp_path):
        assert rv.ReviewError("git diff 실패").usage == {}
        work = tmp_path / "w"
        with patch.object(rv, "run_local", return_value={}), pytest.raises(rv.ReviewError) as failure:
            rv.run_review("main", tmp_path / "r.json", config=self.CONFIG, work_dir=work)
        assert failure.value.usage == {} and "usage" not in json.loads(rv.STATUS_FILE.read_text())


class TestFixPrompt:
    def test_lists_blocking_findings_and_lessons_rule(self):
        merged = rv.merge({"claude": _result([
            _finding(file="a.ts", priority=0, title="SQL injection"),
            _finding(file="b.ts", priority=3, title="naming nit"),
        ])}, failed={})
        prompt = rv.build_fix_prompt(merged, project="P")
        assert "SQL injection" in prompt and "a.ts:10" in prompt
        assert "naming nit" not in prompt
        assert "docs/LESSONS.md" in prompt and "[키:" in prompt

    def test_includes_repro(self):
        merged = rv.merge({"claude": _result([_finding(priority=0, repro="curl /x?id=1'")])}, failed={})
        assert "curl /x?id=1'" in rv.build_fix_prompt(merged, project="P")


class TestReviewFindingsRegression:
    """교차 리뷰 스모크에서 나온 지적의 회귀 테스트."""

    def test_new_finding_overlapping_pre_existing_stays_blocking(self):
        merged = rv.merge({
            "claude": _result([_finding(priority=1, pre_existing=True)]),
            "codex": _result([_finding(priority=1, pre_existing=False)]),
        }, failed={})
        assert merged["findings"][0]["pre_existing"] is False
        assert merged["blocking"] == 1

    def test_unknown_reviewer_name_raises(self, tmp_path):
        config = {"roles": {"reviewers": [CLAUDE_REVIEWER]}, "timeouts_sec": {"step": 1, "review": 1}}
        with pytest.raises(rv.ReviewError, match="nope"):
            rv.run_review("main", tmp_path / "r.json", config=config, work_dir=tmp_path, only=["nope"])

    def test_runner_error_marks_reviewer_failed_even_with_raw(self, tmp_path):
        config = {"roles": {"reviewers": [CLAUDE_REVIEWER, CODEX_REVIEWER]}, "timeouts_sec": {"step": 1, "review": 1}}

        def runner(commands, timeout_sec):
            (tmp_path / "review-claude.raw.json").write_text(json.dumps({"structured_output": _result()}))
            (tmp_path / "review-codex.raw.json").write_text(json.dumps(_result()))
            return {"codex": "exit 1: auth error"}

        with patch.object(rv, "run_local", side_effect=runner):
            merged = rv.run_review("main", tmp_path / "r.json", config=config, work_dir=tmp_path)
        assert merged["reviewers"] == ["claude"]
        assert merged["failed"] == {"codex": "exit 1: auth error"}


# ---------------------------------------------------------------------------
# 리뷰어 선택 (위험 등급)
# ---------------------------------------------------------------------------

class TestChooseReviewers:
    CONFIG = {"roles": {"reviewers": [CLAUDE_REVIEWER, CODEX_REVIEWER]}}

    def test_small_change_uses_single_reviewer(self):
        assert rv.choose_reviewers(self.CONFIG, {"src/a.ts": 40, "src/b.ts": 30}) == ["claude"]

    def test_large_change_uses_cross_review(self):
        assert rv.choose_reviewers(self.CONFIG, {"src/a.ts": 101}) == ["claude", "codex"]

    @pytest.mark.parametrize("path", ["src/auth/login.ts", ".claude/settings.json", "db/migrations/1.sql"])
    def test_sensitive_path_always_cross_reviewed(self, path):
        assert rv.choose_reviewers(self.CONFIG, {path: 1}) == ["claude", "codex"]

    @pytest.mark.parametrize("path", ["REVIEW.md", "harness.config.json", "scripts/review.py",
                                      "scripts/review_schema.json", "scripts/execute.py", "scripts/git_review_gate.py"])
    def test_change_to_the_gate_itself_is_always_cross_reviewed(self, path):
        # 판정 기준·차단 조건을 고치는 변경은 작아도 리뷰어 1명에게만 맡기지 않는다.
        assert rv.choose_reviewers(self.CONFIG, {path: 1}) == ["claude", "codex"]

    def test_repo_config_lists_the_same_gate_paths_as_the_default(self):
        configured = rv.cfg.load_config()["review"]["full_review_paths"]
        assert set(rv.DEFAULT_FULL_REVIEW_PATHS) <= set(configured)

    def test_generated_files_do_not_count(self):
        assert rv.choose_reviewers(self.CONFIG, {"package-lock.json": 5000, "src/a.ts": 10}) == ["claude"]

    def test_threshold_from_config(self):
        config = {**self.CONFIG, "review": {"single_reviewer_max_lines": 5}}
        assert rv.choose_reviewers(config, {"src/a.ts": 10}) == ["claude", "codex"]


# ---------------------------------------------------------------------------
# 검증 리뷰 · 상태 · 캐시
# ---------------------------------------------------------------------------

def _writer(work, results):
    """run_local 대역: 리뷰어별 raw 결과를 쓰고, 실행된 명령을 기록한다."""
    seen = {}

    def runner(commands, timeout_sec):
        seen.update(commands)
        for name in commands:
            if name in results:
                (work / f"review-{name}.raw.json").write_text(json.dumps(results[name]))
        return {}
    return runner, seen


class TestVerifyReview:
    CONFIG = {"roles": {"reviewers": [CLAUDE_REVIEWER, CODEX_REVIEWER]}, "timeouts_sec": {"step": 1, "review": 1}}

    def _previous(self):
        merged = rv.merge({"codex": _result([_finding(priority=1, title="race in cache")], score=40)}, failed={})
        return {"base": "main", "base_commit": "1" * 40, "head": "a" * 40, **merged}

    def test_prompt_has_previous_findings_and_fix_diff_only(self):
        prompt = rv.build_verify_prompt(self._previous())
        assert "race in cache" in prompt
        assert f"git diff {'a' * 40}" in prompt
        assert "전체를 다시 리뷰하지 마라" in prompt

    def test_rounds_count_up_from_first_review(self, tmp_path):
        work = tmp_path / "w"
        work.mkdir()
        runner, _ = _writer(work, {"codex": _result(), "claude": _result()})
        with patch.object(rv, "run_local", side_effect=runner):
            first = rv.run_review("main", tmp_path / "r.json", config=self.CONFIG, work_dir=work)
            again = rv.run_review("main", tmp_path / "r.json", config=self.CONFIG, work_dir=work,
                                  previous={**self._previous(), "round": 1})
        assert (first["round"], again["round"]) == (0, 2)

    def test_only_reviewers_that_found_blocking_issues_rerun(self, tmp_path):
        work = tmp_path / "w"
        work.mkdir()
        runner, seen = _writer(work, {"codex": {**_result(), "resolved": [1]}})
        with patch.object(rv, "run_local", side_effect=runner):
            merged = rv.run_review("main", tmp_path / "r.json", config=self.CONFIG, work_dir=work,
                                   previous=self._previous())
        assert list(seen) == ["codex"]
        assert merged["mode"] == "verify" and merged["blocking"] == 0
        assert "race in cache" in (work / "review-prompt.md").read_text()

    def test_verify_keeps_first_review_risk(self, tmp_path):
        work = tmp_path / "w"
        work.mkdir()
        runner, _ = _writer(work, {"codex": _result(score=5)})
        with patch.object(rv, "run_local", side_effect=runner):
            merged = rv.run_review("main", tmp_path / "r.json", config=self.CONFIG, work_dir=work,
                                   previous=self._previous())
        assert merged["risk"]["score"] == 40

    def test_unresolved_previous_finding_is_carried_even_if_omitted(self, tmp_path):
        # 검증 리뷰어가 남은 지적을 다시 적지 않아도, 해결로 확인하지 않았으면 차단이 이어진다.
        work = tmp_path / "w"
        work.mkdir()
        runner, _ = _writer(work, {"codex": {**_result(), "resolved": []}})
        with patch.object(rv, "run_local", side_effect=runner):
            merged = rv.run_review("main", tmp_path / "r.json", config=self.CONFIG, work_dir=work,
                                   previous=self._previous())
        assert merged["blocking"] == 1
        assert merged["findings"][0]["title"] == "race in cache" and merged["findings"][0]["carried"]

    def test_reported_again_with_weaker_flags_still_blocks(self):
        # 남은 지적을 미확인·기존 문제로 다시 보고해도 원래 차단 속성이 유지된다.
        weaker = _finding(priority=1, confirmed=False, pre_existing=True, title="race (again)")
        merged = rv.carry_unresolved(
            rv.merge({"codex": {**_result([weaker]), "resolved": []}}, failed={}),
            self._previous(), {"codex": {"resolved": []}})
        assert merged["blocking"] == 1
        assert [f["title"] for f in merged["findings"]] == ["race in cache"]

    def test_new_blocking_finding_at_same_place_is_kept(self):
        # 남은 지적과 겹치는 자리의 새 차단 지적은 버리지 않는다.
        new_issue = _finding(priority=0, title="new injection")
        merged = rv.carry_unresolved(
            rv.merge({"codex": {**_result([new_issue]), "resolved": []}}, failed={}),
            self._previous(), {"codex": {"resolved": []}})
        assert sorted(f["title"] for f in merged["findings"]) == ["new injection", "race in cache"]
        assert merged["blocking"] == 2

    def test_verify_prompt_with_head_compares_commits_not_worktree(self):
        prompt = rv.build_verify_prompt(self._previous(), head="c" * 40)
        assert f"git diff {'a' * 40}..{'c' * 40}" in prompt
        assert f"git show {'c' * 40}:<경로>" in prompt

    def test_verify_prompt_numbers_previous_findings(self):
        assert "[1] P1" in rv.build_verify_prompt(self._previous())


class TestReviewBase:
    """리뷰 기준(REVIEW.md를 읽는 커밋, 통과로 기록하는 범위)은 첫 리뷰가 정하고 검증 리뷰가 그대로 잇는다."""

    CONFIG = {"roles": {"reviewers": [CODEX_REVIEWER]}, "timeouts_sec": {"step": 1, "review": 1}}
    MAIN, FEAT_BASE = "1" * 40, "c" * 40
    COMMITS = {"main": MAIN, "feat-base": FEAT_BASE}

    @pytest.fixture
    def run(self, tmp_path, monkeypatch):
        """리뷰를 돌려 (결과, 리뷰어가 받은 프롬프트)를 돌려준다. ref는 COMMITS대로 풀리고,
        REVIEW.md는 어느 커밋에서 읽었는지를 본문으로 돌려준다."""
        monkeypatch.setattr(rv, "resolve_commit", lambda ref: self.COMMITS.get(ref, ref))
        monkeypatch.setattr(rv, "base_rubric", lambda base: f"# REVIEW read at {base}\n")
        monkeypatch.setattr(rv, "merge_base", lambda a, b: f"fork-point-of-{a}")
        seen = {}

        def fake_run(reviewers, prompt, timeout, work_dir):
            seen["prompt"] = prompt
            return {"codex": {**_result(), "resolved": [1]}}, {}, {}

        monkeypatch.setattr(rv, "_run_reviewers", fake_run)

        def run(base, previous=None):
            result = rv.run_review(base, tmp_path / "out.json", config=self.CONFIG, head=HEAD_SHA, previous=previous)
            return result, seen["prompt"]
        run.prompts = seen  # 리뷰어가 한 번도 돌지 않았으면 비어 있다
        return run

    @staticmethod
    def _blocked(**base):
        return {**base, "head": "a" * 40, **rv.merge({"codex": _result([_finding(priority=1)])}, failed={})}

    def test_first_review_records_the_commit_its_base_pointed_at(self, run):
        # 브랜치 이름만 남기면, 그 브랜치가 움직인 뒤의 검증 리뷰는 다른 커밋의 기준으로 돈다.
        result, prompt = run("main")
        assert (result["base"], result["base_commit"]) == ("main", self.MAIN)
        assert f"# REVIEW read at {self.MAIN}" in prompt

    def test_first_review_hands_git_only_the_commits_it_resolved_at_the_start(self, tmp_path, monkeypatch):
        # 기준과 대상을 이름으로 받아도 git에 넘기는 것은 시작할 때 푼 커밋이다. 이름을 넘기면 리뷰가 도는 동안
        # 그 브랜치가 움직였을 때 리뷰어 선택·의도·LESSONS·diff가 저마다 다른 범위를 본다.
        monkeypatch.setattr(rv, "resolve_commit", lambda ref: {**self.COMMITS, "feat": HEAD_SHA}.get(ref, ref))
        monkeypatch.setattr(rv, "base_rubric", lambda base: f"# REVIEW read at {base}\n")
        asked = []
        monkeypatch.setattr(rv, "changed_lines", lambda diff_range: asked.append(diff_range) or {"src/big.ts": 500})
        monkeypatch.setattr(rv, "commit_subjects", lambda base, head: asked.append((base, head)) or ["feat: x"])
        monkeypatch.setattr(rv, "review_lessons", lambda base, head: asked.append((base, head)) or [])
        seen = {}

        def fake_run(reviewers, prompt, timeout, work_dir):
            seen["prompt"] = prompt
            return {"codex": _result()}, {}, {}

        monkeypatch.setattr(rv, "_run_reviewers", fake_run)
        result = rv.run_review("main", tmp_path / "out.json", config=self.CONFIG, head="feat")
        assert asked == [f"{self.MAIN}...{HEAD_SHA}", (self.MAIN, HEAD_SHA), (self.MAIN, HEAD_SHA)]
        prompt = seen["prompt"]
        assert f"`git diff {self.MAIN}...{HEAD_SHA}`" in prompt and f"`git show {HEAD_SHA}:<경로>`" in prompt
        assert "git diff main" not in prompt and "feat:<경로>" not in prompt
        # 사람이 읽는 값은 받은 이름 그대로 남긴다.
        assert (result["base"], result["base_commit"], result["head"]) == ("main", self.MAIN, HEAD_SHA)

    def test_first_review_keeps_its_range_when_the_base_branch_moves_meanwhile(self, tmp_path, monkeypatch):
        """리뷰가 도는 동안 기준 브랜치가 움직였다(다른 phase가 그 브랜치에 합쳐졌다). 리뷰어가 프롬프트의 diff 명령을 돌리는
        때는 움직인 뒤다. 프롬프트에 브랜치 이름을 주면 리뷰어는 줄어든 범위만 보는데 통과는 시작 때의 범위로 기록된다."""
        for name, real in (("resolve_commit", REAL_RESOLVE_COMMIT), ("merge_base", REAL_MERGE_BASE),
                           ("commit_subjects", REAL_COMMIT_SUBJECTS), ("changed_lines", REAL_CHANGED_LINES)):
            monkeypatch.setattr(rv, name, real)
        monkeypatch.setattr(rv, "ROOT", tmp_path)
        git = lambda *a: subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a], cwd=tmp_path,
                                        check=True, capture_output=True, text=True).stdout.strip()
        git("init", "-q", "-b", "main")
        git("commit", "-q", "--allow-empty", "-m", "base")
        start = git("rev-parse", "HEAD")
        git("checkout", "-q", "-b", "feat")
        for name in ("one.py", "two.py"):
            (tmp_path / name).write_text("x = 1\n")
            git("add", name)
            git("commit", "-q", "-m", f"feat: {name}")
        head = git("rev-parse", "HEAD")
        seen = {}

        def reviewer_that_reads_the_diff_after_the_branch_moved(reviewers, prompt, timeout, work_dir):
            git("branch", "-f", "main", head)
            diff_range = [part.removeprefix("git diff ") for part in prompt.split("`") if part.startswith("git diff ")][0]
            seen["files"] = git("diff", "--name-only", diff_range).split()
            return {"codex": _result()}, {}, {}

        monkeypatch.setattr(rv, "_run_reviewers", reviewer_that_reads_the_diff_after_the_branch_moved)
        result = rv.run_review("main", tmp_path / "out.json", config=self.CONFIG, head=head)
        assert seen["files"] == ["one.py", "two.py"]
        assert (result["base"], result["base_commit"]) == ("main", start)
        assert rv.is_passed(start, head)

    def test_verify_review_keeps_the_base_of_the_review_it_follows(self, run):
        # 검증 리뷰를 다른 base로 불러도(명령줄 기본값 main, 그 사이 움직인 브랜치) 이전 리뷰의 기준 커밋으로 돈다.
        result, prompt = run("main", self._blocked(base="feat-base", base_commit=self.FEAT_BASE))
        # 기준을 읽은 커밋과 프롬프트에 적은 출처가 같다.
        assert f"# REVIEW read at {self.FEAT_BASE}" in prompt and f"기준 커밋 `{self.FEAT_BASE}`" in prompt
        assert self.MAIN not in prompt
        assert (result["base"], result["base_commit"]) == ("feat-base", self.FEAT_BASE)

    def test_verify_review_records_the_pass_for_the_range_that_was_reviewed(self, run):
        # 이번 호출의 base로 기록하면 이전 리뷰가 보지 않은 범위(main에서 feat-base까지)도 통과로 남는다.
        # (이전 리뷰가 커밋만 본 것일 때의 이야기다. 그렇지 않은 사슬의 통과는 아예 기록하지 않는다.)
        result, _ = run("main", self._blocked(base="feat-base", base_commit=self.FEAT_BASE, committed_only=True))
        assert result["blocking"] == 0
        assert rv.is_passed(f"fork-point-of-{self.FEAT_BASE}", HEAD_SHA)
        assert not rv.is_passed(f"fork-point-of-{self.MAIN}", HEAD_SHA)

    def test_older_result_whose_base_is_a_commit_is_continued_by_that_commit(self, run):
        # base_commit을 남기기 전의 결과라도 base가 커밋 SHA면(pre-push 게이트는 처음부터 SHA를 넘겼다) 기준이 움직이지 않는다.
        result, prompt = run("main", self._blocked(base=self.FEAT_BASE))
        assert f"# REVIEW read at {self.FEAT_BASE}" in prompt
        assert (result["base"], result["base_commit"]) == (self.FEAT_BASE, self.FEAT_BASE)

    def test_result_that_kept_only_a_branch_name_is_not_continued(self, run):
        # 이름만 남은 결과는 그 이름을 지금 다시 풀 수밖에 없다. 브랜치가 움직였으면 첫 리뷰와 다른 커밋의 기준으로 판정하고
        # 그 커밋을 기준으로 통과까지 기록한다. 원래 커밋을 되살릴 수 없으니 이어받지 않고, 리뷰어를 돌리기 전에 끝낸다.
        with pytest.raises(rv.ReviewError, match="처음부터"):
            run("main", self._blocked(base="feat-base"))
        assert run.prompts == {}

    def test_previous_result_without_any_base_is_an_error(self, run):
        with pytest.raises(rv.ReviewError, match="base"):
            run("main", self._blocked())
        assert run.prompts == {}

    @pytest.mark.parametrize("previous,expected", [
        ({"base": "main", "base_commit": "1" * 40}, True),
        ({"base": "c" * 40}, True),               # 게이트가 남긴 옛 결과: base가 곧 커밋이다
        ({"base": "c" * 64}, True),               # SHA-256 저장소의 커밋
        ({"base": "main"}, False),
        ({"base": "feat/1c3b"}, False),
        ({"base": "c0ffee1"}, False),             # 줄인 SHA는 브랜치 이름과 가릴 수 없다
        ({"base": "main", "base_commit": ""}, False),
        ({"base": None}, False),
        ({}, False),
    ])
    def test_result_can_be_continued_only_when_it_kept_a_commit(self, previous, expected):
        assert rv.has_base_commit(previous) is expected

    def test_verify_prompt_names_the_commit_the_rubric_was_read_from(self):
        prompt = rv.build_verify_prompt(self._blocked(base="feat-base", base_commit=self.FEAT_BASE), rubric="# R\n")
        assert f"기준 커밋 `{self.FEAT_BASE}`" in prompt


class TestCommandLine:
    """--previous(검증 리뷰)와 --base를 함께 줄 때."""

    MAIN, FEAT_BASE = "1" * 40, "c" * 40
    COMMITS = {"main": MAIN, "feat-base": FEAT_BASE}

    @pytest.fixture
    def run_review(self, monkeypatch):
        monkeypatch.setattr(rv, "resolve_commit", lambda ref: self.COMMITS.get(ref, ref))
        run_review = MagicMock(return_value={"base": "feat-base", **rv.merge({"codex": _result()}, failed={})})
        monkeypatch.setattr(rv, "run_review", run_review)
        return run_review

    @pytest.fixture
    def previous(self, tmp_path):
        """feat-base를 기준으로 막힌 이전 리뷰 결과 파일을 만든다. 넘긴 값이 그 결과의 base 쪽 키가 된다."""
        def write(**base):
            path = tmp_path / "previous.json"
            path.write_text(json.dumps({**base, "head": "a" * 40,
                                        **rv.merge({"codex": _result([_finding(priority=1)])}, failed={})}))
            return str(path)
        return write

    @staticmethod
    def _exit_code(tmp_path, *args):
        with patch("sys.argv", ["review.py", "--out", str(tmp_path / "out.json"), *args]), \
                pytest.raises(SystemExit) as exit_info:
            rv.main()
        return exit_info.value.code

    def test_first_review_defaults_to_main(self, tmp_path, run_review):
        assert self._exit_code(tmp_path) == 0
        assert run_review.call_args.args[0] == "main" and run_review.call_args.kwargs["previous"] is None

    def test_verify_review_needs_no_base(self, tmp_path, run_review, previous):
        assert self._exit_code(tmp_path, "--previous", previous(base="feat-base", base_commit=self.FEAT_BASE)) == 0
        assert run_review.call_args.kwargs["previous"]["base_commit"] == self.FEAT_BASE

    def test_verify_review_with_another_base_is_refused_before_any_reviewer_runs(self, tmp_path, run_review, previous,
                                                                                capsys):
        # 조용히 이전 기준으로 돌면, 부른 사람은 자기가 준 기준으로 판정됐다고 믿는다.
        code = self._exit_code(tmp_path, "--base", "main", "--previous",
                               previous(base="feat-base", base_commit=self.FEAT_BASE))
        assert code == rv.EXIT_ALL_FAILED and not run_review.called
        err = capsys.readouterr().err
        assert "main" in err and self.FEAT_BASE in err

    @pytest.mark.parametrize("base_args", [[], ["--base", "feat-base"], ["--base", FEAT_BASE]])
    def test_result_that_kept_only_a_branch_name_is_refused_before_any_reviewer_runs(self, tmp_path, run_review, previous,
                                                                                    capsys, base_args):
        # --base를 같은 이름으로 다시 줘도 마찬가지다. 그 이름이 첫 리뷰 때 어느 커밋이었는지는 알 수 없다.
        code = self._exit_code(tmp_path, *base_args, "--previous", previous(base="feat-base"))
        assert code == rv.EXIT_ALL_FAILED and not run_review.called
        assert "처음부터" in capsys.readouterr().err

    @pytest.mark.parametrize("recorded", [
        {"base": FEAT_BASE, "base_commit": FEAT_BASE},  # pre-push 게이트: 같은 커밋을 --base로도 넘긴다
        {"base": FEAT_BASE},                             # base_commit을 남기기 전의 결과
        {"base": "feat-base", "base_commit": FEAT_BASE},  # 브랜치 이름으로 한 첫 리뷰를 같은 커밋의 SHA로 잇는다
    ])
    def test_verify_review_with_the_same_base_runs(self, tmp_path, run_review, previous, recorded):
        code = self._exit_code(tmp_path, "--base", self.FEAT_BASE, "--head", HEAD_SHA,
                               "--previous", previous(**recorded))
        assert code == 0 and run_review.called


class TestStatusAndCache:
    CONFIG = {"roles": {"reviewers": [CLAUDE_REVIEWER, CODEX_REVIEWER]}, "timeouts_sec": {"step": 1, "review": 1}}

    def test_passing_review_records_head_and_status(self, tmp_path):
        work = tmp_path / "w"
        work.mkdir()
        runner, _ = _writer(work, {"claude": {"structured_output": _result()}, "codex": _result()})
        with patch.object(rv, "run_local", side_effect=runner):
            merged = rv.run_review("main", tmp_path / "r.json", config=self.CONFIG, work_dir=work, head=HEAD_SHA)
        assert merged["head"] == HEAD_SHA
        assert rv.is_passed("b" * 40, HEAD_SHA)
        assert rv.load_result(HEAD_SHA)["blocking"] == 0
        status = json.loads(rv.STATUS_FILE.read_text())
        assert status["state"] == "done" and status["mode"] == "first" and status["blocking"] == 0

    def test_blocking_review_is_not_cached(self, tmp_path):
        work = tmp_path / "w"
        work.mkdir()
        runner, _ = _writer(work, {"codex": _result([_finding(priority=0)])})
        with patch.object(rv, "run_local", side_effect=runner):
            rv.run_review("main", tmp_path / "r.json", config=self.CONFIG, work_dir=work, only=["codex"])
        assert not rv.is_passed("b" * 40, HEAD_SHA)

    def _review(self, tmp_path, findings, head=HEAD_SHA):
        """커밋을 준 리뷰(pre-push가 부르는 모양). 범위의 시작은 기준과 그 커밋이 갈라진 곳(대역: "b" * 40)이다."""
        work = tmp_path / "w"
        work.mkdir(exist_ok=True)
        runner, _ = _writer(work, {"codex": _result(findings)})
        with patch.object(rv, "run_local", side_effect=runner):
            return rv.run_review("main", tmp_path / "r.json", config=self.CONFIG, work_dir=work, only=["codex"], head=head)

    def test_review_of_a_clean_work_tree_is_kept_from_its_base_commit(self, tmp_path, monkeypatch):
        # 커밋을 주지 않은 리뷰는 `git diff <기준>`으로 작업 트리를 본다. 기준이 HEAD의 조상이면 그것은 '기준..HEAD'의 리뷰다.
        base = "a" * 40
        monkeypatch.setattr(rv, "resolve_commit", lambda ref: base if ref == "main" else HEAD_SHA)
        monkeypatch.setattr(rv, "is_ancestor", lambda ancestor, descendant: (ancestor, descendant) == (base, HEAD_SHA))
        assert self._review(tmp_path, [], head=None)["blocking"] == 0
        assert rv.load_result(HEAD_SHA)["range_start"] == base
        assert [line.split()[:2] for line in rv.PASSED_FILE.read_text().splitlines()] == [[base, HEAD_SHA]]

    def test_blocked_work_tree_review_takes_the_pass_back_whatever_its_base(self, tmp_path, monkeypatch):
        # 통과했던 커밋을, 조상이 아닌 기준으로 다시 리뷰했더니 차단 지적이 나왔다. 어느 범위를 봤는지는 말할 수 없어도
        # 그 커밋에서 고칠 것이 나온 것은 사실이다. 예전 통과를 그대로 두면 자동 merge와 pre-push가 그 커밋을 계속 승인한다.
        rv.keep_result({"blocking": 0, "risk": {"level": "low", "score": 3}}, "b" * 40, HEAD_SHA)
        monkeypatch.setattr(rv, "resolve_commit", lambda ref: "c" * 40 if ref == "main" else HEAD_SHA)
        monkeypatch.setattr(rv, "is_ancestor", lambda ancestor, descendant: False)
        assert self._review(tmp_path, [_finding(priority=1)], head=None)["blocking"] == 1
        assert rv.load_result(HEAD_SHA)["blocking"] == 1 and "range_start" not in rv.load_result(HEAD_SHA)
        assert not rv.PASSED_FILE.read_text().strip()

    def test_work_tree_review_against_a_base_that_is_no_ancestor_is_not_kept(self, tmp_path, monkeypatch):
        # 기준이 HEAD의 조상이 아니면 리뷰어는 기준의 '내용'과 견준 차이를 본다. 같은 변경이 양쪽에 있으면 빈 diff다.
        # 둘이 갈라진 곳부터를 통과로 남기면 아무도 보지 않은 변경이 통과가 되고, 그 결과의 위험도가 전체의 것으로 읽힌다.
        monkeypatch.setattr(rv, "resolve_commit", lambda ref: "c" * 40 if ref == "main" else HEAD_SHA)
        monkeypatch.setattr(rv, "is_ancestor", lambda ancestor, descendant: False)
        assert self._review(tmp_path, [], head=None)["blocking"] == 0
        assert rv.load_result(HEAD_SHA) is None and not rv.PASSED_FILE.exists()

    def test_blocked_review_takes_back_the_pass_the_commit_had(self, tmp_path):
        # 통과했던 커밋을 다시 리뷰했더니 차단으로 끝났다. 보관된 결과는 차단으로 바뀌는데 통과 기록이 남으면,
        # 통과 기록만 보는 쪽(자동 merge, pre-push)은 그 커밋을 통과로 믿는다.
        self._review(tmp_path, [])
        assert rv.is_passed("b" * 40, HEAD_SHA)
        self._review(tmp_path, [_finding(priority=0)])
        assert rv.load_result(HEAD_SHA)["blocking"] == 1
        assert not rv.is_passed("b" * 40, HEAD_SHA)

    def test_pass_is_recorded_again_when_a_later_review_passes(self, tmp_path):
        self._review(tmp_path, [_finding(priority=0)])
        self._review(tmp_path, [])
        assert rv.is_passed("b" * 40, HEAD_SHA)

    def test_blocked_review_of_uncommitted_changes_leaves_the_commits_pass(self, tmp_path, monkeypatch):
        # 커밋되지 않은 변경이 섞인 리뷰는 그 커밋의 결과가 아니다. 그 커밋의 통과 기록도 건드리지 않는다.
        rv.record_passed("b" * 40, HEAD_SHA)
        monkeypatch.setattr(rv, "is_worktree_clean", lambda: False)
        assert self._review(tmp_path, [_finding(priority=0)], head=None)["blocking"] == 1
        assert rv.is_passed("b" * 40, HEAD_SHA)

    def test_blocked_review_stays_a_blocked_result_when_the_range_start_is_unknown(self, tmp_path, monkeypatch):
        # 범위의 시작을 구하지 못해도(이력이 이어지지 않는 base) 차단 결과는 차단 결과로 돌려주고, 그 커밋의 통과 기록은 지운다.
        rv.record_passed("b" * 40, HEAD_SHA)

        def no_merge_base(a, b):
            raise rv.ReviewError("git merge-base 실패")

        monkeypatch.setattr(rv, "merge_base", no_merge_base)
        assert self._review(tmp_path, [_finding(priority=0)])["blocking"] == 1
        assert not rv.is_passed("b" * 40, HEAD_SHA)

    def test_pass_recorded_by_another_review_meanwhile_is_not_lost(self, monkeypatch):
        # 병렬 phase의 리뷰들이 이 파일을 함께 쓴다. 줄을 지우려면 파일을 다시 써야 하는데, 읽은 뒤 다시 쓰기 전에
        # 다른 리뷰가 덧붙인 통과 기록이 사라지면 통과한 phase가 통과하지 않은 것이 된다.
        other = "e" * 40
        rv.record_passed("b" * 40, HEAD_SHA)
        recording = threading.Thread(target=rv.record_passed, args=("b" * 40, other))
        replace = os.replace

        def replace_while_another_review_records(src, dst):
            if Path(dst) == rv.PASSED_FILE:
                recording.start()
                recording.join(timeout=0.5)  # 함께 쓰는 것을 막지 않으면 여기서 덧붙이고, 아래 바꿔치기가 그 줄을 지운다
            replace(src, dst)

        monkeypatch.setattr(rv.os, "replace", replace_while_another_review_records)
        rv.keep_result({"blocking": 1}, "b" * 40, HEAD_SHA)
        recording.join()
        assert rv.is_passed("b" * 40, other) and not rv.is_passed("b" * 40, HEAD_SHA)

    def test_passing_review_whose_range_start_is_unknown_is_kept_but_records_no_pass(self, tmp_path, monkeypatch):
        # 어디서부터 봤는지 모르는 통과를 기록으로 남기면 보지 않은 범위까지 통과가 된다. 결과는 돌려주고 보관한다.
        def no_merge_base(a, b):
            raise rv.ReviewError("git merge-base 실패")

        monkeypatch.setattr(rv, "merge_base", no_merge_base)
        assert self._review(tmp_path, [])["blocking"] == 0
        assert rv.load_result(HEAD_SHA)["blocking"] == 0
        assert not rv.PASSED_FILE.exists() or HEAD_SHA not in rv.PASSED_FILE.read_text()

    def test_result_kept_for_a_commit_and_its_pass_record_come_from_the_same_review(self, tmp_path, monkeypatch):
        """같은 커밋의 두 리뷰가 엇갈려 끝난다: 차단 리뷰가 결과를 보관한 직후, 통과 기록을 지우기 전에 다른 리뷰가 통과로 끝난다.
        보관과 기록 갱신이 따로면 보관본은 뒤 리뷰의 통과인데 통과 기록은 앞 리뷰가 지운 채로 남는다(그 반대 순서면 차단
        결과에 통과 기록이 남는다). 마지막에 끝난 리뷰의 결과와 통과 기록이 같은 말을 해야 한다."""
        rv.record_passed("b" * 40, HEAD_SHA)  # 이 커밋은 전에 통과한 적이 있다
        outcomes = {"first": _result([_finding(priority=0)]), "second": _result()}
        for name in outcomes:
            (tmp_path / name).mkdir()

        def run_local(commands, timeout_sec):
            for reviewer, command in commands.items():
                name = next(n for n in outcomes if str(tmp_path / n) in command)
                (tmp_path / name / f"review-{reviewer}.raw.json").write_text(json.dumps(outcomes[name]))
            return {}

        def review(name):
            rv.run_review("main", tmp_path / name / "r.json", config=self.CONFIG, work_dir=tmp_path / name, only=["codex"],
                          head=HEAD_SHA)

        monkeypatch.setattr(rv, "run_local", run_local)
        archive, passing = rv.archive_result, threading.Thread(target=review, args=("second",))

        def archive_then_let_the_other_review_finish(result, head):
            archive(result, head)
            if result["blocking"]:
                passing.start()
                passing.join(timeout=0.5)  # 한 잠금 안이면 뒤 리뷰는 기다리다가 앞 리뷰가 다 끝난 뒤에 이어 간다

        monkeypatch.setattr(rv, "archive_result", archive_then_let_the_other_review_finish)
        review("first")
        passing.join()
        assert rv.is_passed("b" * 40, HEAD_SHA) == (rv.load_result(HEAD_SHA)["blocking"] == 0)

    def test_keeping_a_blocked_result_takes_back_the_pass_of_that_commit_only(self):
        other = "e" * 40
        rv.record_passed("b" * 40, HEAD_SHA)
        rv.record_passed("b" * 40, other)
        rv.keep_result({"blocking": 2}, "b" * 40, HEAD_SHA)
        assert rv.load_result(HEAD_SHA) == {"blocking": 2, "range_start": "b" * 40}
        assert not rv.is_passed("b" * 40, HEAD_SHA) and rv.is_passed("b" * 40, other)

    def test_pass_record_and_kept_result_never_disagree_towards_passing(self, monkeypatch):
        # 통과 기록을 읽는 쪽(pre-push)은 잠그지 않는다. 도중의 상태를 봐도 '결과는 차단인데 통과 기록이 있는' 순간이 없게,
        # 차단 결과는 기록부터 지운 뒤에 보관하고 통과 결과는 보관한 뒤에 기록한다.
        rv.record_passed("b" * 40, HEAD_SHA)
        archive, add, seen = rv.archive_result, rv._add_record, []

        def archive_and_look(result, head):
            seen.append(("기록", rv.is_passed("b" * 40, head)))
            archive(result, head)

        def add_and_look(base, head, patch_id):
            seen.append(("결과", rv.load_result(head)["blocking"]))
            add(base, head, patch_id)

        monkeypatch.setattr(rv, "archive_result", archive_and_look)
        monkeypatch.setattr(rv, "_add_record", add_and_look)
        rv.keep_result({"blocking": 1}, "b" * 40, HEAD_SHA)
        rv.keep_result({"blocking": 0}, "b" * 40, HEAD_SHA)
        # 차단 결과를 보관하는 순간에는 통과 기록이 이미 없고, 통과를 기록하는 순간에는 통과 결과가 이미 보관돼 있다.
        assert seen == [("기록", False), ("기록", False), ("결과", 0)]

    def test_recording_a_pass_does_not_lean_on_a_record_read_before_the_lock(self, monkeypatch):
        # 잠그기 전에 "이미 통과로 남아 있다"고 읽고 건너뛰면, 그 사이에 다른 리뷰가 그 기록을 지웠을 때 통과가 사라진다.
        # 덧붙일지는 잠근 뒤에 파일에 있는 줄을 보고 정한다.
        monkeypatch.setattr(rv, "is_passed", lambda base, head: True)  # 잠그기 전에는 남아 있던 기록(지금은 지워졌다)
        rv.record_passed("b" * 40, HEAD_SHA)
        rv.record_passed("b" * 40, HEAD_SHA)
        assert [line.split()[:2] for line in rv.PASSED_FILE.read_text().splitlines()] == [["b" * 40, HEAD_SHA]]

    @pytest.mark.parametrize("mark", [{}, {"committed_only": False}])
    def test_pass_record_of_a_review_that_does_not_say_it_saw_commits_only_is_not_used(self, mark):
        # 그 표시를 남기기 전의 버전은 커밋되지 않은 변경에서 이어진 검증 리뷰의 통과도 기록했다. 그런 기록으로는
        # pre-push를 건너뛰지 않는다. 한 번 다시 리뷰하면 새 기록으로 바뀐다.
        rv.keep_result({"blocking": 0, **mark}, "b" * 40, HEAD_SHA)
        assert not rv.is_passed("b" * 40, HEAD_SHA)
        rv.keep_result({"blocking": 0, "committed_only": True}, "b" * 40, HEAD_SHA)
        assert rv.is_passed("b" * 40, HEAD_SHA)

    def test_keeping_a_passing_result_records_the_range_it_was_given(self):
        passing = {"blocking": 0, "committed_only": True}
        rv.keep_result(passing, "b" * 40, HEAD_SHA)
        rv.keep_result(passing, "b" * 40, HEAD_SHA)  # 같은 범위를 다시 남겨도 줄이 늘지 않는다
        # 어디서부터 본 결과인지가 함께 남는다. 읽는 쪽이 기준 커밋에서 다시 셈하지 않아도 된다.
        assert rv.load_result(HEAD_SHA) == {**passing, "range_start": "b" * 40}
        assert rv.is_passed("b" * 40, HEAD_SHA)
        assert [line.split()[:2] for line in rv.PASSED_FILE.read_text().splitlines()] == [["b" * 40, HEAD_SHA]]

    @pytest.mark.parametrize("result,range_start", [
        ({"blocking": 0}, ""),          # 범위의 시작을 모른다
        ({"risk": {"score": 3}}, "b" * 40),  # 차단 건수가 없는 결과는 통과라고 말하지 않는다
    ])
    def test_result_that_cannot_vouch_for_a_range_is_kept_without_a_pass(self, result, range_start):
        rv.record_passed("b" * 40, HEAD_SHA)
        rv.keep_result(result, range_start, HEAD_SHA)
        assert rv.load_result(HEAD_SHA) == {**result, **({"range_start": range_start} if range_start else {})}
        if "blocking" in result:
            # 통과지만 어디서부터인지 모른다. 새 통과를 남기지 않을 뿐, 전에 남은 그 커밋의 통과는 그대로다.
            assert rv.PASSED_FILE.read_text().count(HEAD_SHA) == 1
        else:
            assert not rv.is_passed("b" * 40, HEAD_SHA)

    def test_dirty_worktree_is_not_cached(self, tmp_path, monkeypatch):
        monkeypatch.setattr(rv, "is_worktree_clean", lambda: False)
        work = tmp_path / "w"
        work.mkdir()
        runner, _ = _writer(work, {"codex": _result()})
        with patch.object(rv, "run_local", side_effect=runner):
            rv.run_review("main", tmp_path / "r.json", config=self.CONFIG, work_dir=work, only=["codex"])
        assert not rv.is_passed("b" * 40, HEAD_SHA)
        # 커밋 안 된 변경이 섞인 결과를 HEAD 커밋의 리뷰로 저장하면 PR 단계가 그 커밋의 결과로 믿는다
        assert rv.load_result(HEAD_SHA) is None

    def test_work_tree_review_that_began_with_uncommitted_changes_is_not_kept(self, tmp_path, monkeypatch):
        # 리뷰가 도는 동안 그 변경을 커밋해서 끝에는 작업 트리가 깨끗하다. 리뷰어가 본 것은 시작 때의 HEAD가 아니라 거기에
        # 커밋 안 된 변경이 얹힌 상태였다. 끝에만 확인하면 그 결과가 시작 때 HEAD의 리뷰로 남는다.
        work, state = tmp_path / "w", {"is_committed": False}
        work.mkdir()

        def runner(commands, timeout_sec):
            state["is_committed"] = True
            (work / "review-codex.raw.json").write_text(json.dumps(_result()))
            return {}

        monkeypatch.setattr(rv, "is_worktree_clean", lambda: state["is_committed"])
        with patch.object(rv, "run_local", side_effect=runner):
            merged = rv.run_review("main", tmp_path / "r.json", config=self.CONFIG, work_dir=work, only=["codex"])
        assert merged["blocking"] == 0
        assert rv.load_result(HEAD_SHA) is None and not rv.PASSED_FILE.exists()

    def test_work_tree_review_is_not_kept_when_the_commit_under_it_changed_meanwhile(self, tmp_path, monkeypatch):
        # 리뷰가 도는 동안 커밋이 더 붙었다(끝에는 깨끗하다). 리뷰어는 새 커밋까지 든 작업 트리를 봤을 수 있어,
        # 시작 때의 HEAD도 새 HEAD도 이 리뷰가 본 바로 그 커밋이라고 할 수 없다.
        later, heads = "e" * 40, iter([HEAD_SHA])
        monkeypatch.setattr(rv, "resolve_commit", lambda ref: next(heads, later) if ref == "HEAD" else "1" * 40)
        monkeypatch.setattr(rv, "is_ancestor", lambda ancestor, descendant: True)   # 기준은 조상이다. 막는 것은 HEAD가 바뀐 것이다
        assert self._review(tmp_path, [], head=None)["head"] == HEAD_SHA
        assert rv.load_result(HEAD_SHA) is None and rv.load_result(later) is None
        assert not rv.PASSED_FILE.exists()

    def test_review_of_a_given_commit_says_it_saw_committed_content_only(self, tmp_path):
        self._review(tmp_path, [_finding(priority=0)])
        assert json.loads((tmp_path / "r.json").read_text())["committed_only"] is True

    @pytest.mark.parametrize("clean_at_start,clean_at_end,expected", [
        (True, True, True),
        (False, False, False),   # 커밋되지 않은 변경을 봤다
        (False, True, False),    # 도는 동안 커밋했다: 리뷰어가 본 것은 시작 때 HEAD가 아니다
        (True, False, False),    # 도는 동안 고쳤다: 리뷰어가 무엇을 봤는지 말할 수 없다
    ])
    def test_work_tree_review_says_whether_it_saw_committed_content_only(self, tmp_path, monkeypatch, clean_at_start,
                                                                         clean_at_end, expected):
        # pre-push 게이트는 막힌 직전 결과의 head부터의 수정만 검증한다. 커밋되지 않은 변경이 섞인 리뷰를 이어받으면
        # 그 변경에 가려진 커밋의 결함을 어느 리뷰도 보지 않는다. 결과에 무엇을 봤는지 남겨 게이트가 가릴 수 있게 한다.
        states = iter([clean_at_start])
        monkeypatch.setattr(rv, "is_worktree_clean", lambda: next(states, clean_at_end))
        merged = self._review(tmp_path, [_finding(priority=0)], head=None)
        assert merged["committed_only"] is expected
        assert json.loads((tmp_path / "r.json").read_text())["committed_only"] is expected

    @pytest.mark.parametrize("previous_mark", [{"committed_only": False}, {}])
    def test_verify_review_does_not_vouch_for_a_first_review_that_saw_uncommitted_changes(self, tmp_path, previous_mark):
        # 검증 리뷰는 이전 head부터의 수정만 본다. 첫 리뷰가 커밋되지 않은 변경을 봤으면(또는 그것을 남기지 않은 옛 결과면)
        # 이번 리뷰가 커밋만 봤어도 그 사슬 전체는 커밋만 본 것이 아니다.
        merged = rv.merge({"codex": _result([_finding(priority=1, title="race in cache")], score=40)}, failed={})
        previous = {"base": "main", "base_commit": "1" * 40, "head": "a" * 40, **merged, **previous_mark}
        work = tmp_path / "w"
        work.mkdir()
        runner, _ = _writer(work, {"codex": {**_result(), "resolved": []}})
        with patch.object(rv, "run_local", side_effect=runner):
            again = rv.run_review("main", tmp_path / "r.json", config=self.CONFIG, work_dir=work, head=HEAD_SHA,
                                  previous=previous)
        assert again["committed_only"] is False

    @pytest.mark.parametrize("previous_mark", [{"committed_only": False}, {}])
    def test_verify_review_that_passes_after_an_uncommitted_first_review_leaves_no_pass(self, tmp_path, previous_mark):
        # 통과 기록이 남으면 pre-push는 리뷰를 건너뛴다. 첫 리뷰가 로컬 수정에 가려진 채 본 커밋이, 수정분만 본 검증 리뷰의
        # 통과로 push된다. 이런 사슬의 통과는 기록하지 않아, 커밋 전체를 보는 리뷰를 다시 거치게 한다.
        merged = rv.merge({"codex": _result([_finding(priority=1, title="race in cache")], score=40)}, failed={})
        previous = {"base": "main", "base_commit": "1" * 40, "head": "a" * 40, **merged, **previous_mark}
        work = tmp_path / "w"
        work.mkdir()
        runner, _ = _writer(work, {"codex": {**_result(), "resolved": [1]}})
        with patch.object(rv, "run_local", side_effect=runner), patch.object(rv, "keep_result") as keep:
            again = rv.run_review("main", tmp_path / "r.json", config=self.CONFIG, work_dir=work, head=HEAD_SHA,
                                  previous=previous)
        assert again["blocking"] == 0 and again["committed_only"] is False
        keep.assert_not_called()

    def test_verify_review_that_still_blocks_after_an_uncommitted_first_review_takes_the_pass_back(self, tmp_path):
        # 차단은 다르다. 범위가 무엇이든 이 커밋에서 고칠 것이 남았으므로 결과를 보관하고 예전 통과를 지운다(범위 없이).
        merged = rv.merge({"codex": _result([_finding(priority=1, title="race in cache")], score=40)}, failed={})
        previous = {"base": "main", "base_commit": "1" * 40, "head": "a" * 40, **merged, "committed_only": False}
        work = tmp_path / "w"
        work.mkdir()
        runner, _ = _writer(work, {"codex": {**_result(), "resolved": []}})
        with patch.object(rv, "run_local", side_effect=runner), patch.object(rv, "keep_result") as keep:
            again = rv.run_review("main", tmp_path / "r.json", config=self.CONFIG, work_dir=work, head=HEAD_SHA,
                                  previous=previous)
        assert again["blocking"] == 1
        assert [call.args[1:] for call in keep.call_args_list] == [("", HEAD_SHA)]
        # 범위는 모르지만 갈라진 곳은 안다. 그곳부터의 변경 내용을 막힌 것으로 남긴다.
        assert keep.call_args.kwargs["diverged_from"]

    def test_verify_review_of_a_committed_first_review_saw_committed_content_only(self, tmp_path):
        self._review(tmp_path, [_finding(priority=0)])
        previous = json.loads((tmp_path / "r.json").read_text())
        work = tmp_path / "w"
        runner, _ = _writer(work, {"codex": {**_result(), "resolved": [1]}})
        with patch.object(rv, "run_local", side_effect=runner):
            again = rv.run_review("main", tmp_path / "r.json", config=self.CONFIG, work_dir=work, head=HEAD_SHA,
                                  previous=previous)
        assert again["committed_only"] is True

    def test_own_work_dir_is_removed(self, tmp_path):
        def runner(commands, timeout_sec):
            for name, command in commands.items():
                raw = command.split("-o ")[1].split(" ")[0]
                Path(raw).write_text(json.dumps(_result()))
            return {}
        with patch.object(rv, "run_local", side_effect=runner):
            rv.run_review("main", tmp_path / "r.json", config=self.CONFIG, only=["codex"])
        assert [p.name for p in rv.REVIEW_DIR.iterdir() if p.name.startswith("run-")] == []


class TestFixPromptSameKind:
    def test_asks_to_fix_every_place_of_same_kind(self):
        merged = rv.merge({"claude": _result([_finding(priority=0)])}, failed={})
        assert "같은 종류의 문제가 있는 모든 자리" in rv.build_fix_prompt(merged, project="P")


class TestGit:
    def test_non_utf8_diff_does_not_crash(self, tmp_path, monkeypatch):
        run = lambda *a: subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True)
        run("init", "-q")
        run("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init")
        (tmp_path / "latin1.txt").write_bytes(b"caf\xe9\n")
        run("add", "latin1.txt")
        monkeypatch.setattr(rv, "ROOT", tmp_path)
        assert "latin1.txt" in rv._git("diff", "--cached")


class TestSharedDir:
    """통과 기록과 커밋별 결과는 worktree들이 함께 쓴다. 작업 폴더의 .review/는 worktree마다 따로다."""

    @staticmethod
    def _repo(tmp_path):
        root, worktree = tmp_path / "repo", tmp_path / "wt-a"
        root.mkdir()
        for args in (["init", "-q"],
                     ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "base"],
                     ["worktree", "add", "-q", str(worktree), "-b", "feat-a"]):
            subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)
        return root, worktree

    def test_main_folder_and_worktree_share_one_place(self, tmp_path):
        root, worktree = self._repo(tmp_path)
        assert rv.shared_dir(worktree) == rv.shared_dir(root) == (root / ".git").resolve() / "harness-review"

    def test_folder_that_is_not_a_repo_uses_its_own_review_dir(self, tmp_path):
        assert rv.shared_dir(tmp_path) == tmp_path / ".review"

    def test_passed_records_and_results_are_kept_in_the_shared_place(self):
        shared = rv.shared_dir(rv.ROOT)
        assert (REAL_PASSED_FILE, REAL_RESULTS_DIR) == (shared / "passed", shared / "results")

    def test_pass_recorded_in_a_worktree_is_seen_from_the_main_folder(self, tmp_path, monkeypatch):
        # worktree에서 리뷰를 통과한 phase를 메인 폴더에서 push하면 다시 리뷰하지 않는다.
        root, worktree = self._repo(tmp_path)
        base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True).stdout.strip()
        monkeypatch.setattr(rv, "ROOT", worktree)
        monkeypatch.setattr(rv, "PASSED_FILE", rv.shared_dir(worktree) / "passed")
        rv.record_passed(base, HEAD_SHA)
        monkeypatch.setattr(rv, "ROOT", root)
        monkeypatch.setattr(rv, "PASSED_FILE", rv.shared_dir(root) / "passed")
        assert rv.is_passed(base, HEAD_SHA)


class TestPassedSurvivesRebase:
    @staticmethod
    def _repo(tmp_path, monkeypatch):
        def git(*args):
            return subprocess.run(["git", *args], cwd=tmp_path, capture_output=True, text=True, check=True).stdout.strip()
        git("init", "-q")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "base")
        monkeypatch.setattr(rv, "ROOT", tmp_path)
        monkeypatch.setattr(rv, "PASSED_FILE", tmp_path / "passed")
        return git

    @staticmethod
    def _commit(git, tmp_path, name, text):
        (tmp_path / name).write_text(text)
        git("add", name)
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", name)
        return git("rev-parse", "HEAD")

    def test_rebased_range_with_same_diff_is_still_passed(self, tmp_path, monkeypatch):
        # rebase하면 커밋 해시가 모두 바뀐다. 변경 내용이 같으면 다시 리뷰하지 않는다.
        git = self._repo(tmp_path, monkeypatch)
        base = git("rev-parse", "HEAD")
        feature = self._commit(git, tmp_path, "f.py", "x = 1\n")
        rv.record_passed(base, feature)
        git("checkout", "-q", "-b", "other", base)
        new_base = self._commit(git, tmp_path, "unrelated.py", "y = 2\n")
        rebased = self._commit(git, tmp_path, "f.py", "x = 1\n")
        assert rv.is_passed(new_base, rebased)

    def test_taking_a_pass_back_also_drops_the_record_the_rebased_range_went_by(self, tmp_path, monkeypatch):
        # rebase 뒤의 커밋은 옛 커밋의 기록과 변경 내용이 같아 통과로 본다. 그 커밋이 차단으로 끝났는데 옛 기록이 남으면
        # 같은 diff라는 이유로 다시 통과가 된다.
        git = self._repo(tmp_path, monkeypatch)
        base = git("rev-parse", "HEAD")
        rv.record_passed(base, self._commit(git, tmp_path, "f.py", "x = 1\n"))
        git("checkout", "-q", "-b", "other", base)
        new_base = self._commit(git, tmp_path, "unrelated.py", "y = 2\n")
        rebased = self._commit(git, tmp_path, "f.py", "x = 1\n")
        assert rv.is_passed(new_base, rebased)
        rv.keep_result({"blocking": 1}, new_base, rebased)
        assert not rv.is_passed(new_base, rebased)

    def test_blocked_result_of_a_commit_outweighs_the_pass_its_diff_had_in_another_worktree(self, tmp_path, monkeypatch):
        # 다른 worktree에서 rebase 전 커밋이 같은 diff로 통과했다. 이 커밋을 조상이 아닌 기준으로 리뷰해 차단으로 끝나면
        # 범위를 몰라 keep_result는 빈 시작을 받고, 그 patch-id 기록은 남는다. 그 기록만으로 통과가 되면 막힌 커밋이 push된다.
        git = self._repo(tmp_path, monkeypatch)
        base = git("rev-parse", "HEAD")
        feature = self._commit(git, tmp_path, "f.py", "x = 1\n")
        rv.record_passed(base, feature)
        git("checkout", "-q", "-b", "other", base)
        new_base = self._commit(git, tmp_path, "unrelated.py", "y = 2\n")
        rebased = self._commit(git, tmp_path, "f.py", "x = 1\n")
        rv.keep_result({"blocking": 1}, "", rebased)
        assert not rv.is_passed(new_base, rebased)
        # 옛 커밋 자신의 통과는 그대로다. 막힌 것은 이 커밋의 결과다.
        assert rv.is_passed(base, feature)

    def test_blocked_change_does_not_pass_again_on_the_old_record_after_another_rebase(self, tmp_path, monkeypatch):
        # 막힌 커밋을 한 번 더 rebase하면 새 커밋에는 보관된 결과가 없다. 같은 diff의 옛 통과 기록만 보면 다시 통과가 된다.
        # 차단으로 끝난 리뷰가 갈라진 곳부터의 변경 내용(patch-id)을 막힌 것으로 남겨, 그 내용은 다른 커밋의 기록으로 통과하지 못한다.
        git = self._repo(tmp_path, monkeypatch)
        base = git("rev-parse", "HEAD")
        feature = self._commit(git, tmp_path, "f.py", "x = 1\n")
        rv.record_passed(base, feature)
        git("checkout", "-q", "-b", "other", base)
        new_base = self._commit(git, tmp_path, "unrelated.py", "y = 2\n")
        rebased = self._commit(git, tmp_path, "f.py", "x = 1\n")
        rv.keep_result({"blocking": 1}, "", rebased, diverged_from=new_base)
        git("checkout", "-q", "-b", "again", base)
        newer_base = self._commit(git, tmp_path, "more.py", "z = 3\n")
        rebased_again = self._commit(git, tmp_path, "f.py", "x = 1\n")
        assert not rv.is_passed(newer_base, rebased_again)
        # 옛 커밋 자신의 통과는 그대로다.
        assert rv.is_passed(base, feature)
        # 그 내용이 리뷰를 통과하면 막힌 표시도 풀린다.
        rv.keep_result({"blocking": 0}, newer_base, rebased_again)
        git("checkout", "-q", "-b", "third", base)
        third_base = self._commit(git, tmp_path, "third.py", "w = 4\n")
        assert rv.is_passed(third_base, self._commit(git, tmp_path, "f.py", "x = 1\n"))

    def test_commit_that_passes_after_being_blocked_is_passed_again(self, tmp_path, monkeypatch):
        git = self._repo(tmp_path, monkeypatch)
        base = git("rev-parse", "HEAD")
        rv.record_passed(base, self._commit(git, tmp_path, "f.py", "x = 1\n"))
        git("checkout", "-q", "-b", "other", base)
        new_base = self._commit(git, tmp_path, "unrelated.py", "y = 2\n")
        rebased = self._commit(git, tmp_path, "f.py", "x = 1\n")
        rv.keep_result({"blocking": 1}, "", rebased)
        rv.keep_result({"blocking": 0}, new_base, rebased)
        assert rv.is_passed(new_base, rebased)

    def test_changed_diff_after_rebase_is_not_passed(self, tmp_path, monkeypatch):
        git = self._repo(tmp_path, monkeypatch)
        base = git("rev-parse", "HEAD")
        rv.record_passed(base, self._commit(git, tmp_path, "f.py", "x = 1\n"))
        git("checkout", "-q", "-b", "other", base)
        assert not rv.is_passed(base, self._commit(git, tmp_path, "f.py", "x = 2\n"))

    def test_indent_only_change_is_not_passed(self, tmp_path, monkeypatch):
        # 파이썬은 들여쓰기가 뜻을 바꾼다. 공백을 지우고 비교하면 다른 코드를 통과로 본다.
        git = self._repo(tmp_path, monkeypatch)
        base = git("rev-parse", "HEAD")
        rv.record_passed(base, self._commit(git, tmp_path, "f.py", "if a:\n    x()\n    return 1\n"))
        git("checkout", "-q", "-b", "other", base)
        assert not rv.is_passed(base, self._commit(git, tmp_path, "f.py", "if a:\n    x()\nreturn 1\n"))

    def test_non_utf8_diff_does_not_crash(self, tmp_path, monkeypatch):
        git = self._repo(tmp_path, monkeypatch)
        base = git("rev-parse", "HEAD")
        (tmp_path / "latin1.txt").write_bytes(b"caf\xe9\n")
        git("add", "latin1.txt")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "latin1")
        head = git("rev-parse", "HEAD")
        rv.record_passed(base, head)
        assert rv.is_passed(base, head)
