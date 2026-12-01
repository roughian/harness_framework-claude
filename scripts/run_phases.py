#!/usr/bin/env python3
"""
독립 phase 병렬 실행 — 지금 시작할 수 있는 phase를 parallel.max_worktrees개까지 worktree로 함께 띄운다.

시작 조건: status가 pending이고, depends_on의 phase가 모두 completed(이 폴더의 브랜치에 merge됨)이며, 아직 띄우지 않았다.
동시 실행 자리는 실제로 돌고 있는 phase만 쓴다. 끝나서 merge나 사람의 결정을 기다리는 phase, 죽은 phase는 자리를 비운다.

--watch: 끝날 때까지 돈다. 띄우기 → 기다리기 → 리뷰를 통과한 phase를 merge → 다음 묶음 띄우기를 되풀이하고,
  돌고 있는 것도 새로 띄울 것도 없으면 결과(merge된 것, 사람이 정해야 하는 것, 기다리는 것)를 모아 알리고 끝난다.
  이유: 한 묶음이 끝날 때마다 누군가 merge하고 다시 실행해 주기를 기다리면, 그 사이가 통째로 빈 시간이 된다.
  합치는 것은 리뷰 게이트를 통과한 커밋이고(그 커밋의 최신 리뷰 결과가 합치려는 범위를 본 것이고 차단 지적이 없어야 한다)
  위험도가 parallel.auto_merge_max_risk(기본 high) 이하인 phase뿐이다.
  고정 AC(step의 ac_files, 설정의 fixed_ac_paths 아래 파일)를 바꾼 phase는 리뷰를 통과했어도 합치지 않고 사람에게 넘긴다.
  합치기 전에 충돌을 메모리에서 먼저 확인하므로, 충돌하는 phase 때문에 이 폴더가 바뀌는 일은 없다.
  merge가 들여올 경로에 git에 없는 로컬 파일(무시되는 파일 포함)이 있으면 덮어쓰지 않고 사람에게 넘긴다.
--watch 없이는 한 번 띄우고 끝난다. 앞선 phase를 merge한 뒤 다시 실행하면 다음 묶음이 시작된다.

worktree는 커밋된 내용으로 만들어진다. phases/ 파일이나 그 phase의 고정 AC(ac_files, fixed_ac_paths)가 커밋되지 않았으면
그 phase는 띄우지 않고 실패로 끝난다.
git이 무시하는 로컬 파일(.env 등)은 .worktreeinclude에 적힌 것만 새 worktree로 복사한다.
worktree에서도 무시되는 파일만 복사한다. 무시 규칙이 커밋되지 않았거나 worktree에서는 추적 중인 파일은
복사하면 그 phase의 커밋에 실리므로 복사하지 않고 알린다.

Usage:
    python3 scripts/run_phases.py [--watch] [--dry-run]

Exit code: --watch 없이 — 0 정상 / 1 띄우지 못한 phase나 끝내지 못하고 죽은 phase가 있음
           --watch — 0 남은 phase가 모두 merge됨 / 1 사람이 정해야 하는 phase나 기다리는 phase가 남음
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

import config as cfg
import herdr_layout
import phase_marker
import review

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MAX_WORKTREES = 3
# execute.py가 phase를 마무리하며 남기는 상태. 실행은 끝났고 merge나 사람의 결정을 기다린다.
SETTLED_STATUSES = ("completed", "blocked", "error")
# 띄운 phase가 끝내지 못하고 죽은 상태(phase_state). 실행 중이 아닌데 마무리 기록도 없다.
STALLED = "stalled"
RUNNING = "running"
WATCH_POLL_SEC = 20
# herdr pane에서 띄운 execute.py가 실행 표시를 남기기까지의 여유. 띄운 지 이 시간 안에는 표시가 없어도 돌고 있다고 본다.
LAUNCH_GRACE_SEC = 60
MERGE_MSG = "chore({name}): merge reviewed phase"
# push 전에 사람이 리뷰 결과를 봐야 하는 위험도(execute.py --push가 push를 생략하는 등급과 같다).
LOOK_BEFORE_PUSH_RISK = ("high", "critical")
# execute.py를 이 폴더에서 직접 돌리다 끝내지 못한 phase의 상태. worktree가 없어 이 폴더의 index에만 남는다.
STUCK_STATUSES = ("blocked", "error")
# 새 worktree로 복사할, git이 무시하는 로컬 파일 목록(gitignore 문법). Claude Code가 자기 worktree에 쓰는 것과 같은 파일이다.
WORKTREE_INCLUDE = ".worktreeinclude"
# phase를 띄우다 바깥 것이 실패할 때 올라오는 예외. 그 phase 하나의 실패로 다룬다(start_phase).
# RuntimeError: git worktree·herdr 명령이 실패했다 / CalledProcessError: herdr pane에 명령을 넣지 못했다 /
# OSError: 실행 파일이 없다, 로컬 파일을 복사하지 못했다, execute.py를 띄우지 못했다 / ValueError: phase index나 herdr 응답을 읽을 수 없다.
# 이 밖의 예외는 프로그램 오류라 잡지 않는다.
LAUNCH_ERRORS = (RuntimeError, OSError, subprocess.SubprocessError, ValueError)


def _clock() -> float:
    return time.monotonic()


def read_index(root: Path) -> dict:
    return json.loads((root / "phases" / "index.json").read_text(encoding="utf-8"))


def ready_phases(index: dict, running: set, limit: int, idle: frozenset = frozenset()) -> tuple:
    """(지금 띄울 phase 목록, 기다리는 이유 목록). limit은 동시 실행 상한(running 포함).
    idle(돌지 않는 채 worktree만 남은 phase: 죽었거나, 끝나서 merge·사람의 결정을 기다린다)은 다시 띄우지도,
    상한에 세지도 않는다."""
    status = {p["dir"]: p.get("status") for p in index.get("phases", [])}
    # merge가 끝난 phase의 worktree는 남아 있어도 돌고 있지 않다.
    running = {name for name in running if status.get(name) != "completed"}
    ready, waiting = [], []
    for phase in index.get("phases", []):
        name = phase["dir"]
        if status[name] != "pending" or name in running or name in idle:
            continue
        pending_deps = [d for d in phase.get("depends_on", []) if status.get(d) != "completed"]
        if pending_deps:
            waiting.append(f"{name}: {', '.join(pending_deps)} 끝나기를 기다림")
        elif len(running) + len(ready) >= limit:
            waiting.append(f"{name}: 동시 실행 상한 {limit}개 도달")
        else:
            ready.append(phase)
    return ready, waiting


def launched_phases(root: Path) -> dict:
    """{phase: worktree 경로}. feat-<phase> 브랜치를 가진 worktree = 이미 띄운 phase(execute.py는 phase마다 이 브랜치에서 돈다)."""
    r = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=root, capture_output=True, text=True)
    launched, path = {}, None
    for line in r.stdout.splitlines():
        if line.startswith("worktree "):
            path = Path(line.removeprefix("worktree "))
        elif line.startswith("branch refs/heads/feat-") and path:
            launched[line.removeprefix("branch refs/heads/feat-")] = path
    return launched


def worktree_status(worktree: Path, name: str) -> str:
    """그 worktree의 phases/index.json에 적힌 이 phase의 상태. execute.py는 끝날 때 자기 worktree의 index를 고친다."""
    try:
        index = json.loads((worktree / "phases" / "index.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "pending"
    return next((p.get("status", "pending") for p in index.get("phases", []) if p.get("dir") == name), "pending")


def phase_state(worktree: Path, name: str) -> str:
    """띄운 phase의 지금 상태. running(돌고 있음) / completed·blocked·error(마무리됨: merge나 사람의 결정을 기다린다) /
    stalled(끝내지 못하고 죽음)."""
    if phase_marker.is_running(worktree, name):
        return RUNNING
    status = worktree_status(worktree, name)
    return status if status in SETTLED_STATUSES else STALLED


def is_stalled(worktree: Path, name: str) -> bool:
    """띄운 phase가 끝내지 못하고 죽었는가: 실행 중이 아닌데 마무리 기록도 없다.
    마무리된 phase(SETTLED_STATUSES)는 merge나 사람의 결정을 기다리는 중이라 멈춘 것이 아니다."""
    return phase_state(worktree, name) == STALLED


def launched_states(root: Path, index: dict) -> dict:
    """{phase: (worktree 경로, 상태)}. 이 폴더의 index에서 아직 pending인 것만 본다.
    이미 merge된 phase(completed)의 worktree는 남아 있을 뿐이다."""
    status = {p["dir"]: p.get("status") for p in index.get("phases", [])}
    return {name: (path, phase_state(path, name)) for name, path in launched_phases(root).items()
            if status.get(name) == "pending"}


def plan_waves(index: dict, blocked: frozenset = frozenset()) -> tuple:
    """(묶음 목록, 시작할 수 없는 phase 목록). 묶음은 함께 시작할 수 있는 pending phase 이름들이고,
    앞 묶음이 merge되면 다음 묶음이 시작된다. 막힌 phase, 없는 phase, 서로를 기다리는 phase와 그 뒤의 것은 시작할 수 없다.
    blocked: 띄웠지만 worktree에서 막히거나 죽은 phase(이 폴더의 index에는 아직 pending으로 남아 있다)."""
    phases = index.get("phases", [])
    status = {p["dir"]: p.get("status") for p in phases}
    waits = {p["dir"]: [d for d in p.get("depends_on", []) if status.get(d) != "completed"]
             for p in phases if status[p["dir"]] == "pending"}
    waves, placed = [], set()
    while True:
        wave = [name for name, deps in waits.items()
                if name not in placed and name not in blocked and all(d in placed for d in deps)]
        if not wave:
            return waves, [name for name in waits if name not in placed]
        waves.append(wave)
        placed.update(wave)


def stuck_phases(states: dict) -> frozenset:
    """띄웠지만 사람이 풀어 줘야 다시 도는 phase(막힘·오류·죽음)."""
    return frozenset(name for name, (_, state) in states.items() if state in ("blocked", "error", STALLED))


def print_plan(index: dict, limit: int, blocked: frozenset = frozenset()) -> None:
    waves, stuck = plan_waves(index, blocked)
    count = sum(len(wave) for wave in waves)
    if not count and not stuck:
        return
    widest = max((len(wave) for wave in waves), default=0)
    print(f"계획: 남은 phase {count + len(stuck)}개, {len(waves)}묶음, 한 번에 최대 {min(widest, limit)}개")
    for number, wave in enumerate(waves, 1):
        print(f"  {number}묶음: {', '.join(wave)}")
    if stuck:
        print(f"  시작할 수 없음: {', '.join(stuck)} — 막혔거나, 막힌 phase·없는 phase·서로를 기다리는 phase 뒤에 있다")
    if count > 2 and len(waves) == count:
        print("  모든 phase가 한 줄로 이어져 있어 하나씩만 돈다. 서로의 산출물이 정말 필요한 것만 depends_on에 남긴다")


def current_branch(root: Path) -> str:
    """이 폴더가 올라가 있는 브랜치. 브랜치 위가 아니면(detached HEAD) 빈 문자열."""
    r = subprocess.run(["git", "symbolic-ref", "--short", "-q", "HEAD"], cwd=root, capture_output=True, text=True)
    return r.stdout.strip()


def _git_out(root: Path, *args) -> str:
    """git 명령의 출력. 실패하면 빈 문자열."""
    r = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def reviewed_tip(root: Path, name: str, target: str) -> str:
    """리뷰 게이트를 통과한 feat-<name>의 끝 커밋. 통과 기록이 없으면 빈 문자열.
    execute.py의 리뷰 게이트는 차단 지적 없이 끝나면 그 커밋을 작업 폴더 밖(.git/harness-review/passed)에 남긴다.
    worktree 안의 index.json은 그 phase의 worker가 고칠 수 있는 파일이라 합치는 근거로 쓰지 않는다.
    통과 뒤에 커밋이 더 붙은 브랜치도 통과로 보지 않는다."""
    head = _git_out(root, "rev-parse", "--verify", "-q", f"feat-{name}^{{commit}}")
    base = _git_out(root, "merge-base", target, head) if head else ""
    return head if base and review.is_passed(base, head) else ""


def tip_review(head: str) -> dict:
    """그 커밋의 리뷰 결과 보관본(.git/harness-review/results). 없으면 빈 dict.
    같은 커밋을 다시 리뷰하면 덮어쓰므로 그 커밋의 가장 최근 결과다."""
    return review.load_result(head) or {}


def risk_of(result: dict) -> tuple:
    """(위험도 등급, 점수). 리뷰 결과에 없으면 ("", None)."""
    risk = result.get("risk") or {}
    return risk.get("level") or "", risk.get("score")


def reviewed_from(root: Path, result: dict, head: str) -> str:
    """보관된 리뷰 결과가 본 범위의 시작 커밋. 알 수 없으면 빈 문자열.
    결과에 남은 값(range_start)을 쓴다. 그것을 남기기 전의 결과는 기준 커밋(base_commit, 없으면 커밋 해시인 base)이
    head의 조상일 때만 그 커밋부터 봤다고 본다. 조상이 아닌 기준으로 작업 트리를 본 리뷰는 둘이 갈라진 곳부터가 아니라
    기준의 내용과 견준 차이를 본 것이라(같은 변경이 양쪽에 있으면 빈 diff다) 어디서부터 봤는지 말할 수 없다.
    브랜치 이름으로 남은 base도 그 뒤에 움직였을 수 있어 쓰지 않는다."""
    start = result.get("range_start")
    if isinstance(start, str) and review.FULL_SHA.fullmatch(start):
        return start
    base = result.get("base_commit") or result.get("base")
    if not isinstance(base, str) or not review.FULL_SHA.fullmatch(base):
        return ""
    return base if _is_ancestor(root, base, head) else ""


def _is_ancestor(root: Path, ancestor: str, descendant: str) -> bool:
    r = subprocess.run(["git", "merge-base", "--is-ancestor", ancestor, descendant], cwd=root, capture_output=True)
    return r.returncode == 0


def configured_fixed_paths(root: Path, start: str) -> Optional[list]:
    """start 커밋의 harness.config.json에 적힌 fixed_ac_paths. 그 커밋에 설정 파일이 없으면 빈 목록, 읽을 수 없으면 None.
    --watch를 띄울 때 읽은 설정만 쓰면, 도는 동안 합쳐진 phase가 보호할 폴더를 더했을 때 그 뒤에 시작한 phase를
    옛 목록으로 보게 된다. phase마다 그 phase가 시작한 커밋의 설정을 읽는다(ac_files를 읽는 곳과 같다)."""
    spec = f"{start}:{cfg.CONFIG_FILE.name}"
    if subprocess.run(["git", "cat-file", "-e", spec], cwd=root, capture_output=True).returncode != 0:
        return []
    try:
        paths = json.loads(_git_out(root, "show", spec)).get("fixed_ac_paths")
    except (ValueError, AttributeError):
        return None
    if paths is None:
        return []
    # 그 커밋의 설정은 읽을 때 검사(config._validate)를 거치지 않았다. 목록이 아닌 값을 그대로 쓰면 엉뚱한 경로들을 본다.
    is_readable = isinstance(paths, list) and all(isinstance(path, str) and path for path in paths)
    return paths if is_readable else None


def fixed_ac_of(root: Path, start: str, name: str, fixed_paths=()) -> Optional[list]:
    """이 phase의 고정 AC 경로: 모든 step의 ac_files와 설정의 fixed_ac_paths(시작 커밋의 설정과, 부른 쪽이 넘긴
    fixed_paths). phase 정의나 그 커밋의 설정을 읽을 수 없으면 None.
    ac_files는 합치려는 범위의 시작 커밋(start)에 있는 정의에서 읽는다. worktree나 끝 커밋의 index.json은 그 phase의
    worker가 고칠 수 있는 파일이라, 거기서 읽으면 AC를 고친 쪽이 목록에서 그 파일을 빼는 것으로 확인을 피할 수 있다."""
    configured = configured_fixed_paths(root, start)
    if configured is None:
        return None
    try:
        steps = json.loads(_git_out(root, "show", f"{start}:phases/{name}/index.json"))["steps"]
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(steps, list):
        return None
    listed = []
    for step in steps:
        files = step.get("ac_files") if isinstance(step, dict) else None
        # 목록이 아닌 값(글자 하나로 적은 경로 등)을 그대로 돌리면 엉뚱한 경로들을 보게 된다. 읽을 수 없는 정의로 본다.
        if not isinstance(step, dict) or not isinstance(files or [], list):
            return None
        if any(not isinstance(path, str) or not path for path in files or []):
            return None
        listed += files or []
    return list(dict.fromkeys([*listed, *configured, *fixed_paths]))


def changed_between(root: Path, start: str, head: str, paths: list) -> Optional[list]:
    """start와 head 사이에 paths(폴더·파일) 아래에서 고치거나 만들거나 지운 파일. 확인하지 못했으면 None.
    경로는 적힌 글자 그대로 맞춘다(--literal-pathspecs). `[id].test.tsx` 같은 이름의 [ ] * ? 를 git이 패턴으로 읽으면
    다른 파일(`i.test.tsx`)까지 가리킨다. 옮긴 파일은 지운 이름과 새 이름을 둘 다 낸다(--no-renames)."""
    r = subprocess.run(["git", "--literal-pathspecs", "diff", "--name-only", "--no-renames", "-z", start, head,
                        "--", *paths], cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        return None
    return [path for path in r.stdout.split("\0") if path]


def is_merging(root: Path) -> bool:
    return bool(_git_out(root, "rev-parse", "-q", "--verify", "MERGE_HEAD"))


def merge_conflicts(root: Path, target: str, branch: str) -> tuple:
    """(합친 결과의 tree, 충돌 파일 목록, 확인하지 못한 이유). 실제로 합치기 전에 메모리에서 합쳐 본다
    (git merge-tree, git 2.38 이상). 이 폴더와 index를 건드리지 않으므로, 충돌하는 브랜치 때문에 진행 중인 작업이 흔들리지 않는다.
    tree는 충돌 없이 합쳐질 때만 준다(그 밖에는 빈 문자열)."""
    r = subprocess.run(["git", "merge-tree", "--write-tree", "--name-only", target, branch],
                       cwd=root, capture_output=True, text=True)
    lines = r.stdout.splitlines()
    if r.returncode == 0 and lines:
        return lines[0].strip(), [], ""
    files = (lines[1:lines.index("")] if "" in lines else lines[1:]) if r.returncode == 1 else []
    if files:
        return "", files, ""
    detail = (r.stderr or r.stdout).strip().splitlines()
    return "", [], detail[0] if detail else "git merge-tree 실패"


def local_files_in_the_way(root: Path, tree: str) -> Optional[list]:
    """합친 결과(tree)를 이 폴더에 풀면 덮어쓰거나 지워질, git에 없는 로컬 파일(무시되는 것과 추적하지 않는 것).
    확인하지 못했으면 None.
    merge-tree는 커밋끼리의 충돌만 본다. git merge는 들어오는 경로와 겹치는 무시되는 파일을 기본으로 덮어쓰고 성공하는데,
    그 파일은 git에 사본이 없어 되살릴 수 없다. 같은 경로뿐 아니라 폴더가 들어올 자리의 파일, 파일이 들어올 자리의 폴더도 본다.
    HEAD에서 새로 생기는 경로만 보면 된다. HEAD에 있는 경로는 추적 중이라 git이 커밋하지 않은 변경을 지켜 준다."""
    r = subprocess.run(["git", "diff", "--name-status", "--no-renames", "-z", "HEAD", tree],
                       cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        return None
    fields = [field for field in r.stdout.split("\0") if field]
    changes = dict(zip(fields[1::2], fields[0::2]))
    added = [path for path, status in changes.items() if status == "A"]
    in_the_way = []
    for path in added:
        spot = root / path
        if spot.is_symlink() or spot.is_file():
            in_the_way.append(path)
        elif spot.is_dir():
            # 폴더째 비켜야 파일을 둘 수 있다. 그 안에 git에 없는 파일이 있으면 그것이 지워진다.
            listed = subprocess.run(["git", "--literal-pathspecs", "ls-files", "-z", "--others", "--", path],
                                    cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace")
            if listed.returncode != 0:
                return None
            in_the_way += [entry for entry in listed.stdout.split("\0") if entry]
        # 폴더가 들어올 자리에 파일이 있는가. HEAD에서 추적하던 파일이면 이번 merge가 지우는 경로로 changes에 있다.
        parts = Path(path).parts
        for depth in range(1, len(parts)):
            parent = "/".join(parts[:depth])
            spot = root / parent
            if parent not in changes and (spot.is_symlink() or (spot.exists() and not spot.is_dir())):
                in_the_way.append(parent)
    return list(dict.fromkeys(in_the_way))


def merge_phase(root: Path, name: str, worktree: Path, target: str,
                max_risk: str = cfg.DEFAULT_AUTO_MERGE_MAX_RISK, fixed_paths=()) -> Optional[str]:
    """끝난 phase의 브랜치를 target에 merge한다. 했으면 None, 못 했으면 사람이 읽을 이유.
    리뷰 게이트를 통과한 커밋이고, 그 커밋의 최신 리뷰 결과가 합치려는 범위를 본 것이며 차단 지적이 없고,
    그 범위가 고정 AC(step의 ac_files와 fixed_paths: 설정의 fixed_ac_paths)를 바꾸지 않았고,
    위험도가 max_risk 이하일 때만 합친다.
    못 합칠 때는 이 폴더에 있던 것(커밋하지 않은 변경, 사람이 하던 merge)을 건드리지 않는다."""
    head = reviewed_tip(root, name, target)
    if not head:
        return (f"리뷰를 통과한 기록이 없다(리뷰 없이 돌았거나, 차단 지적이 남았거나, 통과 뒤에 커밋이 더 붙었거나, "
                "커밋되지 않은 변경을 본 리뷰에서 이어진 리뷰다 — 이때는 run.log에 안내가 있다). "
                f"{worktree}/phases/{name}/review.json을 확인하고 사람이 정한다")
    # 합치려는 범위는 start..head다.
    start = _git_out(root, "merge-base", target, head)
    if not start:
        return f"feat-{name}가 {target}에서 갈라진 커밋을 찾지 못했다. 저장소 상태를 확인한 뒤 다시 실행한다"
    # 통과 기록은 한 번 남으면 그대로인데, 보관된 결과는 같은 커밋을 다시 리뷰할 때마다 바뀐다. 통과는 기록에서,
    # 위험도는 결과에서 따로 읽으면 차단으로 끝난 최신 리뷰에서 위험도만 가져와 합치게 된다.
    # 그래서 그 커밋의 결과 하나에서 차단 건수와 위험도를 함께 본다(결과가 없으면 아래에서 위험도를 알 수 없어 사람에게 간다).
    result = tip_review(head)
    if result:
        kept = review.RESULTS_DIR / (head + ".json")
        left = result.get("blocking")
        if left != 0:
            count = f"{left}건" if left else "건수를 알 수 없음"
            return (f"그 커밋의 최신 리뷰 결과가 통과가 아니다(차단 지적 {count}). 통과 기록은 그 전 리뷰가 남긴 것이다. "
                    f"{kept}을 확인하고 사람이 정한다")
        # 보관본은 그 커밋의 가장 최근 리뷰 하나뿐이고 어느 범위를 봤는지는 리뷰마다 다르다. 같은 커밋을 더 좁은 범위로
        # 다시 리뷰하면 그 결과가 phase 전체를 본 결과를 덮는데, 통과 기록은 전체 것이 그대로 남는다. 범위를 보지 않고
        # 읽으면 뒤쪽 커밋만 본 "차단 0건, 위험도 low"로 전체 리뷰가 critical이던 phase를 합치게 된다.
        # (차단으로 끝난 결과는 어느 범위를 봤든 고칠 것이 남았다는 뜻이라 위에서 먼저 걸렀다.)
        seen_from = reviewed_from(root, result, head)
        if not seen_from:
            return (f"그 커밋의 리뷰 결과가 어느 범위를 본 것인지 알 수 없다(기준 커밋이 남아 있지 않거나 이 저장소에 없다). "
                    f"합치려는 범위({start[:7]}..{head[:7]})를 본 결과인지 {kept}을 확인하고 사람이 정한다")
        if seen_from != start and not _is_ancestor(root, seen_from, start):
            return (f"그 커밋의 리뷰 결과는 합치려는 범위와 다른 범위를 본 것이다(리뷰한 범위 {seen_from[:7]}..{head[:7]}, "
                    f"합치려는 범위 {start[:7]}..{head[:7]}). 차단 건수와 위험도가 이 phase 전체의 것이 아니다. "
                    f"{kept}을 확인하고 사람이 정한다")
        if seen_from != start:
            # 앞에서부터 본 리뷰는 두 끝을 견준 diff(seen_from..head)를 봤다. 그 사이(seen_from..start)에 바뀐 파일을
            # 이 phase가 다시 고쳤다면, 리뷰어가 본 그 파일의 diff는 이 phase의 diff가 아니다(되돌린 변경은 서로 지워져
            # 보이지 않는다). 그런 파일이 없을 때만 이 phase의 모든 변경이 리뷰어가 본 diff에 그대로 들어 있다.
            # 겹치지 않는 앞쪽 변경은 더 본 것이라 위험도를 낮추지 않는다.
            before = changed_between(root, seen_from, start, [])
            during = changed_between(root, start, head, [])
            if before is None or during is None:
                return (f"그 커밋의 리뷰 결과({seen_from[:7]}..{head[:7]})가 합치려는 범위({start[:7]}..{head[:7]})의 "
                        f"변경을 그대로 봤는지 확인하지 못했다(git diff 실패). {kept}을 확인하고 사람이 정한다")
            overlap = [path for path in during if path in set(before)]
            if overlap:
                return (f"그 커밋의 리뷰 결과는 합치려는 범위보다 앞({seen_from[:7]})에서부터 본 것인데, 그 사이에 바뀐 파일을 "
                        f"이 phase가 다시 고쳤다({', '.join(overlap)}). 리뷰어가 본 diff에서 그 파일의 변경은 이 phase의 "
                        f"변경과 다르다(되돌린 변경은 보이지 않는다). 합치려는 범위({start[:7]}..{head[:7]})를 다시 "
                        f"리뷰하거나 {kept}을 확인하고 사람이 정한다")
    # 고정 AC는 오케스트레이터가 먼저 써 두고 worker는 고치지 못하는 인수 테스트다. 이 phase의 커밋이 그것을 바꿨다면
    # (리뷰 수정 세션이 건너뛰기를 넣었다, 사람이 도중에 고쳤다) 통과한 AC는 처음 정한 그 AC가 아니다. 리뷰어는 읽기만
    # 하므로 놓칠 수 있고, 받아들일 변경인지는 여기서 가릴 수 없다. 누가 바꿨든 합치지 않고 사람에게 넘긴다.
    fixed = fixed_ac_of(root, start, name, fixed_paths)
    if fixed is None:
        return (f"시작 커밋({start[:7]})의 phases/{name}/index.json이나 harness.config.json을 읽을 수 없어, 어느 파일이 "
                "고정 AC인지 몰라 그것이 그대로인지 확인하지 못했다. phase 정의와 설정을 확인하고 사람이 정한다")
    if fixed:
        changed = changed_between(root, start, head, fixed)
        if changed is None:
            return (f"고정 AC({', '.join(fixed)})가 그대로인지 확인하지 못했다(git diff 실패). "
                    "저장소 상태를 확인하고 사람이 정한다")
        if changed:
            return (f"이 phase가 고정 AC를 바꿨다({', '.join(changed)}). worker와 리뷰 수정 세션이 고칠 수 없는 인수 테스트다. "
                    f"git diff {start[:7]} {head[:7]} -- <파일>로 바뀐 내용을 확인하고, 받아들일 변경이면 "
                    f"feat-{name}를 직접 merge한다")
    level, _ = risk_of(result)
    allowed = cfg.AUTO_MERGE_RISK_LEVELS[:cfg.AUTO_MERGE_RISK_LEVELS.index(max_risk) + 1]
    if level not in allowed:
        return (f"위험도 {level or '알 수 없음'}: 사람이 {worktree}/phases/{name}/review.json을 확인한 뒤 "
                f"feat-{name}를 직접 merge한다(사람 없이 합치는 상한은 parallel.auto_merge_max_risk={max_risk})")
    if current_branch(root) != target:
        return f"이 폴더의 브랜치가 {target}에서 바뀌었다. {target}로 돌아온 뒤 다시 실행한다"
    # 진행 중인 merge가 있으면 새 merge는 실패한다. 그 뒤처리로 취소하면 사람이 풀어 둔 충돌 해결이 사라진다.
    if is_merging(root):
        return "이 폴더에서 다른 merge가 진행 중이다. 그 merge를 끝내거나 취소한 뒤 다시 실행한다"
    # 브랜치 이름이 아니라 확인한 그 커밋을 합친다. 확인과 merge 사이에 브랜치에 커밋이 더 붙어도 들어오지 않는다.
    tree, conflicts, probe_error = merge_conflicts(root, target, head)
    if conflicts:
        return f"merge 충돌({', '.join(conflicts)}). feat-{name}를 직접 merge해 충돌을 푼 뒤 다시 실행한다"
    if probe_error:
        return f"merge를 미리 확인하지 못했다: {probe_error}"
    in_the_way = local_files_in_the_way(root, tree)
    if in_the_way is None:
        return "merge가 이 폴더의 로컬 파일과 겹치는지 확인하지 못했다(git diff 실패). 저장소 상태를 확인한 뒤 다시 실행한다"
    if in_the_way:
        return (f"merge가 들여올 경로에 git에 없는 로컬 파일이 있다({', '.join(in_the_way)}). git이 무시하거나 추적하지 않는 "
                "파일이라 덮어쓰거나 지우면 되살릴 수 없다. 그 파일을 옮기거나 지운 뒤 다시 실행한다")
    was_clean = not _git_out(root, "status", "--porcelain", "--untracked-files=no")
    # 미리 본 뒤에 무시되는 파일이 생길 수도 있다. git merge도 그것을 덮어쓰지 말고 멈추게 한다.
    r = subprocess.run(["git", "merge", "--no-ff", "--no-overwrite-ignore", "-m", MERGE_MSG.format(name=name), head],
                       cwd=root, capture_output=True, text=True)
    if r.returncode == 0:
        return None
    lines = (r.stderr or r.stdout).strip().splitlines()
    detail = lines[0] if lines else "git merge 실패"
    if not is_merging(root):
        # git이 시작하지 않고 거절했다(커밋하지 않은 변경이 겹침 등). 이 폴더는 그대로다.
        return f"merge하지 못했다: {detail}. 원인을 해결한 뒤 다시 실행한다"
    if was_clean:
        # 이번 호출이 시작한 merge이고 그 전에 커밋하지 않은 변경이 없었다. 되돌려도 잃는 것이 없다.
        subprocess.run(["git", "merge", "--abort"], cwd=root, capture_output=True)
        return f"merge가 도중에 멈춰 되돌렸다: {detail}. 원인을 해결한 뒤 다시 실행한다"
    return (f"merge가 도중에 멈췄다: {detail}. 이 폴더에 커밋하지 않은 변경이 있어 되돌리지 않았다"
            "(되돌리면 그 변경을 되살리지 못할 수 있다). 직접 마무리하거나(git commit) 취소한다(git merge --abort)")


def stuck_here(index: dict) -> dict:
    """{phase: 상태}. 이 폴더의 index에서 blocked·error로 끝난 phase(execute.py를 이 폴더에서 직접 돌린 경우).
    worktree가 없어 launched_states에 잡히지 않는다. 빼놓으면 막힌 phase가 있는데도 '할 일 없음'으로 보인다."""
    return {p["dir"]: p["status"] for p in index.get("phases", []) if p.get("status") in STUCK_STATUSES}


def describe_stuck_here(name: str, status: str) -> str:
    return (f"이 폴더에서 {status}로 끝났다. phases/{name}/index.json의 사유를 해결하고 "
            f"python3 scripts/execute.py {name}을 다시 실행한다")


def _listed_paths(value) -> list:
    """경로 목록으로 읽을 수 있는 값이면 그 경로들, 아니면 빈 목록. 글자 하나를 그대로 돌리면 엉뚱한 경로들을 본다."""
    if not isinstance(value, list):
        return []
    return [path for path in value if isinstance(path, str) and path]


def local_fixed_ac_paths(root: Path, name: str) -> list:
    """이 폴더에 있는 그대로 읽은 이 phase의 고정 AC 경로: phases/<name>/index.json의 step별 ac_files와
    harness.config.json의 fixed_ac_paths(커밋된 설정과 이 폴더의 설정 모두). 읽을 수 없는 파일은 건너뛴다
    (정의가 깨졌으면 phase 자체가 돌지 못하고, merge_phase가 시작 커밋의 정의로 다시 본다)."""
    paths = []
    try:
        steps = json.loads((root / "phases" / name / "index.json").read_text(encoding="utf-8")).get("steps")
    except (OSError, ValueError, AttributeError):
        steps = None
    for step in steps if isinstance(steps, list) else []:
        paths += _listed_paths(step.get("ac_files")) if isinstance(step, dict) else []
    try:
        local = json.loads((root / cfg.CONFIG_FILE.name).read_text(encoding="utf-8")).get("fixed_ac_paths")
    except (OSError, ValueError, AttributeError):
        local = None
    # 고치던 중인 설정에만 적힌 폴더도 사람이 지키려는 폴더다. 커밋된 설정은 merge_phase가 쓰는 것이다.
    paths += _listed_paths(local) + (configured_fixed_paths(root, "HEAD") or [])
    return list(dict.fromkeys(paths))


def uncommitted_phase_files(root: Path, name: str) -> Optional[list]:
    """이 phase를 띄우는 데 필요한데 커밋되지 않은 파일(고치거나, stage만 했거나, 추적하지 않는 것). 확인하지 못했으면 None.
    worktree에는 커밋된 내용만 들어간다. phase 정의뿐 아니라 고정 AC도 본다. 이미 추적 중인 AC 파일에 단언을 더하고
    커밋하지 않으면 worktree는 옛 AC를 돌리고, 새 단언은 한 번도 돌지 않은 채 그 phase가 사람 없이 합쳐질 수 있다."""
    paths = ["phases/index.json", f"phases/{name}", *local_fixed_ac_paths(root, name)]
    # 경로는 적힌 글자 그대로 맞춘다(changed_between과 같다). `[id].test.tsx`를 패턴으로 읽으면 다른 파일을 본다.
    r = subprocess.run(["git", "--literal-pathspecs", "status", "--porcelain", "--untracked-files=all", "--", *paths],
                       cwd=root, capture_output=True, text=True)
    if r.returncode != 0:
        return None
    return [line[3:] for line in r.stdout.splitlines()]


def _pin_review_base(index_file: Path, start: str) -> None:
    """리뷰 base를 시작 커밋으로 고정한다. execute.py는 feat 브랜치가 이미 checkout돼 있으면 index의
    base_branch를 쓰고, 없으면 "main"을 쓴다. 다른 phase가 먼저 merge되면 main이 움직여 그 변경이 이 phase의 삭제로 보인다."""
    if not index_file.exists():
        return
    index = json.loads(index_file.read_text(encoding="utf-8"))
    index.setdefault("base_branch", start)
    index_file.write_text(json.dumps(index, indent=2, ensure_ascii=False), encoding="utf-8")


def _ignored_in(folder: Path, paths: list) -> list:
    """paths 가운데 그 작업 폴더에서 git이 무시하는 것(받은 순서대로). 그 폴더에 아직 없는 경로도 무시 규칙으로 판정한다.
    추적 중인 경로는 규칙에 맞아도 들어가지 않는다(git check-ignore는 추적 파일을 무시되는 것으로 내지 않는다)."""
    if not paths:
        return []
    r = subprocess.run(["git", "check-ignore", "-z", "--stdin"], cwd=folder, input="\0".join(paths) + "\0",
                       capture_output=True, text=True)
    # 0은 무시되는 경로가 있다, 1은 하나도 없다는 답이다. 그 밖은 git이 판정하지 못한 것이라 '무시되지 않음'으로 읽지 않는다.
    if r.returncode not in (0, 1):
        raise RuntimeError(f"무시되는 파일인지 확인하지 못했다({folder}): {r.stderr.strip() or 'git check-ignore 실패'}")
    ignored = {rel for rel in r.stdout.split("\0") if rel}
    return [rel for rel in paths if rel in ignored]


def copy_ignored_includes(root: Path, worktree: Path) -> list:
    """새 worktree에 없는 로컬 파일을 가져간다: WORKTREE_INCLUDE의 패턴에 맞고 git이 무시하는 파일(.env 등).
    worktree에는 커밋된 내용만 들어가므로, 이것이 없으면 환경 파일이 필요한 테스트가 phase마다 실패한다.
    원본과 worktree 양쪽에서 무시되는 파일만 복사한다. 원본에서 무시되지 않는 파일은 커밋으로 넘어가야 하고,
    worktree에서 무시되지 않는 파일은 복사하면 그 phase의 커밋에 실린다(복사하지 않고 알린다).
    이름이 패턴에 맞는 폴더(`.env*`에 맞는 가상환경 `.env/`)는 통째로 복사하지 않고 알린다. 반환: 복사한 상대 경로."""
    include = root / WORKTREE_INCLUDE
    if not include.exists():
        return []
    # --directory: 이름이 패턴에 맞는 폴더는 내용을 펼치지 않고 `폴더/` 한 줄로 낸다(그 안의 파일은 목록에 없다).
    listed = subprocess.run(["git", "ls-files", "-z", "--others", "--ignored", "--directory",
                             f"--exclude-from={include}"], cwd=root, capture_output=True, text=True).stdout
    entries = [entry for entry in listed.split("\0") if entry]
    files = [entry for entry in entries if not entry.endswith("/")]
    # git은 맞는 파일·폴더를 담은 미추적 상위 폴더도 `폴더/`로 함께 낸다. 아래에 다른 항목이 없는 폴더만이 이름이 맞는 폴더다.
    whole_folders = [entry for entry in entries if entry.endswith("/")
                     and not any(other != entry and other.startswith(entry) for other in entries)]
    if whole_folders:
        print(f"  {WORKTREE_INCLUDE}: 폴더는 통째로 복사하지 않는다({', '.join(whole_folders)}). "
              "필요한 파일이 있으면 파일 패턴으로 적는다")
    candidates = _ignored_in(root, files)
    # worktree에는 커밋된 무시 규칙만 있다. 원본에서만 무시되는 파일(커밋하지 않은 .gitignore의 규칙으로 무시되거나,
    # worktree에서는 아직 추적 중인 경로)은 거기서 커밋 대상이라, execute.py가 step을 마무리하는 `git add -A`에 실려
    # 로컬 값이 이력에 들어간다. 원본의 규칙만 보고 복사하지 않고, 복사할 자리에서도 무시되는지 확인한다.
    copied = _ignored_in(worktree, candidates)
    skipped = [rel for rel in candidates if rel not in copied]
    if skipped:
        print(f"  {WORKTREE_INCLUDE}: worktree에서는 무시되지 않는 파일이라 복사하지 않았다({', '.join(skipped)}). "
              "복사하면 그 phase의 커밋에 실린다. 이 파일이 필요한 phase면 무시 규칙이나 추적 해제를 커밋한 뒤 다시 띄운다")
    for rel in copied:
        target = worktree / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / rel, target)
    return copied


def launch(phase: dict, root: Path) -> None:
    name = phase["dir"]
    wt = root.parent / f"wt-{name}"
    start = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True).stdout.strip()
    r = subprocess.run(["git", "worktree", "add", str(wt), "-b", f"feat-{name}", start],
                       cwd=root, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"worktree 생성 실패: {r.stderr.strip()}")
    _pin_review_base(wt / "phases" / name / "index.json", start)
    copied = copy_ignored_includes(root, wt)
    if copied:
        print(f"  {name}: 무시되는 로컬 파일 {len(copied)}개 복사({WORKTREE_INCLUDE})")
    if os.environ.get("HERDR_PANE_ID"):
        pane = herdr_layout.split_pane(wt, label=f"phase:{name}")
        subprocess.run(["herdr", "pane", "run", pane, f"python3 scripts/execute.py {name}"], check=True)
        return
    log = wt / "phases" / name / "run.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    # 새 세션으로 띄운다. 이 스크립트(--watch)를 Ctrl+C로 끊거나 부른 쪽이 끝나도 phase는 계속 돈다.
    proc = subprocess.Popen(["python3", "scripts/execute.py", name], cwd=wt, stdout=log.open("w"),
                            stderr=subprocess.STDOUT, env={**os.environ, "PYTHONUNBUFFERED": "1"},
                            start_new_session=True)
    # execute.py가 스스로 실행 표시를 남기기 전에 다시 실행해도 이 phase를 실행 중으로 본다.
    phase_marker.write(wt, name, proc.pid)
    print(f"  {name}: 백그라운드 실행, 로그 {log}")


class NotCommitted(str):
    """phase를 띄우지 못한 이유 가운데, 커밋만 하면 풀리는 것. --watch는 이 phase를 포기하지 않고 다음에 다시 본다."""


def start_phase(phase: dict, root: Path, dry_run: bool = False) -> Optional[str]:
    """phase 하나를 띄운다. 띄우지 못했으면 이유를 돌려준다."""
    name = phase["dir"]
    uncommitted = uncommitted_phase_files(root, name)
    if uncommitted is None:
        return ("phase 정의와 고정 AC가 커밋됐는지 확인하지 못했다(git status 실패: ac_files나 fixed_ac_paths가 "
                "저장소 밖을 가리키는지 본다). 띄우지 않았다. 바로잡은 뒤 다시 실행한다")
    if uncommitted:
        return NotCommitted(f"커밋되지 않은 파일이 있어 띄우지 않았다({', '.join(uncommitted)}). "
                            "worktree에는 커밋된 내용만 들어간다. 커밋한 뒤 다시 실행한다")
    print(f"시작: {name} (../wt-{name}, feat-{name})")
    if dry_run:
        return None
    try:
        launch(phase, root)
    except LAUNCH_ERRORS as err:
        # 이 phase만 실패로 둔다. 올려 보내면 서로 독립인 다른 phase도 뜨지 못하고, 돌던 phase를 지켜보는 --watch까지 끝난다.
        return str(err) if type(err) is RuntimeError else f"띄우지 못했다({type(err).__name__}): {err}"
    return None


def describe_idle(name: str, path: Path, state: str) -> str:
    """돌지 않는 채 worktree만 남은 phase를 어떻게 해야 하는지."""
    if state == STALLED and not path.is_dir():
        return (f"worktree 폴더({path})가 없다. git worktree prune으로 등록을 지우고, "
                f"feat-{name} 브랜치에 남길 작업이 없으면 브랜치도 지운 뒤 다시 실행한다")
    if state == STALLED:
        return (f"{path}에서 끝내지 못하고 멈췄다. {path}/phases/{name}/run.log를 확인하고 "
                f"그 폴더에서 python3 scripts/execute.py {name}을 다시 실행한다")
    if state == "completed":
        return f"끝났다. 리뷰 결과를 확인하고 feat-{name}를 merge한 뒤 다시 실행한다(--watch는 통과한 phase를 스스로 merge한다)"
    return (f"{state}로 끝났다. {path}/phases/{name}/index.json의 사유를 해결하고 "
            f"그 폴더에서 python3 scripts/execute.py {name}을 다시 실행한다")


def describe_unsettled_merge(name: str, path: Path, target: str) -> str:
    """merge했는데도 이 폴더의 index에 끝난 것으로 적히지 않은 phase. "merge한 뒤 다시 실행한다"고 알리면
    이미 합친 것을 다시 합치라는 말이 되어 사람이 같은 자리를 돈다."""
    return (f"{target}에 merge했는데 이 폴더의 phases/index.json에는 끝난 것으로 적히지 않았다. "
            f"합친 커밋에 완료 표시가 들어 있지 않다. {path}에서 커밋되지 않은 변경(git status)을 확인하고 사람이 정한다")


IDLE_LABELS = {STALLED: "멈춤", "completed": "merge 대기"}


def run_once(root: Path, limit: int, dry_run: bool) -> int:
    """지금 시작할 수 있는 phase를 한 번 띄우고 끝난다."""
    index = read_index(root)
    states = launched_states(root, index)
    running = {name for name, (_, state) in states.items() if state == RUNNING}
    ready, waiting = ready_phases(index, running, limit, frozenset(set(states) - running))
    if dry_run:
        print_plan(index, limit, stuck_phases(states))

    is_failed = any(state == STALLED for _, state in states.values())
    for phase in ready:
        error = start_phase(phase, root, dry_run)
        if error:
            print(f"오류: {phase['dir']} — {error}")
            is_failed = True
    for line in waiting:
        print(f"대기: {line}")
    for name, (path, state) in states.items():
        if state != RUNNING:
            print(f"{IDLE_LABELS.get(state, '확인 필요')}: {name} — {describe_idle(name, path, state)}")
    stuck = stuck_here(index)
    for name, status in stuck.items():
        print(f"확인 필요: {name} — {describe_stuck_here(name, status)}")
    if not ready and not waiting and not states and not stuck:
        print("시작할 phase 없음")
    return 1 if is_failed else 0


def watch(root: Path, limit: int, poll_sec: float = WATCH_POLL_SEC,
          max_risk: str = cfg.DEFAULT_AUTO_MERGE_MAX_RISK, sleep=time.sleep, fixed_paths=()) -> int:
    """끝날 때까지 돈다: 띄우기 → 기다리기 → 리뷰를 통과한 phase를 merge → 다음 묶음 띄우기.
    돌고 있는 phase도 새로 띄울 phase도 없으면 결과를 모아 알리고 끝난다. 상태를 따로 들고 있지 않으므로,
    도중에 끊겨도 다시 실행하면 돌고 있는 phase와 끝난 phase를 worktree에서 읽어 이어 간다.
    fixed_paths: step의 ac_files 말고도 고정 AC로 다룰 경로(설정의 fixed_ac_paths). 이것을 바꾼 phase는 합치지 않는다."""
    target = current_branch(root)
    if not target:
        print("오류: 이 폴더가 브랜치 위에 있지 않다(detached HEAD). phase를 합칠 브랜치로 옮긴 뒤 다시 실행한다")
        return 1
    index = read_index(root)
    print_plan(index, limit, stuck_phases(launched_states(root, index)))
    problems, merged, started_at = {}, [], {}
    # 커밋되지 않은 파일 때문에 이번에 띄우지 못한 phase(다음에 다시 본다)와, 그것을 이미 알린 phase.
    held, announced = {}, set()
    # 이번 실행에서 merge를 시도한 phase. 합쳤는데도 이 폴더의 index에 끝난 것으로 적히지 않는 phase는 계속
    # "끝나서 merge를 기다리는" 것으로 보인다. 같은 phase를 다시 시도하지 않아야 아래의 되풀이가 끝난다.
    tried = set()
    while True:
        index = read_index(root)
        states = launched_states(root, index)
        finished = [(name, path) for name, (path, state) in states.items()
                    if state == "completed" and name not in problems and name not in tried]
        for name, path in finished:
            tried.add(name)
            error = merge_phase(root, name, path, target, max_risk, fixed_paths)
            if error:
                problems[name] = error
                print(f"merge 못 함: {name} (이유는 끝날 때 모아 알린다)")
            else:
                # 방금 만든 merge 커밋의 둘째 부모가 합쳐진 그 커밋이다.
                merged.append((name, *risk_of(tip_review(_git_out(root, "rev-parse", "HEAD^2")))))
                print(f"merge: {name} → {target}")
        if finished:
            # merge가 이 폴더의 index를 바꿨고, 그러는 동안 끝난 phase가 더 있을 수 있다. 상태를 다시 읽는다.
            # 무엇을 띄우고 언제 끝낼지는 "merge를 기다리는 phase가 없다"를 확인한 바로 그 상태를 보고 정한다.
            # 합친 뒤에 따로 읽은 상태로 정하면, 두 읽기 사이에 끝난 phase를 합치지 않은 채 "할 일 없음"으로 끝난다.
            continue
        now = _clock()
        # 방금 띄운 phase는 실행 표시를 남기기 전일 수 있다. 여유 시간 안에는 돌고 있다고 본다.
        is_starting = lambda name: now - started_at.get(name, float("-inf")) < LAUNCH_GRACE_SEC
        running = {name for name, (_, state) in states.items()
                   if state == RUNNING or (state == STALLED and is_starting(name))}
        ready, waiting = ready_phases(index, running, limit,
                                      frozenset((set(states) - running) | set(problems) | set(held)))
        is_start_failed = False
        for phase in ready:
            name = phase["dir"]
            error = start_phase(phase, root)
            if isinstance(error, NotCommitted):
                # 커밋하면 풀린다. --watch가 도는 동안 오케스트레이터가 다음 계획과 인수 테스트를 쓰고 있을 수 있다.
                # problems에 넣으면 커밋한 뒤에도 이번 실행에서는 다시 띄우지 않는다. 한 번 기다린 뒤 다시 본다.
                held[name] = error
                is_start_failed = True
                if name not in announced:
                    announced.add(name)
                    print(f"띄우지 못함: {name} (커밋을 기다린다. 커밋되면 띄우고, 이유는 끝날 때 모아 알린다)")
            elif error:
                problems[name] = error
                is_start_failed = True
                print(f"띄우지 못함: {name} (이유는 끝날 때 모아 알린다)")
            else:
                held.pop(name, None)
                started_at[name] = _clock()
                running.add(name)
        if running:
            sleep(poll_sec)
            held.clear()
        elif not is_start_failed:
            # 돌고 있는 것이 없으면 기다려도 커밋해 줄 일이 끝나지 않는다. 아직 커밋되지 않은 phase는 사람에게 남긴다.
            problems.update(held)
            break
        # 띄우지 못한 phase가 비운 자리에 다른 phase가 들어갈 수 있다. 기다리지 않고 다시 고른다
        # (띄우지 못한 phase는 problems에 들어가 다시 고르지 않으므로 이 되풀이는 끝난다).

    merged_names = {name for name, _, _ in merged}
    attention = {}
    for name, (path, state) in states.items():
        if name in problems:
            attention[name] = problems[name]
        elif name in merged_names:
            attention[name] = describe_unsettled_merge(name, path, target)
        else:
            attention[name] = describe_idle(name, path, state)
    attention.update({name: reason for name, reason in problems.items() if name not in attention})
    attention.update({name: describe_stuck_here(name, status) for name, status in stuck_here(index).items()
                      if name not in attention})
    return report(merged, attention, waiting)


def report(merged: list, attention: dict, waiting: list) -> int:
    """--watch가 끝날 때의 결과. 사람이 먼저 봐야 할 것(내 결정 필요)을 따로 모은다.
    merged는 (phase, 위험도 등급, 점수) 목록이다."""
    if not merged and not attention and not waiting:
        print("시작할 phase 없음")
        return 0
    print("\n== 결과 ==")
    if merged:
        print(f"merge됨({len(merged)}): {', '.join(name for name, _, _ in merged)}")
    if attention:
        print(f"내 결정 필요({len(attention)}):")
        for name, reason in attention.items():
            print(f"  - {name}: {reason}")
    if waiting:
        print(f"기다림({len(waiting)}):")
        for line in waiting:
            print(f"  - {line}")
    risky = [f"{name}({level} {score})" for name, level, score in merged if level in LOOK_BEFORE_PUSH_RISK]
    if risky:
        print(f"push 전에 리뷰 결과 확인(위험도 high 이상): {', '.join(risky)}")
    return 1 if attention or waiting else 0


def _write_lines_as_they_happen(stream) -> None:
    """진행 줄을 찍는 대로 내보낸다. 출력이 파일·파이프로 가면(백그라운드 실행) 기본값은 블록 단위로 모아 쓰는 것이라,
    --watch가 끝날 때까지 "시작:" 줄조차 보이지 않는다."""
    reconfigure = getattr(stream, "reconfigure", None)
    if reconfigure:
        reconfigure(line_buffering=True)


def main() -> int:
    _write_lines_as_they_happen(sys.stdout)
    parser = argparse.ArgumentParser(description="독립 phase 병렬 실행")
    parser.add_argument("--dry-run", action="store_true", help="계획(묶음)과 지금 띄울 phase만 출력")
    parser.add_argument("--watch", action="store_true",
                        help="끝날 때까지 돈다: 통과한 phase를 merge하고 다음 묶음을 띄운다")
    parser.add_argument("--poll-sec", type=float, default=WATCH_POLL_SEC, help="--watch가 상태를 다시 보는 간격(초)")
    args = parser.parse_args()

    if not (ROOT / "phases" / "index.json").exists():
        raise SystemExit(f"{ROOT / 'phases' / 'index.json'} 없음 — /harness D절로 phase를 먼저 만든다")
    config = cfg.load_config()
    limit = config.get("parallel", {}).get("max_worktrees", DEFAULT_MAX_WORKTREES)
    if args.watch and not args.dry_run:
        return watch(ROOT, limit, args.poll_sec, cfg.auto_merge_max_risk(config),
                     fixed_paths=cfg.fixed_ac_paths(config))
    return run_once(ROOT, limit, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
