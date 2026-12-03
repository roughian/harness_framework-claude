#!/usr/bin/env python3
"""
Harness Step Executor — phase 내 step을 순차 실행하고 자가 교정한다.
모든 step이 끝나면 교차 리뷰(scripts/review.py)로 검증하고 docs/PROGRESS.md에 기록한다.

Usage:
    python3 scripts/execute.py <phase-dir> [--push] [--no-review]
"""

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import types
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from typing import Optional

import config as cfg
import phase_marker
import review

ROOT = Path(__file__).resolve().parent.parent
SELECTION_MAX_AGE_DAYS = 7
SECONDS_PER_MINUTE = 60
LIMIT_PATTERN = re.compile(
    r"usage limit|limit reached|rate.?limit|\b429\b|(?:hit|reached) your(?: [\w'-]+){0,3} limit|out of (?:[\w-]+ )?usage", re.IGNORECASE
)


# claude 오류 결과의 구조화된 한도 필드(api_error_status·api_error). 문구보다 먼저 본다.
LIMIT_STATUS_CODES = (429, 529)
LIMIT_API_ERRORS = ("usage_limit_reached", "rate_limit", "overloaded")


def result_json(output: dict) -> dict:
    """`claude -p --output-format json`이 stdout에 낸 결과 객체. 없거나 JSON 객체가 아니면 빈 dict."""
    try:
        data = json.loads(output.get("stdout") or "")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def is_usage_limited(output: dict) -> bool:
    """worker가 사용량 한도로 멈췄는지. 성공한 응답 본문에 같은 단어가 있는 것은 무시한다."""
    text = output.get("stdout") or ""
    data = result_json(output)
    if output["exitCode"] == 0 and not data.get("is_error"):
        return False
    if data.get("api_error_status") in LIMIT_STATUS_CODES or data.get("api_error") in LIMIT_API_ERRORS:
        return True
    return bool(LIMIT_PATTERN.search(text + (output.get("stderr") or "")))


def _clock() -> float:
    return time.monotonic()


def _today() -> date:
    return date.today()


@contextlib.contextmanager
def progress_indicator(label: str):
    """터미널 진행 표시기. with 문으로 사용하며 .elapsed 로 경과 시간을 읽는다."""
    frames = "◐◓◑◒"
    stop = threading.Event()
    t0 = time.monotonic()

    def _animate():
        idx = 0
        while not stop.wait(0.12):
            sec = int(time.monotonic() - t0)
            sys.stderr.write(f"\r{frames[idx % len(frames)]} {label} [{sec}s]")
            sys.stderr.flush()
            idx += 1
        sys.stderr.write("\r" + " " * (len(label) + 20) + "\r")
        sys.stderr.flush()

    th = threading.Thread(target=_animate, daemon=True)
    th.start()
    info = types.SimpleNamespace(elapsed=0.0)
    try:
        yield info
    finally:
        stop.set()
        th.join()
        info.elapsed = time.monotonic() - t0


class StepExecutor:
    """Phase 디렉토리 안의 step들을 순차 실행하는 하네스."""

    MAX_RETRIES = 3
    # 첫 리뷰 뒤 '수정 → 검증 리뷰(수정분만)'를 최대 몇 번 돌지. 넘으면 blocked로 두고 사람이 판단한다.
    MAX_REVIEW_FIX_ROUNDS = review.MAX_VERIFY_ROUNDS
    FEAT_MSG = "feat({phase}): step {num} — {name}"
    CHORE_MSG = "chore({phase}): step {num} output"
    FIX_MSG = "fix({phase}): address review findings"
    # 고정 AC 경로를 git에 넘길 때 앞에 붙인다. 경로를 적힌 글자 그대로 맞춘다. 없으면 `[id].test.tsx` 같은 이름의
    # [ ] * ? 를 git이 패턴으로 읽어 다른 파일(`i.test.tsx`)을 가리키고 정작 그 파일은 보지 않는다.
    LITERAL_PATHS = ("--literal-pathspecs",)
    PROGRESS_REL = "docs/PROGRESS.md"
    PUSH_BLOCKED_RISK_LEVELS = ("high", "critical")
    TIMEOUT_EXIT_CODE = -1
    # 사용량 한도: 5분부터 두 배씩 최대 30분 간격으로, 합계 timeouts_sec.limit_wait(기본 6시간)까지 기다린다.
    LIMIT_WAIT_FIRST_SEC = 300
    LIMIT_WAIT_MAX_SEC = 1800
    LIMIT_WAIT_TOTAL_DEFAULT_SEC = 21600
    SETTLED_STATUSES = ("completed", "blocked", "error")
    AC_OUTPUT_TAIL_CHARS = 2000
    MS_PER_SEC = 1000
    COST_DECIMALS = 4
    # 리뷰 게이트가 도는 동안의 누적 리뷰 비용을 두는 index.json 키(_save_review_cost).
    REVIEW_COST_KEY = "review_cost_usd"
    # 이 phase가 사용량 한도에서 기다린 시간(초)을 두는 키. index.json(phase 합계)과 steps[].usage(step별)에 쓴다.
    LIMIT_WAIT_KEY = "limit_wait_sec"
    # 리뷰 수정 세션을 시작한 커밋을 적어 두는 파일 이름(git 폴더 안, {phase}는 phase 폴더 이름). 세션이 고정 AC에서
    # 바꾼 것을 되돌렸음을 확인하면 지운다. 남아 있으면 그 세션은 뒷정리 없이 끝난 것이다(세션 도중 execute.py가 죽었거나,
    # 되돌릴 수 없는 새 파일이 남았다). 실행 표시처럼 git 폴더에 둔다: 작업 폴더에 두면 `git add -A`에 실려 커밋된다.
    FIX_SESSION_FILE = "harness-fix-session-{phase}"
    # 고정 AC 기준 커밋(ac_base)을 index.json과 함께 적어 두는 파일 이름(git 폴더 안). index.json은 worker와 수정 세션이
    # 고치는 파일이라, 거기 적힌 기준만 믿으면 세션이 AC 커맨드를 고쳐 커밋하고 기준을 그 커밋으로 옮길 수 있다.
    AC_BASE_FILE = "harness-ac-base-{phase}"
    TZ = timezone(timedelta(hours=9))
    # worker가 status를 바꾸지 않고 끝났을 때의 기본 에러 문구.
    NO_STATUS_MESSAGE = "Step did not update status"
    # 지금 도는 worker 세션의 재시도 단계와 step이 정한 effort(cfg.worker_role). step 재시도 동안만 정해지고
    # 그 밖의 세션(리뷰 수정)은 기본 역할로 돈다.
    _worker_level = 0
    _worker_effort = None

    def __init__(self, phase_dir_name: str, *, auto_push: bool = False, review_enabled: bool = True):
        self._root = str(ROOT)
        self._phases_dir = ROOT / "phases"
        self._phase_dir = self._phases_dir / phase_dir_name
        self._phase_dir_name = phase_dir_name
        self._top_index_file = self._phases_dir / "index.json"
        self._auto_push = auto_push
        self._review_enabled = review_enabled
        self._base_branch = "main"
        self._config = cfg.load_config()

        if not self._phase_dir.is_dir():
            print(f"ERROR: {self._phase_dir} not found")
            sys.exit(1)

        self._index_file = self._phase_dir / "index.json"
        if not self._index_file.exists():
            print(f"ERROR: {self._index_file} not found")
            sys.exit(1)

        idx = self._read_json(self._index_file)
        self._project = idx.get("project", "project")
        self._phase_name = idx.get("phase", phase_dir_name)
        self._total = len(idx["steps"])

    def run(self):
        self._print_header()
        with self._running_marker():
            self._check_blockers()
            self._checkout_branch()
            self._ensure_created_at()
            self._execute_all_steps()
            review_result = self._review_phase() if self._review_enabled else None
            self._finalize(review_result)

    @contextlib.contextmanager
    def _running_marker(self):
        """도는 동안만 실행 표시를 둔다. run_phases.py가 이것으로 돌고 있는 phase와 죽은 채 남은 worktree를 가른다."""
        root = Path(self._root)
        phase_marker.write(root, self._phase_dir_name, os.getpid())
        try:
            yield
        finally:
            phase_marker.clear(root, self._phase_dir_name)

    # --- timestamps ---

    def _stamp(self) -> str:
        return datetime.now(self.TZ).strftime("%Y-%m-%dT%H:%M:%S%z")

    # --- JSON I/O ---

    @staticmethod
    def _read_json(p: Path) -> dict:
        return json.loads(p.read_text(encoding="utf-8"))

    @staticmethod
    def _write_json(p: Path, data: dict):
        p.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    # --- git ---

    def _run_git(self, *args) -> subprocess.CompletedProcess:
        cmd = ["git"] + list(args)
        # git pre-push 리뷰를 건너뛴다. phase 끝의 리뷰 게이트가 같은 일을 한다.
        env = {**os.environ, "HARNESS_SKIP_GIT_REVIEW": "1"}
        return subprocess.run(cmd, cwd=self._root, capture_output=True, text=True, env=env)

    def _checkout_branch(self):
        branch = f"feat-{self._phase_name}"

        r = self._run_git("rev-parse", "--abbrev-ref", "HEAD")
        if r.returncode != 0:
            print(f"  ERROR: git을 사용할 수 없거나 git repo가 아닙니다.")
            print(f"  {r.stderr.strip()}")
            sys.exit(1)

        current = r.stdout.strip()
        index = self._read_json(self._index_file)
        if current == branch:
            # 재실행: 최초 실행 때 기록한 base로 리뷰해야 phase 전체 diff를 본다.
            self._base_branch = index.get("base_branch", self._base_branch)
            return
        self._base_branch = current
        index.setdefault("base_branch", current)
        self._write_json(self._index_file, index)

        r = self._run_git("rev-parse", "--verify", branch)
        r = self._run_git("checkout", branch) if r.returncode == 0 else self._run_git("checkout", "-b", branch)

        if r.returncode != 0:
            print(f"  ERROR: 브랜치 '{branch}' checkout 실패.")
            print(f"  {r.stderr.strip()}")
            print(f"  Hint: 변경사항을 stash하거나 commit한 후 다시 시도하세요.")
            sys.exit(1)

        print(f"  Branch: {branch}")

    def _commit_step(self, step_num: int, step_name: str):
        output_rel = f"phases/{self._phase_dir_name}/step{step_num}-output.json"
        index_rel = f"phases/{self._phase_dir_name}/index.json"

        self._run_git("add", "-A")
        self._run_git("reset", "HEAD", "--", output_rel)
        self._run_git("reset", "HEAD", "--", index_rel)

        if self._run_git("diff", "--cached", "--quiet").returncode != 0:
            msg = self.FEAT_MSG.format(phase=self._phase_name, num=step_num, name=step_name)
            r = self._run_git("commit", "-m", msg)
            if r.returncode == 0:
                print(f"  Commit: {msg}")
            else:
                print(f"  WARN: 코드 커밋 실패: {r.stderr.strip()}")

        self._run_git("add", "-A")
        if self._run_git("diff", "--cached", "--quiet").returncode != 0:
            msg = self.CHORE_MSG.format(phase=self._phase_name, num=step_num)
            r = self._run_git("commit", "-m", msg)
            if r.returncode != 0:
                print(f"  WARN: housekeeping 커밋 실패: {r.stderr.strip()}")

    # --- top-level index ---

    def _update_top_index(self, status: str):
        if not self._top_index_file.exists():
            return
        top = self._read_json(self._top_index_file)
        ts = self._stamp()
        for phase in top.get("phases", []):
            if phase.get("dir") == self._phase_dir_name:
                phase["status"] = status
                ts_key = {"completed": "completed_at", "error": "failed_at", "blocked": "blocked_at"}.get(status)
                if ts_key:
                    phase[ts_key] = ts
                break
        self._write_json(self._top_index_file, top)

    # --- context ---
    # 프로젝트 규칙·문서는 claude가 CLAUDE.md(@import 포함)를 직접 로드하므로 프롬프트에 주입하지 않는다.

    @staticmethod
    def _build_step_context(index: dict) -> str:
        lines = [
            f"- Step {s['step']} ({s['name']}): {s['summary']}"
            for s in index["steps"]
            if s["status"] == "completed" and s.get("summary")
        ]
        if not lines:
            return ""
        return "## 이전 Step 산출물\n\n" + "\n".join(lines) + "\n\n"

    def _build_preamble(self, step_context: str, prev_error: Optional[str] = None) -> str:
        commit_example = self.FEAT_MSG.format(
            phase=self._phase_name, num="N", name="<step-name>"
        )
        minutes = self._config["timeouts_sec"]["step"] // SECONDS_PER_MINUTE
        retry_section = ""
        if prev_error:
            retry_section = (
                f"\n## ⚠ 이전 시도 실패 — 아래 에러를 반드시 참고하여 수정하라\n\n"
                f"{prev_error}\n\n---\n\n"
            )
        return (
            f"당신은 {self._project} 프로젝트의 개발자입니다. 아래 step을 수행하세요.\n\n"
            f"{step_context}{retry_section}"
            f"## 작업 규칙\n\n"
            f"1. 이전 step에서 작성된 코드를 확인하고 일관성을 유지하라.\n"
            f"2. 이 step에 명시된 작업만 수행하라. 추가 기능이나 파일을 만들지 마라.\n"
            f"3. 기존 테스트를 깨뜨리지 마라.\n"
            f"4. AC(Acceptance Criteria) 검증을 직접 실행하라.\n"
            f"5. /phases/{self._phase_dir_name}/index.json의 해당 step status를 업데이트하라:\n"
            f"   - AC 통과 → \"completed\" + \"summary\" 필드에 이 step의 산출물을 한 줄로 요약\n"
            f"   - {self.MAX_RETRIES}회 수정 시도 후에도 실패 → \"error\" + \"error_message\" 기록\n"
            f"   - 사용자 개입이 필요한 경우 (API 키, 인증, 수동 설정 등) → \"blocked\" + \"blocked_reason\" 기록 후 즉시 중단\n"
            f"6. 재시도 끝에 고친 실수가 있으면 원인→규칙 한 줄을 docs/LESSONS.md에 추가하라 "
            f"(형식: `- [YYYY-MM-DD] 규칙. 원인: … (출처: {self._phase_name}/step N) [키: 관련 경로나 단어, …]`).\n"
            f"7. 모든 변경사항을 커밋하라:\n"
            f"   {commit_example}\n\n"
            f"## 끝내는 기준\n\n"
            f"AC가 통과하면 그 자리에서 status를 기록하고 커밋한 뒤 끝내라. 그 뒤에 범위 밖 개선, 추가 리팩터링, "
            f"같은 검증의 되풀이로 시간을 쓰지 마라. 이 세션의 제한 시간은 {minutes}분이다. 넘기면 끊기고, "
            f"다음 시도가 남은 일을 이어받는다.\n\n---\n\n"
        )

    # --- Claude 호출 ---

    @staticmethod
    def _role_label(role: dict) -> str:
        return f"{role.get('model') or 'CLI 기본'} ({role.get('effort') or '기본 effort'})"

    @contextlib.contextmanager
    def _worker_at(self, level: int, effort: Optional[str] = None):
        """이 블록 안에서 띄우는 worker 세션만 재시도 단계 level, step이 정한 effort로 돈다."""
        self._worker_level, self._worker_effort = level, effort
        try:
            yield
        finally:
            self._worker_level, self._worker_effort = 0, None

    def _current_role(self) -> dict:
        return cfg.worker_role(self._config, self._worker_level, self._worker_effort)

    def _worker_command(self, role: dict, prompt: str) -> list:
        """worker 세션 명령. 사용자의 개인 MCP 서버는 붙이지 않고 프로젝트의 .mcp.json만 쓴다.
        프롬프트는 값이 하나인 옵션(--output-format) 뒤에 둔다. 값을 여러 개 받는 옵션(--mcp-config 등) 바로 뒤에 두면
        그 옵션의 값으로 읽힌다."""
        cmd = ["claude", "-p", *cfg.permission_args(role), *cfg.claude_args(role), "--strict-mcp-config"]
        project_mcp = Path(self._root) / ".mcp.json"
        if project_mcp.exists():
            cmd += ["--mcp-config", str(project_mcp)]
        return cmd + ["--output-format", "json", prompt]

    def _run_claude(self, prompt: str) -> subprocess.CompletedProcess:
        """worker 역할 모델로 claude를 실행한다. 타임아웃은 예외 대신 실패 결과로 돌려준다."""
        timeout = self._config["timeouts_sec"]["step"]
        cmd = self._worker_command(self._current_role(), prompt)
        try:
            # stdin을 닫는다. 물려받은 stdin이 터미널이 아니면 claude -p가 입력을 기다리고, 들어온 내용을 프롬프트에 붙인다.
            return subprocess.run(cmd, cwd=self._root, capture_output=True, text=True, timeout=timeout,
                                  stdin=subprocess.DEVNULL, env=cfg.child_env())
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(cmd, self.TIMEOUT_EXIT_CODE, "", f"timeout after {timeout}s")

    # --- 사용량·권한 거부 ---

    def _record_usage(self, step_num: int, output: dict, role: dict):
        """worker를 한 번 띄울 때마다 claude 결과의 비용·턴·시간을 step에 더한다(attempts는 띄운 횟수).
        effort·모델을 바꿨을 때 무엇이 달라졌는지 재는 근거다. 비용은 claude가 목록가로 계산한 추정값이다.
        결과 없이 끝난 실행(시간 초과)도 횟수에 넣고, 시간은 직접 잰 값(elapsed_sec)을 쓴다. 0초로 두면
        제한 시간을 다 쓴 step이 가장 빨리 끝난 것처럼 보인다."""
        data = result_json(output)
        steps = self._read_json(self._index_file)["steps"]
        before = next(s for s in steps if s["step"] == step_num).get("usage", {})
        self._set_step(step_num, usage={
            **before,
            "attempts": before.get("attempts", 0) + 1,
            "cost_usd": round(before.get("cost_usd", 0) + (data.get("total_cost_usd") or 0), self.COST_DECIMALS),
            "turns": before.get("turns", 0) + (data.get("num_turns") or 0),
            "duration_sec": before.get("duration_sec", 0) + ((data.get("duration_ms") or 0) // self.MS_PER_SEC
                                                             or output.get("elapsed_sec", 0)),
            "model": role.get("model") or "",
            "effort": role.get("effort") or "",
        })

    @staticmethod
    def _usage_note(usage: dict) -> str:
        return f" · ${usage['cost_usd']:.2f} · {usage['turns']}턴" if usage.get("turns") else ""

    def _with_detail(self, note: str, err_msg: str) -> str:
        """시간 초과 안내 뒤에 무엇이 안 됐는지(AC 실패 출력 등)를 붙인다. 기본 문구뿐이면 붙일 것이 없다."""
        return note if err_msg == self.NO_STATUS_MESSAGE else f"{note}\n{err_msg}"

    def _timeout_note(self, err_msg: str) -> str:
        """시간 초과로 끊긴 시도 뒤에 다음 시도(worker)가 받을 글. 끊긴 줄도, 남은 변경이 있는 줄도 모르면 처음부터 다시 한다."""
        minutes = self._config["timeouts_sec"]["step"] // SECONDS_PER_MINUTE
        return self._with_detail(
            f"직전 시도는 제한 시간 {minutes}분을 넘겨 끊겼다. 그 시도가 남긴 변경이 작업 트리에 있다. "
            "처음부터 다시 하지 말고 `git status`와 `git diff`로 어디까지 됐는지 확인한 뒤 남은 일만 끝내라.", err_msg)

    def _timeout_fact(self, err_msg: str) -> str:
        """마지막 시도가 시간 초과로 끝났을 때 사람이 읽을 글. 이때 남은 변경은 step 커밋에 담긴다(_commit_step)."""
        minutes = self._config["timeouts_sec"]["step"] // SECONDS_PER_MINUTE
        return self._with_detail(
            f"마지막 시도가 제한 시간 {minutes}분을 넘겨 끊겼다. 그때까지의 변경은 이 step의 커밋에 들어 있다.", err_msg)

    @staticmethod
    def _denial_hint(output: dict) -> str:
        """권한 모드가 막은 도구 호출이 있으면 다음 시도와 사람에게 알릴 글. 없으면 빈 문자열."""
        denials = [d for d in result_json(output).get("permission_denials") or [] if isinstance(d, dict)]
        if not denials:
            return ""
        tools = ", ".join(dict.fromkeys(str(d.get("tool_name", "?")) for d in denials))
        return (f"\n권한 문제로 거부된 도구 호출 {len(denials)}건({tools}). 같은 호출을 되풀이하지 말고 다른 방법을 써라. "
                "그 호출 없이는 끝낼 수 없으면 blocked로 기록하라"
                "(사람이 harness.config.json의 roles.worker.permission_mode나 허용 규칙을 정한다).")

    def _invoke_claude(self, step: dict, preamble: str) -> dict:
        step_num, step_name = step["step"], step["name"]
        step_file = self._phase_dir / f"step{step_num}.md"

        if not step_file.exists():
            print(f"  ERROR: {step_file} not found")
            sys.exit(1)

        step_text = step_file.read_text()
        lessons = review.relevant_lessons([step_text], Path(self._root) / "docs" / "LESSONS.md")
        started = _clock()
        result = self._run_claude(preamble + review.lessons_section("지켜야 할 LESSONS", lessons)
                                  + self._fixed_ac_section(step) + step_text)
        elapsed = int(_clock() - started)

        if result.returncode != 0:
            print(f"\n  WARN: Claude가 비정상 종료됨 (code {result.returncode})")
            if result.stderr:
                print(f"  stderr: {result.stderr[:500]}")

        output = {
            "step": step_num, "name": step_name,
            "exitCode": result.returncode,
            "stdout": result.stdout, "stderr": result.stderr,
            # 이 실행이 실제로 걸린 시간. 시간 초과로 끊긴 실행은 claude의 결과(duration_ms)가 없다.
            "elapsed_sec": elapsed,
        }
        out_path = self._phase_dir / f"step{step_num}-output.json"
        with open(out_path, "w") as f:
            json.dump(output, f, indent=2, ensure_ascii=False)
        # 띄울 때마다 여기서 센다. 한도로 끊겼다가 다시 돈 실행은 마지막 결과만 호출부로 돌아가므로, 거기서 세면 앞의 것이 빠진다.
        self._record_usage(step_num, output, self._current_role())

        return output

    def _invoke_until_unlimited(self, step: dict, preamble: str) -> dict:
        """사용량 한도에 걸리면 기다렸다가 같은 시도를 다시 한다. 재시도 횟수는 쓰지 않는다.
        worker가 step을 마무리(completed·blocked·error)한 뒤 한도로 끝났으면 다시 돌리지 않는다."""
        return self._wait_out_limit(lambda: self._invoke_claude(step, preamble),
                                    lambda: self._step_status(step["step"]) in self.SETTLED_STATUSES,
                                    step_num=step["step"])

    def _step_status(self, step_num: int) -> str:
        steps = self._read_json(self._index_file)["steps"]
        return next(s.get("status", "pending") for s in steps if s["step"] == step_num)

    @staticmethod
    def _output(result: subprocess.CompletedProcess) -> dict:
        return {"exitCode": result.returncode, "stdout": result.stdout, "stderr": result.stderr}

    def _note_limit_wait(self, seconds: int, step_num: Optional[int] = None):
        """사용량 한도에서 기다린 시간을 phase 합계에, step을 돌리던 중이면 그 step의 usage에도 더한다.
        동시에 돌리는 phase 수(parallel.max_worktrees)를 올릴지 내릴지를 정하는 근거다."""
        index = self._read_json(self._index_file)
        index[self.LIMIT_WAIT_KEY] = index.get(self.LIMIT_WAIT_KEY, 0) + seconds
        for s in index["steps"]:
            if s["step"] == step_num:
                usage = s.setdefault("usage", {})
                usage[self.LIMIT_WAIT_KEY] = usage.get(self.LIMIT_WAIT_KEY, 0) + seconds
        self._write_json(self._index_file, index)

    def _wait_out_limit(self, run, is_settled=lambda: False, step_num: Optional[int] = None) -> dict:
        total = self._config["timeouts_sec"].get("limit_wait", self.LIMIT_WAIT_TOTAL_DEFAULT_SEC)
        delay, waited = self.LIMIT_WAIT_FIRST_SEC, 0
        while True:
            output = run()
            if not is_usage_limited(output) or waited >= total or is_settled():
                return output
            pause = min(delay, total - waited)
            print(f"  ⏳ 사용량 한도 — {pause // 60}분 기다린 뒤 같은 시도를 다시 합니다 (누적 {waited // 60}분)")
            time.sleep(pause)
            waited += pause
            self._note_limit_wait(pause, step_num)
            delay = min(delay * 2, self.LIMIT_WAIT_MAX_SEC)

    # --- 고정 AC ---
    # step에 ac(커맨드)·ac_files(오케스트레이터가 미리 쓴 인수 테스트)가 있으면 worker의 자기 보고보다 이 결과를 믿는다.

    def _fixed_ac_section(self, step: dict) -> str:
        """step 프롬프트의 고정 AC 절. 이 step의 ac_files와, 목록에 없는 인수 테스트가 있는 설정의 fixed_ac_paths를 알린다.
        뒤의 것을 알리지 않으면 worker가 그 폴더에 파일을 만들거나 고쳐도 step은 끝나고, 다 돈 뒤에야 --watch가
        '고정 AC를 바꿨다'며 그 phase를 합치지 않는다."""
        files = step.get("ac_files") or []
        folders = cfg.fixed_ac_paths(self._config)
        if not files and not folders:
            return ""
        section = "## 고정 AC\n\n오케스트레이터가 미리 쓴 인수 테스트다. 고치지 마라.\n"
        if files:
            section += ("execute.py가 끝난 뒤 AC를 직접 다시 돌리고 이 파일이 바뀌었는지 확인한다.\n"
                        + "".join(f"- {f}\n" for f in files))
        if folders:
            section += ("아래 경로의 다른 파일도 인수 테스트다. 고치거나 그 아래에 새 파일을 만들지 마라"
                        "(이 경로를 바꾼 phase는 사람이 확인하기 전에는 합쳐지지 않는다).\n" + "".join(f"- {f}\n" for f in folders))
        return section + "\n"

    def _ac_base(self) -> str:
        """고정 AC 비교 기준 커밋(phase의 시작). phase 첫 실행 때 한 번만 정해 index.json과 git 폴더(AC_BASE_FILE)에 남긴다.
        실행마다 HEAD로 잡으면 앞 실행·앞 step에서 커밋된 AC 수정이 새 기준이 되어 검출되지 않는다.
        둘이 다르면 git 폴더의 것을 쓰고 index.json을 그것으로 되돌린다: index.json은 세션이 고칠 수 있는 파일이다.
        git 폴더에 없으면(이 기록을 남기기 전에 시작한 phase, 새로 받은 저장소) index.json의 것을 이어받는다."""
        kept_file = self._git_dir_file(self.AC_BASE_FILE)
        kept = self._read_kept(kept_file)
        index = self._read_json(self._index_file)
        written = index.get("ac_base")
        base = kept or written or self._run_git("rev-parse", "HEAD").stdout.strip()
        if written != base:
            if written:
                print(f"  ! index.json의 ac_base({written[:7]})가 처음 기록({base[:7]})과 달라 처음 기록으로 되돌렸다")
            index["ac_base"] = base
            self._write_json(self._index_file, index)
        if kept_file and base and not kept:
            kept_file.write_text(f"{base}\n")
        return base

    def _ac_base_reset_hint(self) -> str:
        """기준 커밋을 다시 잡게 하는 방법. 두 기록을 모두 지워야 한다(git 폴더의 것이 있으면 그것을 쓴다)."""
        kept_file = self._git_dir_file(self.AC_BASE_FILE)
        return "index.json의 ac_base를 지우고" + (f"(git 폴더의 {kept_file}도 지운다)" if kept_file else "") + " 다시 실행"

    def _start_steps(self) -> tuple:
        """phase 시작 커밋(_ac_base)의 index.json에 적힌 step 목록을 (목록, 읽지 못한 이유)로 돌려준다. 그 커밋에
        index.json이 없으면(phase 정의를 커밋하지 않고 시작했다) 목록은 None이고 이유는 빈 문자열이다.
        AC 커맨드와 ac_files는 여기서 읽는다. 작업 폴더의 index.json은 worker와 수정 세션이 고치는 파일이라, 거기서 읽으면
        판정받는 쪽이 자기를 판정할 커맨드를 좁히거나 지울 수 있다(run_phases.fixed_ac_of도 시작 커밋에서 읽는다)."""
        base = self._ac_base()
        spec = f"{base}:phases/{self._phase_dir_name}/index.json"
        if self._run_git("cat-file", "-e", spec).returncode != 0:
            if base and self._run_git("cat-file", "-e", f"{base}^{{commit}}").returncode == 0:
                return None, ""
            return None, f"기준 커밋({base[:7] or '기록 없음'})을 git에서 찾지 못했다"
        r = self._run_git("show", spec)
        try:
            steps = json.loads(r.stdout)["steps"] if r.returncode == 0 else None
        except (ValueError, KeyError, TypeError):
            steps = None
        if not (isinstance(steps, list) and all(isinstance(s, dict) and "step" in s for s in steps)):
            return None, f"기준 커밋({base[:7]})의 phases/{self._phase_dir_name}/index.json을 읽지 못했다"
        return steps, ""

    def _fixed_steps(self, steps: list) -> tuple:
        """steps(작업 폴더의 index.json에서 읽은 것)에 시작 커밋의 고정 AC를 덮어 (목록, 에러)로 돌려준다.
        AC는 더할 수는 있어도 바꾸거나 뺄 수는 없다: 시작 커밋에 ac가 있던 step은 그 커맨드로 판정하고, ac_files는 두 목록을
        합친다. 시작 커밋에 없던 AC(그 뒤 오케스트레이터가 더한 것)는 판정을 느슨하게 하지 못하니 그대로 쓴다. 시작 커밋에
        있던 step을 목록에서 지웠어도 그 AC는 남긴다. 시작 커밋을 읽지 못하면 지금 목록의 AC로 판정하지 않고 에러를 낸다."""
        start, error = self._start_steps()
        if error:
            return steps, f"고정 AC를 정한 {error}. AC를 고친 세션의 커맨드로 판정하지 않으려고 멈췄다. 저장소 상태를 확인한 뒤 다시 실행한다"
        if start is None:
            listed = [str(s["step"]) for s in steps if s.get("ac") or s.get("ac_files")]
            if not listed:
                return steps, None
            return steps, (f"phases/{self._phase_dir_name}/index.json이 기준 커밋({self._ac_base()[:7]})에 없어 step "
                           f"{', '.join(listed)}의 AC가 고정되지 않았다. index.json을 커밋하고 {self._ac_base_reset_hint()}")
        at_start = {s["step"]: s for s in start}
        merged = []
        for step in steps:
            fixed = at_start.get(step["step"]) or {}
            files = list(dict.fromkeys([*(fixed.get("ac_files") or []), *(step.get("ac_files") or [])]))
            merged.append({**step, **({"ac": fixed["ac"]} if fixed.get("ac") else {}),
                           **({"ac_files": files} if files else {})})
        present = {step["step"] for step in steps}
        return merged + [s for s in start if s["step"] not in present and (s.get("ac") or s.get("ac_files"))], None

    def _ac_red_before_work(self, step: dict) -> bool:
        """worker를 부르기 전에 고정 AC가 실패하는지. step마다 처음 한 번만 재서 index.json에 남긴다.
        처음부터 통과하는 AC는 worker가 아무것도 하지 않아도 통과하므로 그 통과를 완료의 근거(체크포인트)로 쓸 수 없다.
        재실행 때는 앞 실행이 남긴 코드로 AC가 이미 통과할 수 있어, 다시 재지 않고 처음 값을 쓴다."""
        if not step.get("ac"):
            return False
        current = next(s for s in self._read_json(self._index_file)["steps"] if s["step"] == step["step"])
        if "ac_red_before" in current:
            return current["ac_red_before"]
        is_red = self._run_ac(step) is not None
        self._set_step(step["step"], ac_red_before=is_red)
        if not is_red:
            print(f"  ! Step {step['step']}: 고정 AC가 작업 전부터 통과합니다. AC 통과만으로는 완료로 보지 않습니다")
        return is_red

    def _uncommitted_ac_files(self, step: dict, base: str) -> list:
        return [f for f in step.get("ac_files") or [] if self._run_git("cat-file", "-e", f"{base}:{f}").returncode != 0]

    def _restore_ac_files(self, step: dict, base: str) -> Optional[str]:
        """worker가 AC 파일을 고쳤으면 기준 커밋으로 되돌리고 에러를 돌려준다."""
        files = step.get("ac_files") or []
        if not files or self._run_git(*self.LITERAL_PATHS, "diff", "--quiet", base, "--", *files).returncode == 0:
            return None
        if self._run_git(*self.LITERAL_PATHS, "checkout", base, "--", *files).returncode != 0:
            return f"고정 AC 파일이 바뀌었는데 되돌리지 못했다: {', '.join(files)}. 사람이 확인해야 한다."
        return f"고정 AC 파일을 고쳤다(되돌림): {', '.join(files)}. AC 파일은 그대로 두고 구현을 고쳐라."

    # step이 끝난 뒤에 코드를 바꾸는 길(리뷰 수정 세션, 막힌 뒤 사람이 한 수정)도 step과 같은 기준을 지난다: 고정 AC는
    # 그대로이고 AC 커맨드가 통과한다. step의 커밋만 이 기준을 지나면, 그 뒤의 수정이 AC를 느슨하게 고치거나 깨뜨린 채
    # 검증 리뷰만 통과해 완료가 된다(리뷰어는 읽기 전용이라 AC를 돌려 보지 못한다).

    def _phase_fixed_steps(self) -> list:
        """이 phase의 모든 step에 시작 커밋의 고정 AC를 덮은 목록(_fixed_steps). 그것을 모르면 phase를 막는다."""
        steps, error = self._fixed_steps(self._read_json(self._index_file)["steps"])
        if error:
            self._block_phase(f"review: {error}")
        return steps

    def _fixed_ac_paths(self) -> list:
        """이 phase의 고정 AC 경로: 모든 step의 ac_files와, 목록에 없는 인수 테스트가 있는 설정의 fixed_ac_paths."""
        listed = [f for s in self._phase_fixed_steps() for f in s.get("ac_files") or []]
        return list(dict.fromkeys(listed + cfg.fixed_ac_paths(self._config)))

    def _fixed_ac_listing(self, *args) -> list:
        """고정 AC 경로를 묻는 git 명령을 돌려, NUL로 나뉜 출력을 목록으로 돌려준다. git이 실패하면 phase를 막는다.
        실패를 빈 목록으로 읽으면 '바뀐 것 없음'이 되어, 확인하지 못한 채 되돌리기를 건너뛰고 세션 기록을 지운다."""
        r = self._run_git(*self.LITERAL_PATHS, *args)
        if r.returncode != 0:
            detail = (r.stderr or "").strip().splitlines()
            self._block_phase(f"review: 고정 AC가 그대로인지 git으로 확인하지 못했다(git {args[0]}: "
                              f"{detail[0] if detail else '실패'}). 파일과 기록은 그대로 두었다. 저장소 상태를 확인한 뒤 다시 실행한다")
        return [field for field in r.stdout.split("\0") if field]

    def _uncommitted_in(self, paths: list) -> list:
        """paths 아래의 커밋되지 않은 변경을 (상태 두 글자, 경로) 목록으로. 고친 파일, 지운 파일, 새 파일이 모두 들어간다."""
        if not paths:
            return []
        # --no-renames: 이름을 바꾼 것은 지움과 새 파일로 따로 낸다(한 줄에 경로가 둘 오지 않는다). -z: 경로를 꾸미지 않는다.
        entries = self._fixed_ac_listing("status", "--porcelain", "--untracked-files=all", "--no-renames", "-z", "--", *paths)
        return [(entry[:2], entry[3:]) for entry in entries]

    def _failed_acs(self) -> list:
        """모든 step의 AC 커맨드를 다시 돌려, 실패한 것을 'step 번호 이름(커맨드)'로 돌려준다.
        고정 AC를 모두 되돌린 뒤에 부른다. 한 step의 AC가 다른 step의 고정 파일을 읽을 수 있어서, 되돌리기와 실행을
        step마다 번갈아 하면 아직 되돌리지 않은 파일로 통과한 AC가 최종 상태에서는 실패한다.
        커맨드는 시작 커밋의 것이다(_fixed_steps). 수정 세션이 끝난 뒤의 index.json에서 읽으면 그 세션이 고친 커맨드로 판정한다."""
        failed = []
        for step in self._phase_fixed_steps():
            error = self._run_ac(step) if step.get("ac") else None
            if error:
                print(f"  ✗ Step {step['step']}: {step['name']} — {error}")
                failed.append(f"step {step['step']} {step['name']}({step['ac']})")
        return failed

    def _changed_since(self, paths: list, commit: str) -> tuple:
        """commit 뒤로 paths 아래에서 달라진 것을 (고치거나 지운 파일, 새 파일)로 돌려준다. 커밋된 변경과 작업 폴더의
        변경을 모두 본다: 세션이 스스로 커밋해 버리면 작업 폴더는 깨끗하다."""
        if not paths:
            return [], []
        # -z: "상태\0경로\0…"로 낸다. --no-renames: 이름을 바꾼 것은 지움과 새 파일로 따로 낸다.
        fields = self._fixed_ac_listing("diff", "--name-status", "--no-renames", "-z", commit, "--", *paths)
        changed = list(zip(fields[0::2], fields[1::2]))
        untracked = self._fixed_ac_listing("ls-files", "--others", "--exclude-standard", "-z", "--", *paths)
        added = [path for state, path in changed if state.startswith("A")] + untracked
        return [path for state, path in changed if not state.startswith("A")], added

    def _undo_session_edits(self, paths: list, before: str) -> tuple:
        """방금 돈 수정 세션이 고정 AC 경로에서 바꾼 것을 되돌린다. (되돌린 파일, 되돌릴 수 없는 새 파일, 에러)를 돌려준다.
        before는 세션을 시작한 커밋이다. 그때 이 경로에 커밋되지 않은 변경이 없었으므로(_fix_review_findings가 확인한다)
        그 커밋과 달라진 것은 모두 세션이 만든 것이다. 새 파일은 되돌릴 원본이 없다. 지우지 않고 사람에게 알린다."""
        edited, added = self._changed_since(paths, before)
        if added:
            # 스테이징만 된 새 파일은 풀어 둔다(파일은 그대로)
            self._run_git(*self.LITERAL_PATHS, "reset", "-q", "--", *added)
        if edited and self._run_git(*self.LITERAL_PATHS, "checkout", before, "--", *edited).returncode != 0:
            return [], added, f"수정 세션이 고친 고정 AC를 되돌리지 못했다: {', '.join(edited)}. 사람이 확인한다"
        if edited:
            print(f"  ! 수정 세션이 고친 고정 AC를 되돌렸다: {', '.join(edited)}")
        return edited, added, None

    def _verify_ac(self, step: dict, base: str) -> Optional[str]:
        """고정 AC를 직접 확인한다. 통과하면 None, 아니면 다음 시도에 넘길 에러."""
        return self._restore_ac_files(step, base) or self._run_ac(step)

    def _run_ac(self, step: dict) -> Optional[str]:
        if not step.get("ac"):
            return None
        try:
            # 시간이 넘으면 AC가 띄운 테스트·빌드 프로세스까지 끝낸다(run_shell).
            r = review.run_shell(step["ac"], self._root, self._config["timeouts_sec"]["step"])
        except subprocess.TimeoutExpired:
            return f"AC 커맨드 시간 초과: {step['ac']}"
        if r.returncode == 0:
            return None
        return f"execute.py가 AC를 직접 돌렸더니 실패 ({step['ac']}):\n{(r.stdout + r.stderr)[-self.AC_OUTPUT_TAIL_CHARS:]}"

    def _block_step(self, step_num: int, step_name: str, reason: str):
        self._set_step(step_num, status="blocked", blocked_reason=reason, blocked_at=self._stamp())
        print(f"  ⏸ Step {step_num}: {step_name} blocked\n    Reason: {reason}")
        self._update_top_index("blocked")
        self._record_progress("blocked", f"step {step_num} {step_name} — {reason}")
        sys.exit(2)

    def _set_step(self, step_num: int, **fields):
        index = self._read_json(self._index_file)
        for s in index["steps"]:
            if s["step"] == step_num:
                s.update(fields)
        self._write_json(self._index_file, index)

    def _judge_attempt(self, step: dict, base: str, ac_was_red: bool) -> tuple:
        """한 시도의 결과를 (status, 에러)로 판정한다. ac_was_red: 작업 전에 고정 AC가 실패했는가(_ac_red_before_work)."""
        step_num = step["step"]
        current = next(s for s in self._read_json(self._index_file)["steps"] if s["step"] == step_num)
        status = current.get("status", "pending")
        err = current.get("error_message", self.NO_STATUS_MESSAGE)
        # status와 관계없이 먼저 되돌린다. error 분기의 커밋이 고친 AC 파일을 담으면 안 된다.
        files_error = self._restore_ac_files(step, base)
        if status in ("blocked", "error") or not (step.get("ac") or step.get("ac_files")):
            return status, err
        ac_error = files_error or self._run_ac(step)
        if ac_error:
            return "failed", ac_error
        if status == "completed" or not step.get("ac"):
            return status, err
        if not ac_was_red:
            return status, ("worker가 status를 갱신하지 않고 끝났다. 고정 AC는 작업 전부터 통과하고 있어 "
                            "AC 통과만으로는 이 step을 완료로 볼 수 없다.")
        # 체크포인트: worker가 시간 초과 등으로 status를 못 바꿨어도, 작업 전에 실패하던 AC가 통과하면 그 작업은 끝났다.
        summary = current.get("summary") or f"{step['name']}: worker가 마무리 전에 끝났지만 고정 AC 통과로 execute.py가 완료 처리"
        self._set_step(step_num, status="completed", summary=summary)
        print(f"  ✓ Step {step_num}: worker는 끝내지 못했지만 AC가 통과해 완료로 처리합니다")
        return "completed", err

    # --- 헤더 & 검증 ---

    def _print_header(self):
        print(f"\n{'='*60}")
        print(f"  Harness Step Executor")
        print(f"  Phase: {self._phase_name} | Steps: {self._total}")
        if self._auto_push:
            print(f"  Auto-push: enabled")
        self._print_models()
        print(f"{'='*60}")

    def _print_models(self):
        roles = self._config["roles"]
        worker = roles["worker"]
        named = [("worker", worker)] + [(r["name"], r) for r in roles["reviewers"]]
        print("  Models: " + ", ".join(f"{n}: {self._role_label(r)}" for n, r in named))
        ladder = [self._role_label(role) for role in cfg.escalation_ladder(self._config)]
        print(f"  Worker: 권한 {cfg.permission_args(worker)[1]}" + (f", 재시도 {' → '.join(ladder)}" if ladder else ""))
        age = cfg.selection_age_days(self._config, _today())
        selected_at = self._config.get("selection", {}).get("selected_at") or "없음"
        print(f"  Selected at: {selected_at} (artificialanalysis.ai/models)")
        if age is None or age > SELECTION_MAX_AGE_DAYS:
            print(f"  WARN: 모델 선택이 없거나 {SELECTION_MAX_AGE_DAYS}일이 지났습니다. "
                  f"오케스트레이터가 사이트를 확인해 harness.config.json을 갱신하세요.")

    def _check_blockers(self):
        index = self._read_json(self._index_file)
        for s in reversed(index["steps"]):
            if s["status"] == "error":
                print(f"\n  ✗ Step {s['step']} ({s['name']}) failed.")
                print(f"  Error: {s.get('error_message', 'unknown')}")
                print(f"  Fix and reset status to 'pending' to retry.")
                sys.exit(1)
            if s["status"] == "blocked":
                print(f"\n  ⏸ Step {s['step']} ({s['name']}) blocked.")
                print(f"  Reason: {s.get('blocked_reason', 'unknown')}")
                print(f"  Resolve and reset status to 'pending' to retry.")
                sys.exit(2)
            if s["status"] != "pending":
                break

    def _ensure_created_at(self):
        index = self._read_json(self._index_file)
        if "created_at" not in index:
            index["created_at"] = self._stamp()
            self._write_json(self._index_file, index)

    # --- 실행 루프 ---

    def _block_if_ac_files_missing(self, step: dict, base: str):
        missing = self._uncommitted_ac_files(step, base)
        if missing:
            self._block_step(step["step"], step["name"], f"고정 AC 파일이 기준 커밋({base[:7]})에 없음: "
                             f"{', '.join(missing)}. 커밋하고 {self._ac_base_reset_hint()}")

    def _execute_single_step(self, step: dict) -> bool:
        """단일 step 실행 (재시도 포함). 완료되면 True, 실패/차단이면 False."""
        step_num, step_name = step["step"], step["name"]
        done = sum(1 for s in self._read_json(self._index_file)["steps"] if s["status"] == "completed")
        prev_error = None
        base = self._ac_base()
        # 지금 목록으로 먼저 본다. 기준 커밋의 index.json을 읽지 못해 멈출 때도 커밋하지 않은 AC 파일을 알린다.
        self._block_if_ac_files_missing(step, base)
        # 이 step의 AC는 시작 커밋의 것이다. 앞 step의 worker가 index.json에서 이 step의 ac를 느슨하게 고치거나
        # ac_files에서 파일을 뺐어도 그것으로 판정하지 않는다.
        fixed, error = self._fixed_steps([step])
        if error:
            self._block_step(step_num, step_name, error)
        step = fixed[0]
        self._block_if_ac_files_missing(step, base)
        step_effort = step.get("effort")
        if step_effort and step_effort not in cfg.EFFORT_LEVELS:
            self._block_step(step_num, step_name, f"index.json에 적힌 이 step의 effort '{step_effort}'는 쓸 수 없다"
                             f"(허용: {', '.join(cfg.EFFORT_LEVELS)}). 고친 뒤 다시 실행")
        ac_was_red = self._ac_red_before_work(step)
        # 재시도 단계. 실패한 시도 뒤에만 올린다(cfg.worker_role). 첫 시도는 기본 역할(또는 step이 정한 effort)로 돈다.
        level = 0

        for attempt in range(1, self.MAX_RETRIES + 1):
            index = self._read_json(self._index_file)
            step_context = self._build_step_context(index)
            preamble = self._build_preamble(step_context, prev_error)
            role = cfg.worker_role(self._config, level, step_effort)

            tag = f"Step {step_num}/{self._total - 1} ({done} done): {step_name}"
            if attempt > 1:
                tag += f" [retry {attempt}/{self.MAX_RETRIES}" + (f", {self._role_label(role)}" if level else "") + "]"

            with self._worker_at(level, step_effort), progress_indicator(tag) as pi:
                output = self._invoke_until_unlimited(step, preamble)
                elapsed = int(pi.elapsed)
            # 시간이 모자랐던 시도를 더 오래 생각하는 단계로 올리면 또 시간 초과로 끝난다. 그때는 같은 단계로 이어서 한다.
            if output["exitCode"] != self.TIMEOUT_EXIT_CODE:
                level += 1

            if is_usage_limited(output) and self._step_status(step_num) not in self.SETTLED_STATUSES:
                self._set_step(step_num, status="blocked",
                               blocked_reason="사용량 한도가 limit_wait 안에 풀리지 않음. 풀린 뒤 pending으로 바꿔 다시 실행")
            status, err_msg = self._judge_attempt(step, base, ac_was_red)
            index = self._read_json(self._index_file)
            ts = self._stamp()

            if status == "completed":
                for s in index["steps"]:
                    if s["step"] == step_num:
                        s["completed_at"] = ts
                usage = next((s.get("usage", {}) for s in index["steps"] if s["step"] == step_num), {})
                self._write_json(self._index_file, index)
                self._commit_step(step_num, step_name)
                print(f"  ✓ Step {step_num}: {step_name} [{elapsed}s{self._usage_note(usage)}]")
                return True

            if status == "blocked":
                for s in index["steps"]:
                    if s["step"] == step_num:
                        s["blocked_at"] = ts
                self._write_json(self._index_file, index)
                reason = next((s.get("blocked_reason", "") for s in index["steps"] if s["step"] == step_num), "")
                print(f"  ⏸ Step {step_num}: {step_name} blocked [{elapsed}s]")
                print(f"    Reason: {reason}")
                self._update_top_index("blocked")
                self._record_progress("blocked", f"step {step_num} {step_name} — {reason}")
                sys.exit(2)

            timed_out = output["exitCode"] == self.TIMEOUT_EXIT_CODE
            if attempt < self.MAX_RETRIES:
                # 다음 시도의 worker가 읽을 글이다.
                err_msg = (self._timeout_note(err_msg) if timed_out else err_msg) + self._denial_hint(output)
            else:
                # 이어받을 시도가 없다. error_message·PROGRESS로 사람이 읽을 글이다.
                err_msg = (self._timeout_fact(err_msg) if timed_out else err_msg) + self._denial_hint(output)
            if attempt < self.MAX_RETRIES:
                for s in index["steps"]:
                    if s["step"] == step_num:
                        s["status"] = "pending"
                        s.pop("error_message", None)
                self._write_json(self._index_file, index)
                prev_error = err_msg
                print(f"  ↻ Step {step_num}: retry {attempt}/{self.MAX_RETRIES} — {err_msg}")
            else:
                for s in index["steps"]:
                    if s["step"] == step_num:
                        s["status"] = "error"
                        s["error_message"] = f"[{self.MAX_RETRIES}회 시도 후 실패] {err_msg}"
                        s["failed_at"] = ts
                self._write_json(self._index_file, index)
                self._commit_step(step_num, step_name)
                print(f"  ✗ Step {step_num}: {step_name} failed after {self.MAX_RETRIES} attempts [{elapsed}s]")
                print(f"    Error: {err_msg}")
                self._update_top_index("error")
                self._record_progress("error", f"step {step_num} {step_name} — {err_msg}")
                sys.exit(1)

        return False  # unreachable

    def _execute_all_steps(self):
        while True:
            index = self._read_json(self._index_file)
            pending = next((s for s in index["steps"] if s["status"] == "pending"), None)
            if pending is None:
                print("\n  All steps completed!")
                return

            step_num = pending["step"]
            for s in index["steps"]:
                if s["step"] == step_num and "started_at" not in s:
                    s["started_at"] = self._stamp()
                    self._write_json(self._index_file, index)
                    break

            self._execute_single_step(pending)

    # --- 리뷰 게이트 ---

    def _run_review(self, out: Path, previous: Optional[dict] = None) -> tuple:
        """리뷰를 한 번 돌려 (결과, 그 실행이 쓴 비용)을 돌려준다. 리뷰어가 모두 실패하면 결과는 None이다.
        그때도 실패한 리뷰어가 쓴 비용은 돌려준다(결과가 없어도 쓴 것은 쓴 것이다)."""
        print("\n  ▶ " + ("검증 리뷰(수정분만) 실행 중 ..." if previous else "리뷰 실행 중 ..."))
        try:
            result = review.run_review(self._base_branch, out, config=self._config, previous=previous)
        except review.ReviewError as err:
            print(f"  ✗ {err}")
            return None, self._review_cost({"usage": err.usage})
        print(review.format_summary(result))
        return result, self._review_cost(result)

    def _fix_prompt(self, result: dict, fixed: list) -> str:
        """수정 세션에 줄 프롬프트. 고정 AC 경로는 step 때처럼 건드리지 말라고 알린다."""
        prompt = review.build_fix_prompt(result, self._project)
        if not fixed:
            return prompt
        return (prompt + "\n## 고정 AC\n\n오케스트레이터가 쓴 인수 테스트다. 아래 경로의 파일을 고치거나 그 아래에 새 파일을 만들지 마라. "
                "execute.py가 수정 뒤 이 경로의 변경을 되돌리고 AC를 직접 다시 돌린다. 재현 테스트는 다른 테스트 폴더에 둔다. "
                "지적이 이 파일을 고치라는 것이어도 고치지 말고 남겨 둬라(사람이 정한다).\n" + "".join(f"- {f}\n" for f in fixed))

    def _fix_review_findings(self, result: dict):
        fixed = self._fixed_ac_paths()
        prompt = self._fix_prompt(result, fixed)
        last = {}

        def attempt() -> dict:
            """수정 세션을 한 번 돌리고, 그 한 번이 고정 AC에서 바꾼 것을 되돌린다. 시도마다 따로 한다: 한도에 걸리면 다음
            시도까지 몇 시간을 기다릴 수 있고 그 사이에 사람이 AC를 고칠 수 있다. 처음 한 번만 확인하고 끝에 한꺼번에
            되돌리면 그 편집까지 세션이 바꾼 것으로 보고 지운다."""
            # 되돌리는 것은 이 시도가 바꾼 것뿐이어야 한다. 시도 전에 이미 있던 변경(사람이 고치던 AC)과 섞이면 가릴 수 없다.
            dirty = [path for _, path in self._uncommitted_in(fixed)]
            if dirty:
                self._block_phase(f"review: 고정 AC 경로에 커밋되지 않은 변경이 있어 수정 세션을 돌리지 않았다({', '.join(dirty)}). "
                                  "파일은 그대로 두었다. 커밋하거나 되돌린 뒤 다시 실행한다")
            before = self._run_git("rev-parse", "HEAD").stdout.strip()
            # 세션을 시작한 커밋을 먼저 남긴다. 세션 도중에 이 실행이 죽어도, 다시 실행할 때 무엇과 견줄지 안다.
            self._note_fix_session(before)
            output = self._output(self._run_claude(prompt))
            # 커밋하기 전에 되돌린다. 수정 세션이 고친 고정 AC가 커밋에 실리면 안 된다. 한도로 끊긴 시도도 같다:
            # 그냥 두면 세션이 스스로 커밋한 AC가 남고, 다시 실행할 때는 작업 폴더가 깨끗해 그 AC로 판정한다.
            reverted, added, error = self._undo_session_edits(fixed, before)
            if not error and added:
                error = (f"수정 세션이 고정 AC 경로에 새 파일을 만들었다: {', '.join(added)}. 되돌릴 원본이 없어 그대로 두었다"
                         "(수정 커밋에는 넣지 않는다). 필요 없으면 지우고, 인수 테스트로 둘 것이면 오케스트레이터가 확인해 커밋하고 "
                         f"{self._fix_session_file()}을 지운 뒤 다시 실행한다")
            last.update(before=before, reverted=reverted, added=added, error=error)
            if is_usage_limited(output):
                # 세션이 남긴 다른 변경은 지금까지처럼 작업 폴더에 둔다. 세션이 스스로 커밋한 AC를 되돌린 것만 커밋한다
                # (작업 폴더에만 두면 다음 시도나 다시 실행할 때 사람이 고치던 AC로 보여 거기서 멈춘다).
                if reverted:
                    self._run_git(*self.LITERAL_PATHS, "commit", "-m", self.FIX_MSG.format(phase=self._phase_name),
                                  "--", *reverted)
                self._forget_fix_session_if_undone(fixed, before)
                if error:
                    self._block_phase(f"review: 수정 세션이 사용량 한도로 끊겼다. {error}")
            return output

        with progress_indicator("리뷰 지적 수정"):
            output = self._wait_out_limit(attempt)
        if is_usage_limited(output):
            self._block_phase("review: 수정 세션이 사용량 한도로 limit_wait 안에 돌지 못했다. 한도가 풀린 뒤 다시 실행")
        reverted, added, error = last["reverted"], last["added"], last["error"]
        if not error:
            failed = self._failed_acs()
            if failed:
                hint = (f". 수정 세션이 고친 고정 AC는 되돌렸다({', '.join(reverted)}). AC 자체를 고쳐야 하면 "
                        "오케스트레이터가 고쳐 커밋한 뒤 다시 실행한다") if reverted else ""
                error = f"고정 AC 실패: {', '.join(failed)}{hint}"
        self._run_git("add", "-A", "--", ".", *(f":(exclude,literal){path}" for path in added))
        if self._run_git("diff", "--cached", "--quiet").returncode != 0:
            self._run_git("commit", "-m", self.FIX_MSG.format(phase=self._phase_name))
        self._forget_fix_session_if_undone(fixed, last["before"])
        if error:
            # 수정은 커밋해 둔다. 작업 폴더에 남기면 다시 실행할 때의 리뷰와 완료 커밋에 섞인다.
            self._block_phase(f"review: 리뷰 수정 뒤 {error}")

    def _git_dir_file(self, name: str) -> Optional[Path]:
        """실행 표시 옆(git 폴더 안)에 두는 이 phase의 기록 파일. name의 {phase}를 채운다. git 폴더를 찾지 못하면 None."""
        r = self._run_git("rev-parse", "--absolute-git-dir")
        git_dir = Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None
        is_found = git_dir is not None and git_dir.is_absolute() and git_dir.is_dir()
        return git_dir / name.format(phase=self._phase_dir_name) if is_found else None

    @staticmethod
    def _read_kept(path: Optional[Path]) -> str:
        """git 폴더의 기록 파일에 적힌 커밋. 없으면 빈 문자열."""
        try:
            return path.read_text().strip() if path else ""
        except OSError:
            return ""

    def _fix_session_file(self) -> Optional[Path]:
        """수정 세션을 시작한 커밋을 적어 두는 파일(FIX_SESSION_FILE). git 저장소가 아니면 None."""
        return self._git_dir_file(self.FIX_SESSION_FILE)

    def _note_fix_session(self, commit: str) -> None:
        path = self._fix_session_file()
        if path:
            path.write_text(f"{commit}\n")

    def _unfinished_fix_session(self) -> str:
        """뒷정리 없이 끝난 수정 세션이 시작한 커밋. 없으면 빈 문자열."""
        return self._read_kept(self._fix_session_file())

    def _forget_fix_session_if_undone(self, fixed: list, before: str) -> None:
        """고정 AC가 세션을 시작한 커밋 그대로임을 확인했으면 그 세션의 기록을 지운다. 달라진 것이 남았으면 둔다
        (다시 실행할 때 거기서 멈춘다)."""
        path = self._fix_session_file()
        if path and self._changed_since(fixed, before) == ([], []):
            path.unlink(missing_ok=True)

    def _block_phase(self, reason: str):
        index = self._read_json(self._index_file)
        index["blocked_reason"] = reason
        index["blocked_at"] = self._stamp()
        self._write_json(self._index_file, index)
        self._update_top_index("blocked")
        self._record_progress("blocked", reason)
        # 막힌 채 기록 파일을 고쳐 둔 채로 두면, 다시 실행한 검증 리뷰가 커밋되지 않은 변경을 보게 되고 그 통과는 남지 않아
        # 전체 리뷰를 한 번 더 돌아야 한다.
        self._commit_records()
        print(f"\n  ⏸ Phase blocked: {reason}")
        print("  해결 후 다시 실행하면 리뷰부터 재개한다.")
        sys.exit(2)

    def _commit_records(self) -> None:
        """이 실행기 자신의 기록 파일(phase·전체 index.json, review.json)에 변경이 있으면 그 파일만 커밋한다.
        git add -A는 쓰지 않는다: 그 밖의 변경은 사람의 작업일 수 있다."""
        records = [self._index_file, self._top_index_file, self._phase_dir / "review.json"]
        rel = [os.path.relpath(path, self._root) for path in records if path.exists()]
        # git이 무시하는 파일(review.json 등)은 status에 나오지 않는다. add에 넘기면 add 전체가 실패하므로 변경으로 나온 것만 넘긴다.
        status = self._run_git("--literal-pathspecs", "status", "--porcelain", "-z", "--untracked-files=all", "--", *rel)
        changed = [entry[3:] for entry in status.stdout.split("\0") if entry]
        if not changed:
            return
        self._run_git("add", "--", *changed)
        self._run_git("commit", "-m", f"chore({self._phase_name}): keep phase records", "--", *changed)

    def _unresolved_review(self, out: Path) -> Optional[dict]:
        """blocked 뒤 재실행이면 지난 리뷰 결과. 전체를 다시 보지 않고 그 지적만 검증한다.
        기준 커밋을 남기지 않은 옛 결과는 이어받지 않고 처음부터 다시 리뷰한다(review.has_base_commit). 그 결과를 넘기면
        review가 검증 리뷰를 거절하고, 여기서는 그것이 리뷰어 실패로 보여 phase가 엉뚱한 이유로 막힌다."""
        if not out.exists():
            return None
        previous = self._read_json(out)
        is_unresolved = previous.get("blocking") and previous.get("head")
        return previous if is_unresolved and review.has_base_commit(previous) else None

    @staticmethod
    def _review_cost(result: Optional[dict]) -> float:
        """리뷰 한 번의 비용(목록가 추정). 비용을 알려 주는 리뷰어(claude)의 합이고, 결과를 내지 못한 리뷰어의 것도 들어 있다."""
        return sum(u.get("cost_usd", 0) for u in ((result or {}).get("usage") or {}).values())

    def _save_review_cost(self, cost: float) -> float:
        """지금까지의 리뷰 비용을 바로 index.json에 남기고 그 값을 돌려준다. 리뷰 게이트는 도중에 phase를 막고 끝날 수
        있다(수정 세션의 사용량 한도, 검증 리뷰어 전원 실패). 끝에서만 쓰면 그 실행의 비용이 빠지고, 재개할 때
        그 전 리뷰의 옛 값에서 이어 세게 된다. 비용이 없으면(비용을 알려 주지 않는 리뷰어만 돎) 키를 두지 않는다."""
        index = self._read_json(self._index_file)
        if cost:
            index[self.REVIEW_COST_KEY] = round(cost, self.COST_DECIMALS)
        else:
            index.pop(self.REVIEW_COST_KEY, None)
        self._write_json(self._index_file, index)
        return cost

    def _check_fixed_ac_on_rerun(self):
        """막힌 phase를 다시 실행할 때 리뷰 전에 고정 AC를 본다. 막힌 사이에 사람이 고친 것도 수정 세션의 커밋과 같은 기준을
        지나고, AC 때문에 막혔던 phase가 그대로 다시 실행돼 검증 리뷰만 통과하고 완료되는 길도 여기서 막힌다.
        여기서는 아무것도 되돌리지 않는다. 지금 있는 변경은 사람이 한 것일 수 있어, 되돌리면 그 작업이 사라진다."""
        fixed = self._fixed_ac_paths()
        dirty = [path for _, path in self._uncommitted_in(fixed)]
        if dirty:
            self._block_phase(f"review: 다시 실행했지만 고정 AC 경로에 커밋되지 않은 변경이 있다({', '.join(dirty)}). "
                              "파일은 그대로 두었다. AC를 고친 것이면 커밋하고, 아니면 되돌린 뒤 다시 실행한다")
        session_base = self._unfinished_fix_session()
        if session_base:
            # 뒷정리 없이 끝난 수정 세션이 있다. 그 세션이 스스로 커밋한 AC 변경은 작업 폴더만 봐서는 보이지 않는다.
            edited, added = self._changed_since(fixed, session_base)
            if edited or added:
                self._block_phase(f"review: 다시 실행했지만 끝까지 돌지 못한 수정 세션(시작 커밋 {session_base[:7]}) 뒤로 고정 AC가 "
                                  f"달라져 있다({', '.join(edited + added)}). 파일은 그대로 두었다. 수정 세션이 바꾼 것이면 되돌려 "
                                  f"커밋하고, 오케스트레이터가 고친 것이면 {self._fix_session_file()}을 지운 뒤 다시 실행한다")
            self._fix_session_file().unlink(missing_ok=True)
        failed = self._failed_acs()
        if failed:
            self._block_phase(f"review: 다시 실행했지만 고정 AC 실패: {', '.join(failed)}")

    def _review_phase(self) -> dict:
        """P0/P1이 있으면 수정 세션 후 수정분만 검증 리뷰한다. 남으면 phase를 blocked로 두고 종료한다."""
        out = self._phase_dir / "review.json"
        rounds = 0
        previous = self._unresolved_review(out)
        index = self._read_json(self._index_file)
        # 리뷰 게이트에서 막힌 뒤의 재실행이면 앞 실행까지 쓴 리뷰 비용에서 이어 센다. 남은 지적을 검증하러 왔거나(previous),
        # 리뷰어가 모두 실패해 결과 없이 막혔던 경우다(최상위 blocked_reason은 _block_phase만 쓰고 _finalize가 지운다).
        # 그 밖에 처음부터 하는 리뷰는 0에서 센다. 예전에 끝난 리뷰의 비용을 더하지 않는다.
        is_resumed = previous is not None or "blocked_reason" in index or bool(self._unfinished_fix_session())
        cost = index.get(self.REVIEW_COST_KEY, 0) if is_resumed else 0
        if is_resumed:
            # 이전 코드가 막은 phase는 기록 파일을 고친 채 남아 있다. 그것은 커밋하고, 그 밖의 변경이 남으면 리뷰하지 않는다:
            # 커밋되지 않은 변경을 본 리뷰는 통과로 남지 않아, 돌고 나서야 그것을 알게 된다.
            # 남은 변경은 고정 AC를 돌리기 전에 적어 둔다. AC 실행이 남긴 파일까지 세면 다시 실행할 때마다 여기서 막힌다.
            self._commit_records()
            dirty = [entry[3:] for entry in self._run_git("status", "--porcelain").stdout.splitlines()]
            # 고정 AC 경로의 변경은 이 확인이 먼저, 자기 사유로 막는다.
            self._check_fixed_ac_on_rerun()
            if dirty:
                shown = ", ".join(dirty[:5]) + (" 외" if len(dirty) > 5 else "")
                self._block_phase(f"review: 다시 실행했지만 커밋되지 않은 변경이 있다({shown}). 커밋한 뒤 다시 실행한다. "
                                  "커밋되지 않은 변경을 본 리뷰는 통과로 남지 않는다")
        result, spent = self._run_review(out, previous=previous)
        cost = self._save_review_cost(cost + spent)
        while result and result["blocking"] and rounds < self.MAX_REVIEW_FIX_ROUNDS:
            rounds += 1
            self._fix_review_findings(result)
            result, spent = self._run_review(out, previous=result)
            cost = self._save_review_cost(cost + spent)
        if result is None:
            self._block_phase("review: 모든 리뷰어 실패 — 리뷰어 설정을 확인하거나 --no-review로 실행")
        index = self._read_json(self._index_file)
        index["review"] = {"risk_score": result["risk"]["score"], "risk_level": result["risk"]["level"],
                           "blocking": result["blocking"], "rounds": rounds,
                           **({"cost_usd": round(cost, self.COST_DECIMALS)} if cost else {})}
        self._write_json(self._index_file, index)
        if result["blocking"]:
            self._block_phase(f"review: P0/P1 {result['blocking']}건 남음 — phases/{self._phase_dir_name}/review.json 참고")
        return result

    # --- 진행 기록 ---

    def _progress_entry(self, status: str, detail: str) -> str:
        index = self._read_json(self._index_file)
        head = f"## {self._stamp()[:10]} {self._phase_name} — {status}" + (f": {detail}" if detail else "")
        rv = index.get("review")
        if rv:
            head += f" (risk {rv['risk_level']} {rv['risk_score']}, review rounds {rv['rounds']})"
        lines = [head] + [
            f"- step {s['step']} {s['name']}: {s['summary']}"
            for s in index["steps"] if s["status"] == "completed" and s.get("summary")
        ]
        usages = [s["usage"] for s in index["steps"] if s.get("usage")]
        if usages:
            runs, turns, cost = (sum(u.get(key, 0) for u in usages) for key in ("attempts", "turns", "cost_usd"))
            lines.append(f"- worker 사용량: {runs}회 실행, {turns}턴, 약 ${cost:.2f}(목록가 추정)")
        if rv and rv.get("cost_usd"):
            lines.append(f"- 리뷰 사용량: 약 ${rv['cost_usd']:.2f}(claude 리뷰어, 목록가 추정)")
        waited = index.get(self.LIMIT_WAIT_KEY, 0)
        if waited:
            lines.append(f"- 사용량 한도 대기: {waited // SECONDS_PER_MINUTE}분")
        sha = self._run_git("rev-parse", "--short", "HEAD").stdout.strip()
        lines.append(f"- 커밋: {self._base_branch}..{sha}")
        return "\n".join(lines) + "\n\n"

    def _record_progress(self, status: str, detail: str = ""):
        """phase 결과를 docs/PROGRESS.md에 append하고 그 파일만 커밋한다(다음 세션의 중복 작업 방지)."""
        path = Path(self._root) / self.PROGRESS_REL
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_text("# PROGRESS\n\n", encoding="utf-8")
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n" + self._progress_entry(status, detail))
        self._run_git("add", self.PROGRESS_REL)
        self._run_git("commit", "-m", f"docs(progress): {self._phase_name} {status}", "--", self.PROGRESS_REL)

    def _finalize(self, review_result: Optional[dict] = None):
        index = self._read_json(self._index_file)
        index["completed_at"] = self._stamp()
        index.pop("blocked_reason", None)
        index.pop("blocked_at", None)
        self._write_json(self._index_file, index)
        # 끝난 phase의 기준 커밋 기록은 지운다. 남기면 같은 이름으로 새로 만든 phase가 옛 기준으로 판정된다.
        kept_base = self._git_dir_file(self.AC_BASE_FILE)
        if kept_base:
            kept_base.unlink(missing_ok=True)
        self._update_top_index("completed")

        self._run_git("add", "-A")
        if self._run_git("diff", "--cached", "--quiet").returncode != 0:
            msg = f"chore({self._phase_name}): mark phase completed"
            r = self._run_git("commit", "-m", msg)
            if r.returncode == 0:
                print(f"  ✓ {msg}")
        self._record_progress("completed")
        # 리뷰는 차단 0건으로 끝났지만 통과로 남길 수 없는 경우. 이때는 push도 하지 않는다.
        is_pass_withheld = False
        if review_result and not review_result["blocking"]:
            # 완료 표시·PROGRESS 커밋까지 리뷰 통과로 기록해 pre-push가 같은 범위를 다시 리뷰하지 않게 한다.
            # 범위는 리뷰가 기준으로 삼은 그 커밋에서 구한다. 브랜치 이름으로 다시 구하면, 리뷰 뒤에 그 브랜치가
            # 움직였을 때 리뷰가 보지 않은 범위가 통과로 남을 수 있다(그 커밋을 남기지 않은 옛 결과만 이름으로 구한다).
            head = self._run_git("rev-parse", "HEAD").stdout.strip()
            base = review_result.get("base_commit") or self._base_branch
            # 이 리뷰는 작업 폴더를 기준 커밋과 견준 것이다(git diff <기준>). 기준이 이 브랜치의 조상일 때만 '기준..HEAD'
            # 범위의 리뷰다. 조상이 아니면(기준 브랜치가 따로 나아갔다) 무엇을 봤는지 범위로 말할 수 없어 통과로 남기지 않는다.
            if review_result.get("committed_only") is not True:
                # 검증 리뷰는 수정분만 본다. 첫 리뷰가 커밋되지 않은 변경을 본 사슬이면 커밋 전체를 본 리뷰가 없다.
                is_pass_withheld = True
                print("  ! 이 리뷰는 커밋되지 않은 변경을 본 리뷰에서 이어진 것이라 통과 기록을 남기지 않습니다. "
                      "작업 폴더에 커밋되지 않은 변경이 없는 상태에서 이 phase를 다시 실행해 커밋 전체를 리뷰해야 통과로 남습니다"
                      "(--watch는 이 phase를 합치지 않습니다).")
            elif self._run_git("merge-base", "--is-ancestor", base, head).returncode != 0:
                is_pass_withheld = True
                print("  ! 리뷰 기준이 이 브랜치의 조상이 아니어서 통과 기록을 남기지 않습니다. "
                      "기준 브랜치를 이 브랜치에 합친 뒤 다시 리뷰해야 통과로 남습니다(--watch는 이 phase를 합치지 않습니다).")
            else:
                # 통과는 이 커밋의 보관된 결과가 말한다(review.passing_review). 리뷰가 본 범위의 시작과 함께 보관한다.
                review.keep_result(review_result, self._run_git("merge-base", base, head).stdout.strip(), head)

        risk = (review_result or {}).get("risk", {}).get("level")
        if self._auto_push and is_pass_withheld:
            # execute.py의 push는 pre-push 리뷰를 건너뛴다(이미 리뷰했다는 전제). 통과로 남기지 못한 리뷰는 그 전제가 아니다.
            print("  ⚠ 통과 기록을 남기지 못해 push를 생략합니다. 위 안내대로 다시 리뷰한 뒤 직접 push하세요.")
        elif self._auto_push and risk in self.PUSH_BLOCKED_RISK_LEVELS:
            print(f"  ⚠ risk {risk} — push 생략. 사람이 review.json 확인 후 직접 push하세요.")
        elif self._auto_push:
            branch = f"feat-{self._phase_name}"
            r = self._run_git("push", "-u", "origin", branch)
            if r.returncode != 0:
                print(f"\n  ERROR: git push 실패: {r.stderr.strip()}")
                sys.exit(1)
            print(f"  ✓ Pushed to origin/{branch}")

        print(f"\n{'='*60}")
        print(f"  Phase '{self._phase_name}' completed!")
        print(f"{'='*60}")


def main():
    parser = argparse.ArgumentParser(description="Harness Step Executor")
    parser.add_argument("phase_dir", help="Phase directory name (e.g. 0-mvp)")
    parser.add_argument("--push", action="store_true", help="Push branch after completion")
    parser.add_argument("--no-review", action="store_true", help="Skip cross review gate")
    args = parser.parse_args()

    StepExecutor(args.phase_dir, auto_push=args.push, review_enabled=not args.no_review).run()


if __name__ == "__main__":
    review.exit_on_termination()
    main()
