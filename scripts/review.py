#!/usr/bin/env python3
"""
교차 코드 리뷰 — harness.config.json의 리뷰어(Claude, Codex …)를 병렬 subprocess로 돌려 결과를 병합한다.

    첫 리뷰: 변경이 작고 민감 경로가 아니면 리뷰어 1명, 아니면 전원(교차)
    검증 리뷰(previous 지정): 이전 차단 지적 + 그 뒤의 수정 diff만 본다. 지적한 리뷰어만 다시 돈다.

리뷰 기준은 리뷰 대상 변경이 아니라 기준 커밋의 REVIEW.md다(base_rubric). claude 리뷰어는 읽기 도구만 받고 MCP 서버는 붙지 않는다.

실행 중 상태는 .review/status.json에 남긴다(리캡용). 통과한 범위와 커밋별 결과는 worktree들이 함께 쓰도록
<공통 git 폴더>/harness-review/에 남긴다(pre-push·PR 단계용, shared_dir).

Usage:
    python3 scripts/review.py [--base main] [--out PATH] [--reviewers claude,codex] [--head SHA]
    python3 scripts/review.py --previous PATH [--out PATH] [--head SHA]   # 검증 리뷰. 기준은 그 결과의 것을 쓴다
                                                                          # (기준 커밋이 남지 않은 옛 결과는 이어받지 않는다)

Exit code: 0 차단 이슈 없음 / 3 P0·P1 있음 / 1 리뷰를 돌리지 못함(리뷰어 전원 실패, 설정·인자 오류)
"""

import argparse
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from fnmatch import fnmatch
from pathlib import Path
from typing import Optional

import config as cfg

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_FILE = ROOT / "scripts" / "review_schema.json"
REVIEW_DIR = ROOT / ".review"
DEFAULT_OUT = REVIEW_DIR / "latest.json"
STATUS_FILE = REVIEW_DIR / "status.json"


def shared_dir(root: Path) -> Path:
    """worktree들이 함께 쓰는 기록(통과한 범위, 커밋별 결과)을 두는 곳: <공통 git 폴더>/harness-review.
    작업 폴더의 .review/는 worktree마다 따로라, worktree에서 통과한 phase를 메인 폴더에서 push하거나
    pr_review.py를 돌리면 기록을 찾지 못해 전체를 다시 리뷰했다. git 저장소가 아니면 작업 폴더의 .review/를 쓴다."""
    r = subprocess.run(["git", "rev-parse", "--git-common-dir"], cwd=root, capture_output=True, text=True)
    if r.returncode != 0 or not r.stdout.strip():
        return root / ".review"
    return (root / r.stdout.strip()).resolve() / "harness-review"


SHARED_DIR = shared_dir(ROOT)
PASSED_FILE = SHARED_DIR / "passed"
# 커밋별 리뷰 결과. PR 단계(pr_review.py)가 다시 리뷰하지 않고 이 결과를 쓴다.
RESULTS_DIR = SHARED_DIR / "results"
LESSONS_FILE = ROOT / "docs" / "LESSONS.md"
LESSON_KEYS = re.compile(r"\[키:\s*([^\]]+)\]\s*$")
MAX_INTENT_COMMITS = 20
# 첫 리뷰에 --base를 주지 않았을 때의 기준.
DEFAULT_BASE = "main"
# 커밋 SHA 전체(SHA-1 저장소는 40자, SHA-256 저장소는 64자). 줄인 SHA는 브랜치 이름과 가릴 수 없어 치지 않는다.
FULL_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")

BLOCKING_MAX_PRIORITY = 1
# 확인되지 않은 P1도 이만큼의 리뷰어가 같은 자리를 같은 등급으로 지적하면 차단한다(같은 자리: _same_spot).
MIN_AGREEING_REVIEWERS = 2
MAX_NITS = 5
# 이 줄 수 이상을 가리킨 지적(함수·파일 전체, 구조 지적)은 넓은 지적이다. 넓은 지적과 좁은 지적은 겹쳐도 합치지 않는다.
# 합치면 좁은 지적이 넓은 지적에 묻힌다(파일 1–1629줄 P2가 같은 파일의 P1 3건을 삼킨 적이 있다).
# 서로의 동의로도 세지 않는다. 넓은 범위는 많은 코드를 덮어서, 그 안의 좁은 지적과 같은 문제라는 근거가 되지 못한다(글이 같을 때만 합친다: _same_spot).
MERGE_MAX_SPAN = 40
# 검증 리뷰 상한. 넘어도 남은 차단 지적은 사람이 정한다(execute.py·pre-push 공통).
MAX_VERIFY_ROUNDS = 2
NIT_PRIORITY = 3
RISK_LEVELS = ((15, "low"), (35, "medium"), (60, "high"), (100, "critical"))
# 리뷰어 세션에 주는 환경 변수. Stop 훅(scripts/hooks/stop-verify.sh)이 이 값을 보고 읽기 전용 세션에서는 검증을 돌리지 않는다.
REVIEWER_ENV = {"HARNESS_ROLE": "reviewer"}
CLAUDE_READ_ONLY_TOOLS = "Read,Grep,Glob,Bash(git diff:*),Bash(git log:*),Bash(git status:*),Bash(git show:*)"
# --tools는 MCP 도구를 빼지 않는다. 사용자의 개인 MCP 서버(쓰기 도구 포함)가 읽기 전용 리뷰어에 붙지 않게 따로 막는다.
CLAUDE_NO_MCP_TOOLS = "mcp__*"
# 리뷰 기준 파일. 리뷰 대상 변경이 아니라 기준 커밋에서 읽는다(base_rubric).
RUBRIC_FILE = "REVIEW.md"
REQUIRED_KEYS = ("findings", "risk", "verdict", "summary")
FINDING_KEYS = ("title", "body", "priority", "confidence", "file", "line_start", "line_end", "pre_existing",
                "repro", "confirmed")
# 리뷰어 수 판정에서 빼는 생성물·lock 파일
GENERATED_PATTERNS = ("*.lock", "*-lock.json", "*-lock.yaml", "dist/*", "build/*", "*.min.js", "*.snap")
DEFAULT_SINGLE_REVIEWER_MAX_LINES = 100
# 뒤쪽은 게이트 자체다. 판정 기준·차단 조건을 고치는 변경은 작아도 리뷰어 1명에게만 맡기지 않는다.
DEFAULT_FULL_REVIEW_PATHS = ("auth", "crypto", "security", "migration", ".claude/", ".githooks/", "scripts/hooks/",
                             RUBRIC_FILE, "harness.config.json", "scripts/review", "scripts/execute.py",
                             "scripts/git_review_gate.py")
USAGE_DECIMALS = 4
MS_PER_SEC = 1000

EXIT_BLOCKING = 3
EXIT_ALL_FAILED = 1


class ReviewError(Exception):
    """모든 리뷰어가 실패해 결과를 만들 수 없음. usage는 실패한 리뷰어들이 그때까지 쓴 사용량이다(merge의 usage와 같은 모양).
    결과가 없어도 쓴 비용은 쓴 것이라, 부른 쪽이 더할 수 있게 넘긴다."""

    def __init__(self, message: str, usage: Optional[dict] = None):
        super().__init__(message)
        self.usage = usage or {}


class RunStopped(Exception):
    """기다리던 쪽이 끊겨 이 명령은 돌리지 않았다(run_shell에 준 StartedProcesses가 중단됨)."""


def risk_level(score: int) -> str:
    for upper, level in RISK_LEVELS:
        if score <= upper:
            return level
    return RISK_LEVELS[-1][1]


# ---------- git ----------

def _git(*args) -> str:
    # diff 본문에는 UTF-8이 아닌 파일이 섞일 수 있다. 깨진 바이트는 대체 문자로 읽는다.
    r = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise ReviewError(f"git {' '.join(args[:2])} 실패: {r.stderr.strip()}")
    return r.stdout


def resolve_commit(ref: str) -> str:
    """ref(브랜치·태그·SHA)가 가리키는 커밋 SHA. annotated tag도 커밋으로 푼다."""
    return _git("rev-parse", f"{ref}^{{commit}}").strip()


def merge_base(a: str, b: str) -> str:
    return _git("merge-base", a, b).strip()


def is_worktree_clean() -> bool:
    return not _git("status", "--porcelain").strip()


def commit_subjects(base: str, head: Optional[str]) -> list:
    """리뷰 범위의 커밋 제목(최신순). 리뷰어에게 변경 의도로 준다."""
    out = _git("log", f"-n{MAX_INTENT_COMMITS}", "--format=%s", f"{base}..{head or 'HEAD'}")
    return [line for line in out.splitlines() if line.strip()]


def review_range(base: str, head: Optional[str]) -> str:
    """리뷰 대상 diff 범위. head가 없으면 작업 트리까지."""
    return f"{base}...{head}" if head else base


def changed_lines(diff_range: str) -> dict:
    """{경로: 변경 줄 수}. 바이너리는 0줄."""
    lines = {}
    for row in _git("diff", "--numstat", diff_range).splitlines():
        added, deleted, path = row.split("\t", 2)
        lines[path] = sum(int(n) for n in (added, deleted) if n.isdigit())
    return lines


def base_rubric(base: str) -> Optional[str]:
    """기준 커밋의 REVIEW.md. 리뷰 대상 변경이 자기를 판정하는 기준을 고칠 수 없게, 작업 트리가 아니라 base에서 읽는다.
    base에 파일이 없으면(REVIEW.md를 처음 넣는 변경) None이고, 그때는 리뷰어가 작업 트리의 파일을 읽는다."""
    try:
        return _git("show", f"{base}:{RUBRIC_FILE}") or None
    except ReviewError:
        return None


def has_base_commit(previous: dict) -> bool:
    """이전 리뷰 결과에 그 리뷰가 기준으로 삼은 커밋이 남아 있는가: base_commit이 있거나, base 자체가 커밋 SHA다
    (pre-push 게이트는 base_commit을 남기기 전에도 SHA를 넘겼다). 이것이 참일 때만 그 결과를 검증 리뷰로 이어받는다.
    브랜치 이름만 남은 결과는 그 이름을 지금 다시 풀 수밖에 없는데, 브랜치가 움직였으면 첫 리뷰와 다른 커밋의 기준으로
    판정하고 그 커밋부터를 통과로 기록한다. 원래 커밋은 되살릴 수 없으므로 그런 결과는 처음부터 다시 리뷰한다."""
    return bool(previous.get("base_commit")) or bool(FULL_SHA.fullmatch(str(previous.get("base") or "")))


def previous_base(previous: dict) -> str:
    """이전 리뷰가 기준으로 삼은 커밋. 검증 리뷰는 기준을 이 값 하나에서 가져온다(REVIEW.md를 읽는 커밋, 프롬프트에 적는
    출처, 통과로 기록하는 범위). 부를 때 받은 base를 쓰면 이전 리뷰와 다른 기준으로 판정하고, 이전 리뷰가 보지 않은
    범위까지 통과로 기록한다. 그 커밋이 남아 있지 않은 결과(has_base_commit)는 이어받을 수 없어 ReviewError다."""
    if not has_base_commit(previous):
        raise ReviewError(f"이전 리뷰 결과에 기준 커밋이 남아 있지 않다(base_commit 없음, base={previous.get('base')!r}). "
                          "브랜치 이름을 지금 다시 풀면 그 사이 브랜치가 움직였을 때 첫 리뷰와 다른 기준으로 판정하므로 "
                          "이어받지 않는다. --previous 없이 처음부터 리뷰한다")
    return previous.get("base_commit") or previous["base"]


def rubric_section(base: str, rubric: Optional[str]) -> str:
    if not rubric:
        return ""
    return (f"## 리뷰 기준 (기준 커밋 `{base}`의 {RUBRIC_FILE})\n\n{rubric.rstrip()}\n\n"
            f"위가 이 리뷰의 기준이다. 작업 트리의 {RUBRIC_FILE}는 이 변경이 고쳤을 수 있으니 기준으로 삼지 마라"
            f"({RUBRIC_FILE}가 바뀌었으면 그 변경도 위 기준으로 리뷰하라).\n\n")


# ---------- LESSONS ----------

def match_lessons(lessons_text: str, texts: list) -> list:
    """`[키: a, b]`의 키 하나라도 texts 어딘가에 들어 있는 LESSONS 줄. 손으로 옮겨 적지 않아도 전달되게 한다."""
    found = []
    for line in lessons_text.splitlines():
        match = LESSON_KEYS.search(line) if line.startswith("- [") else None
        keys = [k.strip() for k in match.group(1).split(",") if k.strip()] if match else []
        if any(k in text for k in keys for text in texts):
            found.append(line)
    return found


def relevant_lessons(texts: list, path: Optional[Path] = None) -> list:
    path = path or LESSONS_FILE
    return match_lessons(path.read_text(encoding="utf-8"), texts) if path.exists() else []


def review_lessons(base: str, head: Optional[str]) -> list:
    """리뷰 대상과 관련된 LESSONS 줄. 커밋 리뷰는 그 커밋의 LESSONS를, 작업 트리 리뷰는 새 파일 경로까지 본다."""
    texts = [_git("diff", review_range(base, head))]
    if head is None:
        texts.append(_git("ls-files", "--others", "--exclude-standard"))
        return relevant_lessons(texts)
    try:
        lessons_text = _git("show", f"{head}:docs/LESSONS.md")
    except ReviewError:  # 그 커밋에 LESSONS가 없으면 전달할 규칙도 없다
        return []
    return match_lessons(lessons_text, texts)


def lessons_section(heading: str, lessons: list) -> str:
    return f"## {heading}\n\n" + "\n".join(lessons) + "\n\n" if lessons else ""


# ---------- 리뷰어 선택 ----------

def choose_reviewers(config: dict, lines_by_path: dict) -> list:
    """작고 민감하지 않은 변경은 첫 리뷰어 1명, 나머지는 전원(교차). Cloudflare 위험 등급을 단순화했다."""
    names = [r["name"] for r in config["roles"]["reviewers"]]
    rules = config.get("review", {})
    max_lines = rules.get("single_reviewer_max_lines", DEFAULT_SINGLE_REVIEWER_MAX_LINES)
    sensitive = rules.get("full_review_paths", DEFAULT_FULL_REVIEW_PATHS)
    counted = {p: n for p, n in lines_by_path.items() if not any(fnmatch(p, g) for g in GENERATED_PATTERNS)}
    is_sensitive = any(s in p for p in counted for s in sensitive)
    if sum(counted.values()) <= max_lines and not is_sensitive:
        return names[:1]
    return names


# ---------- 프롬프트 ----------

def build_prompt(base: str, *, head: Optional[str] = None, intent: tuple = (), lessons: tuple = (),
                 rubric: Optional[str] = None) -> str:
    """첫 리뷰 프롬프트. rubric(기준 커밋의 REVIEW.md)이 있으면 프롬프트에 붙이고, 없으면 리뷰어가 파일을 읽게 한다."""
    diff = f"git diff {base}...{head}" if head else f"git diff {base}"
    read_rules = ("위에 붙인 리뷰 기준(특히 '지적하지 말 것')을 따르고 CLAUDE.md를 읽어라." if rubric
                  else f"{RUBRIC_FILE}(리뷰 기준, 특히 '지적하지 말 것')와 CLAUDE.md를 읽어라.")
    rubric_name = "위 리뷰 기준" if rubric else RUBRIC_FILE
    read_hint = f" 작업 트리는 리뷰 대상과 다를 수 있으니 파일은 `git show {head}:<경로>`로 읽어라." if head else ""
    intent_part = ("## 이 변경의 의도 (커밋 제목)\n\n" + "\n".join(f"- {s}" for s in intent) +
                   "\n\n의도 자체는 따지지 말고, 코드가 그 의도를 달성했는지와 의도 밖의 변경을 했는지 보라.\n") if intent else ""
    lessons_part = lessons_section("이 변경과 관련된 LESSONS (재발하면 P1)", list(lessons))
    parts = [
        "너는 다른 엔지니어가 만든 코드 변경을 리뷰한다. 코드를 수정하지 마라.\n",
        rubric_section(base, rubric) + intent_part + lessons_part +
        f"1. {read_rules} docs/LESSONS.md 중 이 변경과 관련된 줄은 "
        "위에 붙였다. 구조나 기술 스택을 바꾸는 변경이면 docs/ARCHITECTURE.md와 docs/ADR.md도 읽어라.",
        f"2. `{diff}`" + ("" if head else "와 `git status --short`(아직 커밋하지 않은 새 파일)") +
        f"로 변경을 확인하라. 필요하면 변경 파일 전체를 읽어 맥락을 확인하라.{read_hint}",
        f"3. {rubric_name}의 심각도(P0-P3), 체크리스트, Risk Score 기준을 그대로 적용하라.",
        "4. 이 diff가 새로 만든 문제만 지적하라. 기존 문제는 pre_existing=true로 표시하라.",
        "5. 머지를 막을 문제를 먼저 찾아라. 지적마다 왜 틀렸는지(body)와 실패를 보이는 방법(repro: 테스트·명령·입력)을 적어라.",
        "6. 실행으로 실패를 봤거나, 호출부부터 실패 지점까지 경로를 줄 단위로 따라가 보인 지적만 confirmed=true로 하라. "
        "줄만 가리킨 지적은 confirmed=false로 두고, summary에 어디까지 확인했는지 적어라.",
        "7. 결과는 주어진 JSON 스키마 형식 하나로만 출력하라. 첫 리뷰이므로 resolved는 빈 배열로 둔다.",
    ]
    return "\n".join(parts) + "\n"


def build_verify_prompt(previous: dict, head: Optional[str] = None, rubric: Optional[str] = None) -> str:
    """검증 리뷰: 이전 차단 지적이 고쳐졌는지, 수정이 새 문제를 만들었는지만 본다."""
    read_rules = ("위 리뷰 기준(특히 '지적하지 말 것')을 따르라." if rubric
                  else f"{RUBRIC_FILE}(특히 '지적하지 말 것')를 읽어라.")
    items = "\n".join(
        f"[{n}] P{f['priority']} {f['file']}:{f['line_start']}-{f['line_end']} {f['title']} — {f['body']}"
        + (f" (재현: {f['repro']})" if f.get("repro") else "")
        for n, f in enumerate(blocking_findings(previous), 1)
    )
    if head:  # pre-push: push할 커밋끼리 비교한다
        diff_step = (f"2. `git diff {previous['head']}..{head}`로 그 뒤의 수정만 확인하라. "
                     f"작업 트리는 리뷰 대상과 다를 수 있으니 파일은 `git show {head}:<경로>`로 읽어라.\n")
    else:
        diff_step = f"2. `git diff {previous['head']}`로 그 뒤의 수정만 확인하라.\n"
    return (
        "너는 이전 리뷰의 차단 지적이 고쳐졌는지 확인한다. 코드를 수정하지 마라. 전체를 다시 리뷰하지 마라.\n\n"
        + rubric_section(previous.get("base_commit") or previous.get("base", ""), rubric) +
        f"## 이전 차단 지적\n\n{items}\n\n"
        f"1. {read_rules}\n"
        f"{diff_step}"
        "3. 고쳐졌음을 확인한 이전 지적의 번호만 resolved에 넣어라. 확인하지 못했거나 남은 지적은 resolved에 넣지 마라"
        "(넣지 않은 지적은 그대로 차단으로 이어진다). 남은 지적은 같은 위치·등급으로 findings에도 다시 넣어라.\n"
        "4. 위 수정 diff가 새로 만든 P0/P1만 새 지적으로 추가하라. 수정 diff 밖의 문제는 지적하지 마라.\n"
        "5. 결과는 주어진 JSON 스키마 형식 하나로만 출력하라.\n"
    )


def tool_names(allow_list: str) -> str:
    """허용 목록("Bash(git diff:*)" 등)에서 도구 이름만 순서대로 중복 없이 뽑는다."""
    return ",".join(dict.fromkeys(t.split("(")[0] for t in allow_list.split(",")))


def reviewer_command(reviewer: dict, prompt_file: Path, raw_file: Path) -> str:
    """리뷰어 하나를 읽기 전용으로 실행하는 셸 명령."""
    q = shlex.quote
    if reviewer["cli"] == "claude":
        args = " ".join(q(a) for a in cfg.claude_args(reviewer))
        return (
            f"claude -p {args} --output-format json "
            f"--json-schema \"$(cat {q(str(SCHEMA_FILE))})\" "
            # --allowedTools는 묻지 않고 허락할 목록일 뿐이다. 사용자 설정이 auto 모드면 그 밖의 명령도 돈다.
            f"--tools {tool_names(CLAUDE_READ_ONLY_TOOLS)} --permission-mode dontAsk "
            f"--allowedTools {q(CLAUDE_READ_ONLY_TOOLS)} "
            f"--strict-mcp-config --disallowedTools {q(CLAUDE_NO_MCP_TOOLS)} "
            # 프롬프트는 stdin으로 준다. 값을 여러 개 받는 옵션(--allowedTools 등) 뒤에 인자로 두면 도구 이름으로 읽힌다.
            f"< {q(str(prompt_file))} > {q(str(raw_file))}"
        )
    args = " ".join(q(a) for a in cfg.codex_args(reviewer))
    return (
        f"codex exec --sandbox read-only {args} "
        f"--output-schema {q(str(SCHEMA_FILE))} -o {q(str(raw_file))} - "
        f"< {q(str(prompt_file))}"
    )


# ---------- 결과 파싱·병합 ----------

def _extract_json(text: str) -> dict:
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    return json.loads(fenced.group(1) if fenced else text)


def _validate(result: dict) -> dict:
    missing = [k for k in REQUIRED_KEYS if k not in result]
    if missing:
        raise ValueError(f"리뷰 결과에 필수 키 누락: {missing}")
    if not isinstance(result["risk"].get("score"), int):
        raise ValueError("risk.score가 정수가 아님")
    for f in result["findings"]:
        absent = [k for k in FINDING_KEYS if k not in f]
        if absent:
            raise ValueError(f"finding 필수 키 누락: {absent}")
        if f["priority"] not in range(NIT_PRIORITY + 1):
            raise ValueError(f"잘못된 priority: {f['priority']}")
    return result


def parse_raw(cli: str, text: str) -> dict:
    data = json.loads(text) if cli == "claude" else _extract_json(text)
    if cli == "claude":
        data = data.get("structured_output") or _extract_json(data.get("result", ""))
    return _validate(data)


def raw_usage(cli: str, text: str) -> Optional[dict]:
    """claude 결과 봉투의 비용(목록가 추정)·턴·시간. codex 결과에는 없다."""
    if cli != "claude":
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("total_cost_usd") is None:
        return None
    return {"cost_usd": round(data["total_cost_usd"], USAGE_DECIMALS), "turns": data.get("num_turns") or 0,
            "duration_sec": (data.get("duration_ms") or 0) // MS_PER_SEC}


def _kill_group(proc: subprocess.Popen) -> None:
    """프로세스를 그룹째 끝낸다. start_new_session으로 띄운 프로세스라 그룹 id가 pid와 같다.
    셸(그룹 리더)이 먼저 끝났어도 `&`로 띄운 자식이 그룹에 남아 출력 파이프를 쥐고 있을 수 있어, 리더의 종료 여부로
    건너뛰지 않는다. 그룹에 프로세스가 남아 있는 동안은 그 id가 다시 쓰이지 않는다. 그래서 아직 출력을 기다리는
    프로세스(communicate가 끝나지 않은 것)에만 부른다."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        # 그룹에 끝낼 프로세스가 없다. macOS는 리더가 좀비로만 남은 그룹에 EPERM을 낸다
        # (출력 파이프는 setsid로 그룹을 떠난 데몬이 쥐고 있다. 그 데몬은 우리 그룹이 아니라 끝낼 수 없다).
        pass
    proc.wait()


def exit_on_termination() -> None:
    """종료 신호(TERM·HUP)를 SystemExit으로 바꾼다. 새 세션에서 도는 프로세스는 부모에게 온 신호를 받지 못하므로,
    기다리던 run_shell·run_local이 예외를 받아 띄운 프로세스 그룹을 끝내고 나가게 한다. 스크립트 진입점에서 부른다."""
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, lambda received, frame: sys.exit(128 + received))


class StartedProcesses:
    """다른 스레드에서 띄워 출력을 기다리는 프로세스들. 그 결과를 기다리던 쪽이 끊기면 stop으로 한꺼번에 끝낸다.

    등록(add)과 중단(stop)을 한 잠금 아래에 둔다. 띄우는 데는 시간이 걸려서, 따로 두면 중단이 끝난 뒤에 등록되는
    프로세스가 생기고 그것은 아무도 끝내지 않는다. 등록이 먼저면 stop이 끝내고, 중단이 먼저면 add가 거절해 띄운 쪽이 끝낸다.
    프로세스는 여기서 꺼낸 쪽만 끝낸다(stop이 가져갔거나 discard가 True). 양쪽이 같은 그룹을 두 번 끝내지 않게
    하기 위해서다(_kill_group: 다 끝난 그룹의 id는 다른 프로세스에 다시 쓰일 수 있다)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._procs = []
        self._is_stopped = False

    @property
    def is_stopped(self) -> bool:
        with self._lock:
            return self._is_stopped

    def add(self, proc: subprocess.Popen) -> bool:
        """등록했으면 True. 이미 중단됐으면 등록하지 않고 False(띄운 쪽이 그 프로세스를 끝내야 한다)."""
        with self._lock:
            if self._is_stopped:
                return False
            self._procs.append(proc)
            return True

    def discard(self, proc: subprocess.Popen) -> bool:
        """등록을 지운다. 지웠으면 True(이제 부른 쪽의 프로세스다), stop이 먼저 가져갔으면 False."""
        with self._lock:
            if proc not in self._procs:
                return False
            self._procs.remove(proc)
            return True

    def stop(self) -> None:
        """등록된 프로세스를 모두 끝내고, 이 뒤의 등록을 거절한다."""
        with self._lock:
            self._is_stopped = True
            procs, self._procs = self._procs, []
        for proc in procs:
            _kill_group(proc)


def run_shell(command: str, cwd, timeout_sec: int, *, env: Optional[dict] = None,
              started: Optional[StartedProcesses] = None) -> subprocess.CompletedProcess:
    """셸 명령을 새 프로세스 그룹에서 돌린다. 시간이 넘거나 기다리다 끊기면(Ctrl-C) 그룹째 끝내고 예외를 그대로 올린다.
    subprocess.run의 timeout은 sh만 죽여서, 그 아래에서 돌던 claude·codex·테스트가 남아 계속 돌았다.
    started를 주면 출력을 기다리는 동안 띄운 프로세스를 거기 둔다(다른 스레드에서 기다리는 호출자가 끊길 때 직접 끝낼 수 있게).
    그 started가 이미 중단됐으면 띄우지 않고 RunStopped를 올린다."""
    proc, is_registered = None, False
    try:
        if started is not None and started.is_stopped:
            raise RunStopped(command)
        # 띄우는 것부터 정리 범위 안에 둔다. 띄운 직후에 끊겨도(종료 신호의 SystemExit) 아래에서 끝낸다.
        proc = subprocess.Popen(command, shell=True, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, start_new_session=True)
        if started is not None:
            is_registered = started.add(proc)
            if not is_registered:
                # 띄우는 사이에 중단됐다. 중단한 쪽은 이 프로세스를 모른다.
                raise RunStopped(command)
        stdout, stderr = proc.communicate(timeout=timeout_sec)
    except BaseException:
        if proc is not None:
            if is_registered and not started.discard(proc):
                proc.wait()  # 중단한 쪽이 가져가 끝내는 중이다. 여기서 또 끝내지 않고 끝나기만 기다린다.
            else:
                _kill_group(proc)
            for stream in (proc.stdout, proc.stderr):
                stream.close()
        raise
    if is_registered:
        started.discard(proc)
    return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)


def run_local(commands: dict, timeout_sec: int) -> dict:
    """리뷰어 명령을 병렬 subprocess로 실행한다. 반환: {name: 에러}"""
    # 역할의 effort가 그대로 적용되도록 CLAUDE_CODE_EFFORT_LEVEL은 넘기지 않는다(cfg.child_env).
    env = cfg.child_env(REVIEWER_ENV)
    errors, started = {}, StartedProcesses()
    with ThreadPoolExecutor(max_workers=len(commands)) as pool:
        # 띄우는 것부터 try 안에 둔다. 리뷰어를 하나씩 띄우는 사이에 끊겨도 이미 띄운 리뷰어를 끝낸다.
        try:
            futures = {name: pool.submit(run_shell, command, ROOT, timeout_sec, env=env, started=started)
                       for name, command in commands.items()}
            for name, future in futures.items():
                try:
                    r = future.result()
                    if r.returncode != 0:
                        errors[name] = f"exit {r.returncode}: {r.stderr.strip()[-300:]}"
                except subprocess.TimeoutExpired:
                    errors[name] = f"timeout {timeout_sec}s"
        except BaseException:
            # 리뷰어는 새 프로세스 그룹에서 돌아 터미널의 Ctrl-C를 받지 못한다. 기다리다 끊기면 여기서 끝낸다.
            # 아직 띄우는 중인 리뷰어는 등록할 때 중단을 보고 스스로 끝낸다(StartedProcesses).
            started.stop()
            raise
    return errors


def _overlaps(a: dict, b: dict) -> bool:
    return a["file"] == b["file"] and a["line_start"] <= b["line_end"] and b["line_start"] <= a["line_end"]


def _is_wide(finding: dict) -> bool:
    return finding["line_end"] - finding["line_start"] >= MERGE_MAX_SPAN


def _plain(text) -> str:
    """글을 견줄 때 쓰는 모양: 공백 차이와 대소문자를 지운다."""
    return " ".join(str(text or "").split()).casefold()


def _same_words(a: dict, b: dict) -> bool:
    """두 지적의 글이 같은가: 제목과 본문이 모두 같다(공백·대소문자 차이는 무시). 제목만 같은 것은 치지 않는다
    ('null check missing' 같은 제목은 다른 문제에도 붙는다)."""
    return all(_plain(a.get(key)) and _plain(a.get(key)) == _plain(b.get(key)) for key in ("title", "body"))


def _same_spot(a: dict, b: dict) -> bool:
    """두 리뷰어가 같은 문제를 따로 적었다고 볼 만한가: 같은 파일의 겹치는 범위이고, 둘 다 좁거나 둘 다 넓다.
    넓은 지적과 좁은 지적은 겹쳐도 글이 같을 때만 같은 문제로 본다.
    동의(agreed_by)는 이렇게 합쳐진 지적에만 모인다. 크기가 비슷한 범위가 겹치면 자리를 근거로 삼는다. 넓은 지적은
    많은 코드를 덮어서 자리만으로는 그 안의 좁은 지적과 같은 문제라는 근거가 못 된다. 그때는 글이 같아야 한다.
    그 대가로 같은 문제를 한 리뷰어는 함수 범위로, 다른 리뷰어는 핵심 줄로, 서로 다른 글로 적은 미확인 P1 둘은 막히지
    않는다(한쪽이 확인하면 그 지적이 막는다). 반대로 자리만 보고 동의로 세면, 리뷰어 한 명씩만 낸 서로 다른 미확인 P1 둘이
    같은 함수 안에 있다는 이유만으로 함께 막힌다."""
    return _overlaps(a, b) and (_is_wide(a) == _is_wide(b) or _same_words(a, b))


def _absorb_text(match: dict, finding: dict) -> None:
    """합쳐지는 지적의 글을 버리지 않는다. 내용이 다르면 둘 다 남기고, 더 심각한 쪽이 제목·위치가 된다
    (합친 등급과 제목·줄이 어긋나면 수정 세션이 엉뚱한 문제를 고친다)."""
    is_more_severe = finding["priority"] < match["priority"]
    first, second = (finding, dict(match)) if is_more_severe else (match, finding)
    if (first["title"], first["body"]) != (second["title"], second["body"]):
        match["body"] = f"{first['body']}\n(같은 자리의 다른 지적) {second['title']} — {second['body']}"
    # 재현 방법도 둘 다 남긴다. 수정 세션은 재현 테스트부터 쓰고, 검증 리뷰어는 이것으로 확인한다.
    repros = dict.fromkeys(r for r in (first.get("repro"), second.get("repro")) if r)
    match["repro"] = "\n".join(repros)
    for key in ("title", "line_start", "line_end"):
        match[key] = first[key]


def _merge_findings(results: dict) -> list:
    merged = []
    for name, result in results.items():
        for finding in result["findings"]:
            # 한 리뷰어가 따로 적은 지적은 서로 다른 문제다. 다른 리뷰어가 같은 자리에 낸 지적과만 합친다.
            match = next((m for m in merged if name not in m["found_by"] and _same_spot(m, finding)), None)
            if match is None:
                merged.append({**finding, "found_by": [name], "agreed_by": [name]})
                continue
            priority = min(match["priority"], finding["priority"])
            # agreed_by: 합친 등급과 같은 등급으로 지적한 리뷰어
            if finding["priority"] < match["priority"]:
                match["agreed_by"] = [name]
            elif finding["priority"] == match["priority"]:
                match["agreed_by"].append(name)
            # 합친 등급과 같은 등급으로 직접 확인한 리뷰어가 있을 때만 확인된 지적이다.
            # (미확인 P1 + 확인된 P2가 "확인된 P1"로 올라가 차단되지 않게)
            match["confirmed"] = any(
                f.get("confirmed", True) and f["priority"] == priority for f in (match, finding))
            _absorb_text(match, finding)
            match["priority"] = priority
            # 한쪽이라도 신규 문제로 봤으면 신규로 둔다(차단 판정에서 빠지지 않게).
            match["pre_existing"] = match["pre_existing"] and finding["pre_existing"]
            match["found_by"].append(name)
    merged.sort(key=lambda f: (f["priority"], f["file"], f["line_start"]))
    nits = [f for f in merged if f["priority"] == NIT_PRIORITY]
    return [f for f in merged if f["priority"] != NIT_PRIORITY] + nits[:MAX_NITS]


def _is_blocking(finding: dict) -> bool:
    """신규 P0는 항상, 신규 P1은 확인됐거나 리뷰어 2명 이상이 같은 자리를 같은 등급으로 지적했을 때 차단한다.

    confirmed는 모델이 스스로 매기므로, 그것만으로 P0를 풀면 읽기 전용 리뷰어가 확인하지 못한 심각한 문제가 통과한다.
    confirmed가 없는 이전 결과는 확인된 것으로 본다.
    """
    if finding["priority"] > BLOCKING_MAX_PRIORITY or finding["pre_existing"]:
        return False
    is_agreed = len(finding.get("agreed_by", [])) >= MIN_AGREEING_REVIEWERS
    return finding["priority"] == 0 or finding.get("confirmed", True) or is_agreed


def merge(results: dict, failed: dict, usage: Optional[dict] = None) -> dict:
    """usage는 리뷰어별 사용량이다(_collect). 결과를 내지 못한 리뷰어(failed)의 것도 들어 있다."""
    riskiest = max(results.values(), key=lambda r: r["risk"]["score"])
    findings = _merge_findings(results)
    is_incorrect = any(r["verdict"] == "patch is incorrect" for r in results.values())
    return {
        "reviewers": list(results),
        "failed": failed,
        "verdict": "patch is incorrect" if is_incorrect else "patch is correct",
        "risk": {**riskiest["risk"], "level": risk_level(riskiest["risk"]["score"])},
        "blocking": sum(1 for f in findings if _is_blocking(f)),
        "findings": findings,
        "summaries": {name: r["summary"] for name, r in results.items()},
        **({"usage": usage} if usage else {}),
    }


def _collect(raw_files: dict, reviewers: dict, runner_errors: dict) -> tuple:
    """리뷰어별 raw 출력을 읽어 (results, failed, usage)를 돌려준다.
    사용량은 결과를 쓸 수 있는지 보기 전에 따로 모은다. 비정상 종료나 틀린 형식으로 실패한 리뷰어도 쓴 비용은 쓴 것이다.
    출력을 남기지 못하고 끝난 리뷰어(시간 초과로 끊김)는 사용량을 알 수 없어 들어가지 않는다."""
    results, failed, usage = {}, {}, {}
    for name, raw in raw_files.items():
        try:
            cli, text = reviewers[name]["cli"], raw.read_text(encoding="utf-8")
            spent = raw_usage(cli, text)
            if spent:
                usage[name] = spent
            if name not in runner_errors:
                results[name] = parse_raw(cli, text)
        except (OSError, ValueError, KeyError, AttributeError) as err:
            failed[name] = f"결과 파싱 실패: {err}"
        # 실행이 실패한 리뷰어는 출력이 있어도 결과로 쓰지 않는다(위에서 사용량만 읽었다).
        if name in runner_errors:
            failed[name] = runner_errors[name]
    return results, failed, usage


# ---------- 상태·캐시 ----------

def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _clock() -> float:
    """걸린 시간을 재는 시계(초)."""
    return time.monotonic()


def _write_json_atomic(path: Path, data: dict):
    # 리캡이 쓰는 도중의 파일을 읽지 않도록 임시 파일에 쓰고 바꿔치기한다.
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def write_status(status: dict):
    """리캡이 읽는 진행 상태. state: running/done, mode: first/verify."""
    _write_json_atomic(STATUS_FILE, status)


def is_ancestor(ancestor: str, descendant: str) -> bool:
    r = subprocess.run(["git", "merge-base", "--is-ancestor", ancestor, descendant], cwd=ROOT, capture_output=True)
    return r.returncode == 0


def range_patch_id(base: str, head: str) -> str:
    """base..head 변경 내용의 지문. rebase로 커밋 해시가 바뀌어도 diff가 같으면 같다. 구할 수 없으면 빈 문자열.
    diff는 bytes 그대로 넘긴다(비 UTF-8 파일). --verbatim은 공백을 지우지 않는다(들여쓰기만 바뀐 코드는 다른 코드다)."""
    diff = subprocess.run(["git", "diff", base, head], cwd=ROOT, capture_output=True)
    if diff.returncode != 0 or not diff.stdout:
        return ""
    r = subprocess.run(["git", "patch-id", "--verbatim"], cwd=ROOT, input=diff.stdout, capture_output=True)
    fields = r.stdout.decode("ascii", errors="replace").split()
    return fields[0] if fields else ""


def is_passed(base: str, head: str) -> bool:
    """base..head 범위가 이미 통과한 리뷰 범위 안에 있는가. 기록은 '리뷰 기준 커밋 head [patch-id]' 한 줄씩이다.
    커밋이 같지 않아도 변경 내용(patch-id)이 같으면 통과로 본다. rebase 뒤 같은 diff를 다시 리뷰하지 않기 위해서다."""
    if not PASSED_FILE.exists():
        return False
    # 커밋만 본 리뷰의 기록만 쓴다(_is_vouched). 그렇지 않은 기록은 없는 것으로 보아 커밋 전체를 다시 리뷰하게 한다.
    records = [parts for parts in (line.split() for line in PASSED_FILE.read_text().splitlines())
               if len(parts) >= 2 and _is_vouched(parts[1])]
    for parts in records:
        if parts[1] == head and (parts[0] == base or is_ancestor(parts[0], base)):
            return True
    patch_ids = {parts[2] for parts in records if len(parts) == 3}
    if not patch_ids or _is_blocked(head):
        return False
    patch_id = range_patch_id(base, head)
    # 막힌 것으로 남은 변경 내용은 다른 커밋의 통과 기록으로 통과하지 못한다(차단된 커밋을 다시 rebase한 경우).
    return patch_id in patch_ids and patch_id not in _blocked_patch_ids()


def _blocked_file() -> Path:
    """차단으로 끝난 변경 내용(patch-id) 목록. 통과 기록 파일 옆에 두고 같은 잠금 아래에서 고친다."""
    return PASSED_FILE.with_name(PASSED_FILE.name + ".blocked")


def _blocked_patch_ids() -> set:
    path = _blocked_file()
    return set(path.read_text().split()) if path.exists() else set()


def _set_blocked(patch_id: str, is_blocked: bool) -> None:
    """patch_id를 막힌 목록에 넣거나 뺀다. 잠금을 쥔 쪽이 부른다. 파일은 통째로 바꿔치기한다(읽는 쪽은 잠그지 않는다)."""
    if not patch_id:
        return
    blocked = _blocked_patch_ids()
    if (patch_id in blocked) == is_blocked:
        return
    blocked = blocked | {patch_id} if is_blocked else blocked - {patch_id}
    tmp = _blocked_file().with_name(_blocked_file().name + ".tmp")
    tmp.write_text("".join(f"{line}\n" for line in sorted(blocked)))
    os.replace(tmp, _blocked_file())


def _is_vouched(head: str) -> bool:
    """head의 통과 기록을 믿어도 되는가. 보관된 결과가 '커밋만 봤다'(committed_only)고 말할 때만 믿는다.
    그 표시를 남기기 전의 버전은 커밋되지 않은 변경을 본 리뷰에서 이어진 검증 리뷰의 통과도 기록했다. 그런 기록으로
    통과시키면 로컬 수정에 가려진 채 리뷰된 커밋이 pre-push를 리뷰 없이 지난다. 표시가 없는 옛 결과의 기록은 쓰지 않고
    한 번 다시 리뷰해 새 기록으로 바꾼다. 보관된 결과가 아예 없는 기록(record_passed만 남긴 것)은 그대로 믿는다."""
    result = load_result(head)
    return result is None or result.get("committed_only") is True


def _is_blocked(head: str) -> bool:
    """head의 가장 최근 보관 결과가 차단인가. 그러면 다른 커밋의 통과 기록(patch-id)으로 이 커밋을 통과시키지 않는다.
    차단으로 끝난 리뷰가 patch-id 기록을 지우는 쪽으로 막을 수는 없다: 기준이 조상이 아니면 리뷰한 범위를 몰라 지울
    patch-id를 셀 수 없고, push가 셀 범위(원격 head, main과의 merge-base …)도 미리 알 수 없다. 그 기록은 rebase 전
    커밋 자신의 통과이기도 해서 지우면 그 커밋까지 통과를 잃는다. 이 커밋의 결과를 보는 쪽이 범위와 상관없이 맞다.
    keep_result는 차단 결과를 통과 기록을 지운 뒤에 보관하고, 다음 통과는 보관한 뒤에 기록하므로 순서도 어긋나지 않는다."""
    result = load_result(head)
    return bool(result) and result.get("blocking") != 0


def archive_result(result: dict, head: str):
    _write_json_atomic(RESULTS_DIR / f"{head}.json", result)


def load_result(head: str) -> Optional[dict]:
    path = RESULTS_DIR / f"{head}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


@contextmanager
def _passed_file_locked():
    """통과 기록 파일을 고치는 동안 쥐는 잠금. 병렬 phase의 리뷰들이 이 파일을 함께 쓴다. 줄을 지우려면 파일을 다시 써야
    하는데, 잠그지 않으면 읽은 뒤 다시 쓰기 전에 다른 리뷰가 덧붙인 통과 기록이 사라진다. 읽기만 하는 쪽(is_passed)은
    잠그지 않는다. 다시 쓸 때 파일을 통째로 바꿔치기하므로 쓰다 만 내용을 읽지 않는다."""
    PASSED_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(PASSED_FILE.with_name(PASSED_FILE.name + ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # 파일을 닫을 때 풀린다
        yield


def _add_record(base: str, head: str, patch_id: str) -> None:
    """통과 기록 한 줄을 덧붙인다. 같은 base·head의 줄이 이미 있으면 그대로 둔다. 잠금을 쥔 쪽이 부른다.
    파일은 잠근 뒤에 읽고 연다. 먼저 열면 그 사이에 바꿔치기된 옛 파일에 덧붙인다."""
    lines = PASSED_FILE.read_text().splitlines() if PASSED_FILE.exists() else []
    if any(line.split()[:2] == [base, head] for line in lines):
        return
    with PASSED_FILE.open("a") as f:
        f.write(" ".join(filter(None, [base, head, patch_id])) + "\n")


def _is_record_of(parts: list, head: str, patch_id: str) -> bool:
    """통과 기록 한 줄('리뷰 기준 커밋 head [patch-id]')이 이 head의 것이거나 같은 변경 내용의 것인가."""
    return (len(parts) >= 2 and parts[1] == head) or (bool(patch_id) and len(parts) == 3 and parts[2] == patch_id)


def _drop_records(head: str, patch_id: str) -> None:
    """head가 같은 줄과 변경 내용(patch_id)이 같은 줄을 통과 기록에서 지운다. 잠금을 쥔 쪽이 부른다."""
    if not PASSED_FILE.exists():
        return
    lines = PASSED_FILE.read_text().splitlines()
    kept = [line for line in lines if not _is_record_of(line.split(), head, patch_id)]
    if len(kept) != len(lines):
        tmp = PASSED_FILE.with_name(PASSED_FILE.name + ".tmp")
        tmp.write_text("".join(f"{line}\n" for line in kept))
        os.replace(tmp, PASSED_FILE)


def record_passed(base: str, head: str):
    """base..head를 통과로 남긴다(기록만). 리뷰 결과와 함께 남길 때는 keep_result를 쓴다.
    덧붙일지는 잠근 뒤에 파일에 있는 줄을 보고 정한다. 잠그기 전에 is_passed로 보고 건너뛰면, 그 사이에 다른 리뷰가
    그 기록을 지웠을 때 통과가 남지 않는다."""
    patch_id = range_patch_id(base, head)
    with _passed_file_locked():
        _add_record(base, head, patch_id)


def keep_result(result: dict, range_start: str, head: str, *, diverged_from: str = "") -> None:
    """result를 head의 리뷰 결과로 보관하고 통과 기록을 그 결과에 맞춘다. 차단 지적이 0건이면 range_start..head를
    통과로 남기고, 아니면 head의 통과 기록을 지운다(차단 건수가 없는 결과도 통과로 치지 않는다).
    통과했던 커밋을 다시 리뷰해 차단으로 끝났으면 예전 통과는 더는 그 커밋의 결과가 아니다. 남겨 두면 통과 기록만 보는 쪽
    (pre-push, run_phases의 merge)이 보관된 결과는 차단인 커밋을 통과로 믿는다. 지우는 것은 head가 같은 줄과
    range_start..head와 변경 내용(patch-id)이 같은 줄이다. 뒤의 것은 rebase 전 커밋의 기록이고, 남으면 같은 diff라는
    이유로 다시 통과가 된다.

    보관과 기록 갱신은 통과 기록 파일의 잠금 하나 안에서 한다. 따로 하면 같은 커밋의 두 리뷰가 엇갈려 끝날 때 보관본과
    통과 기록이 서로 다른 리뷰의 것이 된다: 차단 리뷰가 결과를 보관하고 기록을 지우기 전에 다른 리뷰가 통과로 끝나면,
    보관본은 통과인데 통과 기록이 없다(순서가 반대면 차단 결과에 통과 기록이 남는다). 잠금 안에서는 git을 부르지 않는다.
    읽는 쪽은 잠그지 않으므로, 도중의 상태를 봐도 '결과는 차단인데 통과 기록이 있는' 순간이 없게 순서를 둔다:
    차단 결과는 기록부터 지운 뒤에 보관하고, 통과 결과는 보관한 뒤에 기록한다.

    range_start가 비었으면(범위의 시작을 모름) 통과는 기록하지 않는다. 어디서부터 봤는지 모르는 통과를 남기면 리뷰가
    보지 않은 범위까지 통과가 된다. 차단일 때는 head가 같은 줄만 지운다.

    diverged_from: 범위를 모르는 차단 결과에서, 기준과 head가 갈라진 커밋. 그곳부터의 변경 내용(patch-id)을 막힌 것으로
    남긴다. 같은 내용의 옛 통과 기록은 그 커밋 자신의 통과라 지우지 않는다. 대신 막힌 내용은 다른 커밋의 기록으로
    통과하지 못하게 한다(is_passed). 지우지 않으면 막힌 커밋을 다시 rebase했을 때 새 커밋에는 보관된 결과가 없어
    옛 기록으로 통과한다. 그 내용이 리뷰를 통과하면 막힌 표시를 지운다."""
    patch_id = range_patch_id(range_start, head) if range_start else ""
    blocked_patch_id = patch_id or (range_patch_id(diverged_from, head) if diverged_from else "")
    # 어디서부터 본 결과인지를 결과에 함께 남긴다. 읽는 쪽(run_phases의 merge)이 기준 커밋에서 다시 셈하면, 기준이 head의
    # 조상이 아닌 리뷰에서 실제로 본 것보다 넓은 범위를 본 것으로 읽는다.
    result = {**result, **({"range_start": range_start} if range_start else {})}
    with _passed_file_locked():
        if result.get("blocking") == 0:
            archive_result(result, head)
            if range_start:
                _add_record(range_start, head, patch_id)
                _set_blocked(patch_id, False)
        else:
            _set_blocked(blocked_patch_id, True)
            _drop_records(head, patch_id)
            archive_result(result, head)


# ---------- 실행 ----------

def _select(config: dict, base: str, head: Optional[str], previous: Optional[dict], only: Optional[list]) -> list:
    """이번 리뷰를 돌릴 리뷰어 이름."""
    if only:
        return only
    if previous:
        # 검증 리뷰는 차단 지적을 낸 리뷰어만 다시 돈다.
        names = [r["name"] for r in config["roles"]["reviewers"]]
        found = {n for f in blocking_findings(previous) for n in f.get("found_by", [])}
        return [n for n in names if n in found] or names
    return choose_reviewers(config, changed_lines(review_range(base, head)))


def carry_unresolved(merged: dict, previous: dict, results: dict) -> dict:
    """검증 리뷰어가 모두 해결로 확인하지 않은 이전 차단 지적을 결과에 이어 붙인다.

    리뷰어가 남은 지적을 다시 적는 것을 빠뜨려도 미수정 P0/P1이 통과하지 않게 한다.
    """
    resolved_sets = [set(r.get("resolved", [])) for r in results.values()]
    resolved = set.intersection(*resolved_sets) if resolved_sets else set()
    unresolved = [f for n, f in enumerate(blocking_findings(previous), 1) if n not in resolved]
    # 남은 지적은 원래 속성 그대로 둔다. 같은 자리를 미확인·기존 문제로 약하게 다시 보고한 것만 버리고,
    # 같은 자리의 새 차단 지적은 남긴다.
    findings = [m for m in merged["findings"]
                if _is_blocking(m) or not any(_overlaps(f, m) for f in unresolved)]
    findings += [{**f, "carried": True} for f in unresolved]
    findings.sort(key=lambda f: (f["priority"], f["file"], f["line_start"]))
    return {**merged, "findings": findings, "blocking": sum(1 for f in findings if _is_blocking(f))}


def _run_reviewers(reviewers: dict, prompt: str, timeout_sec: int, work_dir: Optional[Path]) -> tuple:
    """리뷰어들을 돌려 (results, failed, usage)를 돌려준다(_collect).

    work_dir를 주지 않으면 실행마다 새 폴더를 만들고 끝나면 지운다.
    동시에 도는 리뷰(백그라운드 push 등)가 서로의 파일을 덮지 않게 하기 위해서다.
    """
    own_dir = work_dir is None
    if own_dir:
        REVIEW_DIR.mkdir(parents=True, exist_ok=True)
        work_dir = Path(tempfile.mkdtemp(prefix="run-", dir=REVIEW_DIR))
    try:
        work_dir.mkdir(parents=True, exist_ok=True)
        prompt_file = work_dir / "review-prompt.md"
        prompt_file.write_text(prompt, encoding="utf-8")
        raw_files = {name: work_dir / f"review-{name}.raw.json" for name in reviewers}
        for raw in raw_files.values():
            raw.unlink(missing_ok=True)
        commands = {name: reviewer_command(r, prompt_file, raw_files[name]) for name, r in reviewers.items()}
        return _collect(raw_files, reviewers, run_local(commands, timeout_sec))
    finally:
        if own_dir:
            shutil.rmtree(work_dir, ignore_errors=True)


def _range_start(base: str, head: str) -> str:
    """리뷰한 범위가 시작하는 커밋(base와 head가 갈라진 곳). 구하지 못하면 빈 문자열.
    리뷰어가 다 돈 뒤에 이것을 구하지 못했다고 예외로 끝나면 나온 결과가 리뷰 실패로 바뀐다. 결과는 돌려주고,
    시작을 모르는 범위를 어떻게 기록할지는 keep_result가 정한다."""
    try:
        return merge_base(base, head)
    except ReviewError:
        return ""


def run_review(base: str, out: Path, *, config: Optional[dict] = None, work_dir: Optional[Path] = None,
               only: Optional[list] = None, head: Optional[str] = None, previous: Optional[dict] = None) -> dict:
    """리뷰를 돌려 병합 결과를 out에 쓰고 돌려준다. previous가 있으면 검증 리뷰다.
    검증 리뷰는 인자 base를 쓰지 않고 이전 리뷰의 기준으로 돈다(previous_base). 부르는 쪽이 넘기는 브랜치 이름은
    그 사이에 움직였을 수 있다.

    기준과 대상은 시작할 때 한 번 커밋으로 풀고, 그 뒤로 git에 넘기는 것은 그 커밋뿐이다(리뷰어 선택, 커밋 제목, LESSONS,
    프롬프트의 diff 명령, 통과로 기록하는 범위). 이름을 그대로 넘기면 리뷰가 도는 몇 분 사이에 그 브랜치가 움직였을 때
    리뷰어가 본 범위와 통과로 기록한 범위가 달라진다. 결과의 base에는 받은 이름을 남긴다(사람이 읽는 값)."""
    config = config or cfg.load_config()
    if previous:
        base_commit = resolve_commit(previous_base(previous))
        base = previous.get("base") or base_commit
    else:
        base_commit = resolve_commit(base)
    reviewed_head = resolve_commit(head or "HEAD")
    # head를 주지 않은 리뷰는 작업 트리까지 본다. 그때는 리뷰어에게도 커밋을 주지 않는다.
    head = reviewed_head if head else None
    is_commit_at_start = bool(head) or is_worktree_clean()
    selected = _select(config, base_commit, head, previous, only)
    reviewers = {r["name"]: r for r in config["roles"]["reviewers"] if r["name"] in selected}
    unknown = set(selected) - set(reviewers)
    if unknown or not reviewers:
        raise ReviewError(f"설정에 없는 리뷰어: {sorted(unknown)}")

    mode = "verify" if previous else "first"
    status = {"state": "running", "mode": mode, "reviewers": list(reviewers), "started_at": _now()}
    write_status(status)
    rubric = base_rubric(base_commit)
    if previous:
        prompt = build_verify_prompt({**previous, "base_commit": base_commit}, head, rubric=rubric)
    else:
        prompt = build_prompt(base_commit, head=head, intent=tuple(commit_subjects(base_commit, head)),
                              lessons=tuple(review_lessons(base_commit, head)), rubric=rubric)
    started = _clock()
    results, failed, usage = _run_reviewers(reviewers, prompt, config["timeouts_sec"]["review"], work_dir)
    # 리뷰어들이 함께 도는 동안의 실제 시간(가장 느린 리뷰어의 시간). 리뷰가 느릴 때 먼저 볼 숫자다.
    duration = int(_clock() - started)
    if not results:
        # 결과 파일을 남기지 않는 끝이라, 쓴 사용량은 상태 파일과 예외에 실어 둔다.
        write_status({**status, "state": "failed", "finished_at": _now(), **({"usage": usage} if usage else {})})
        raise ReviewError(f"모든 리뷰어 실패: {failed}", usage=usage)

    round_no = previous.get("round", 0) + 1 if previous else 0
    # 작업 트리를 본 리뷰는 시작할 때도 끝날 때도 트리가 깨끗하고 그 사이 HEAD가 그대로였을 때만 그 커밋을 본 것이다
    # (끝에만 보면 도는 동안 커밋된 변경이 시작 때 HEAD의 결과로 남는다).
    is_committed = bool(head) or (is_commit_at_start and is_worktree_clean() and resolve_commit("HEAD") == reviewed_head)
    # 결과에 커밋된 내용만 봤는지 남긴다. pre-push 게이트는 막힌 직전 결과를 이어받아 그 head부터의 수정만 검증하는데,
    # 커밋되지 않은 변경이 섞인 리뷰를 이어받으면 그 변경에 가려졌던 커밋의 결함을 어느 리뷰도 보지 않는다.
    # 검증 리뷰는 이전 head부터만 보므로, 이전 리뷰가 커밋만 봤다고 남긴 경우에만 이 값을 이어 참으로 둔다.
    committed_only = is_committed and (not previous or previous.get("committed_only") is True)
    merged = {"base": base, "base_commit": base_commit, "head": reviewed_head, "mode": mode, "round": round_no,
              "duration_sec": duration, "committed_only": committed_only, **merge(results, failed, usage)}
    if previous:
        merged = carry_unresolved(merged, previous, results)
        if previous["risk"]["score"] > merged["risk"]["score"]:
            merged["risk"] = previous["risk"]  # 검증 리뷰는 수정분만 보므로 위험도는 첫 리뷰 값을 유지한다
    _write_json_atomic(out, merged)
    write_status({**status, "state": "done", "finished_at": _now(), "blocking": merged["blocking"]})
    # 커밋되지 않은 변경이 섞인 리뷰는 커밋의 기록으로 남기지 않는다(PR 단계·pre-push가 그 커밋의 결과로 믿는다).
    if is_committed and not committed_only:
        # 이번 리뷰는 커밋을 봤지만 이어받은 첫 리뷰가 커밋되지 않은 변경을 봤다(또는 그것을 남기지 않은 옛 결과다).
        # 검증 리뷰는 수정분만 보므로, 이 사슬의 통과를 기록하면 로컬 수정에 가려진 채 리뷰된 커밋이 pre-push를
        # 리뷰 없이 지난다. 통과는 남기지 않아 커밋 전체를 보는 리뷰를 다시 거치게 한다. 차단은 범위 없이 보관해
        # 이 커밋의 예전 통과를 지운다.
        if merged["blocking"]:
            keep_result(merged, "", reviewed_head, diverged_from=_range_start(base_commit, reviewed_head))
    elif head:
        # 커밋을 준 리뷰는 `기준...head`를 본다: 둘이 갈라진 커밋부터다.
        keep_result(merged, _range_start(base_commit, reviewed_head), reviewed_head)
    elif is_committed:
        # 작업 트리를 본 리뷰는 `git diff <기준>`을 본다. 위에서 그 커밋을 본 것임을 확인했다(is_committed).
        if is_ancestor(base_commit, reviewed_head):
            keep_result(merged, base_commit, reviewed_head)
        elif merged["blocking"]:
            # 기준이 HEAD의 조상이 아니면 '기준..HEAD' 범위의 리뷰가 아니다. 리뷰어는 기준의 내용과 견준 차이를 봤고,
            # 둘이 갈라진 곳부터를 통과로 남기면 보지 않은 변경(기준에도 똑같이 든 변경)까지 통과가 된다. 그래서 통과는
            # 남기지 않는다. 차단은 다르다: 범위는 몰라도 이 커밋에서 고칠 것이 나왔으므로 결과를 보관하고 예전 통과를 지운다.
            keep_result(merged, "", reviewed_head, diverged_from=_range_start(base_commit, reviewed_head))
    return merged


def blocking_findings(merged: dict) -> list:
    return [f for f in merged["findings"] if _is_blocking(f)]


def build_fix_prompt(merged: dict, project: str) -> str:
    items = "\n".join(
        f"- [P{f['priority']}] {f['file']}:{f['line_start']} {f['title']} — {f['body']}"
        + (f" (재현: {f['repro']})" if f.get("repro") else "")
        for f in blocking_findings(merged)
    )
    return (
        f"당신은 {project} 프로젝트의 개발자입니다. 코드 리뷰에서 아래 차단 이슈(P0/P1)가 나왔습니다.\n\n"
        f"## 리뷰 지적사항\n\n{items}\n\n"
        "## 작업 규칙\n\n"
        "1. 지적된 문제만 고쳐라. 다른 리팩터링이나 기능 추가를 하지 마라.\n"
        "2. 지적된 자리만이 아니라 같은 종류의 문제가 있는 모든 자리를 찾아 함께 고쳐라. "
        "한 자리만 고치면 다음 리뷰가 같은 문제를 다른 자리에서 다시 찾는다.\n"
        "3. 각 수정에는 문제를 재현하는 테스트를 먼저 추가하라. 기존 테스트를 깨뜨리지 마라.\n"
        "4. 각 지적의 원인을 규칙 한 줄(300자 이하)로 docs/LESSONS.md에 추가하라. "
        "형식: `- [YYYY-MM-DD] 규칙. 원인: … (출처: review) [키: 관련 경로나 단어, …]`. 같은 규칙이 있으면 새 줄을 붙이지 말고 그 줄을 고쳐라.\n"
        "5. 커밋하지 마라. 실행기가 커밋한다.\n"
    )


def format_summary(merged: dict) -> str:
    risk = merged["risk"]
    mode = " (검증 리뷰)" if merged.get("mode") == "verify" else ""
    usage = merged.get("usage") or {}
    cost = " | 비용(목록가 추정): " + ", ".join(f"{name} ${u['cost_usd']:.2f}" for name, u in usage.items()) if usage else ""
    seconds = merged.get("duration_sec")
    took = f" | 걸린 시간 {seconds // 60}분 {seconds % 60}초" if seconds is not None else ""
    lines = [
        f"## 리뷰 결과{mode} — {merged['verdict']} | risk {risk['level']} ({risk['score']}) | 차단 {merged['blocking']}건",
        f"리뷰어: {', '.join(merged['reviewers'])}" + (f" | 실패: {merged['failed']}" if merged["failed"] else "")
        + cost + took,
        "",
    ]
    for f in merged["findings"]:
        tag = (" (기존)" if f["pre_existing"] else "") + ("" if f.get("confirmed", True) else " (미확인)")
        lines.append(f"- P{f['priority']}{tag} {f['file']}:{f['line_start']} {f['title']} [{'+'.join(f['found_by'])}]")
    return "\n".join(lines)


def _require_previous_base(base: Optional[str], previous: dict) -> None:
    """검증 리뷰를 이전 리뷰의 기준으로 돌릴 수 있는지 리뷰어를 띄우기 전에 확인한다. 아니면 ReviewError.
    이전 결과에 기준 커밋이 남아 있어야 하고(previous_base), 따로 준 --base는 그 커밋과 같아야 한다.
    검증 리뷰는 이전 리뷰의 기준으로만 돈다. 다른 base를 조용히 버리면 부른 사람은 자기가 준 기준으로 판정됐다고 믿는다."""
    expected = previous_base(previous)
    if base and resolve_commit(base) != resolve_commit(expected):
        raise ReviewError(f"--base({base})가 이전 리뷰의 기준({expected})과 다른 커밋이다. 검증 리뷰는 이전 리뷰의 기준으로만 "
                          "돈다. --base를 빼고 다시 실행하거나, 기준을 바꾸려면 --previous 없이 처음부터 리뷰한다")


def main():
    parser = argparse.ArgumentParser(description="Harness 교차 코드 리뷰")
    parser.add_argument("--base", help=f"비교 기준 브랜치/커밋 (기본 {DEFAULT_BASE}. --previous를 주면 그 리뷰의 기준)")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="병합 결과 JSON 경로")
    parser.add_argument("--reviewers", help="쉼표로 구분한 리뷰어 이름 (기본: 변경 크기로 자동 선택)")
    parser.add_argument("--head", help="base...HEAD 커밋 범위만 리뷰 (pre-push)")
    parser.add_argument("--previous", type=Path, help="이 결과의 차단 지적만 검증한다(수정분만 리뷰)")
    args = parser.parse_args()

    only = args.reviewers.split(",") if args.reviewers else None
    previous = json.loads(args.previous.read_text(encoding="utf-8")) if args.previous else None
    try:
        if previous:
            _require_previous_base(args.base, previous)
        merged = run_review(args.base or DEFAULT_BASE, args.out, only=only, head=args.head, previous=previous)
    except (ReviewError, cfg.ConfigError) as err:
        print(f"ERROR: {err}", file=sys.stderr)
        sys.exit(EXIT_ALL_FAILED)
    print(format_summary(merged))
    print(f"\n결과: {args.out}")
    sys.exit(EXIT_BLOCKING if merged["blocking"] else 0)


if __name__ == "__main__":
    exit_on_termination()
    main()
