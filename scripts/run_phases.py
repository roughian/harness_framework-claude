#!/usr/bin/env python3
"""
독립 phase 병렬 실행 — 지금 시작할 수 있는 phase를 parallel.max_worktrees개까지 worktree로 함께 띄운다.

시작 조건: status가 pending이고, depends_on의 phase가 모두 completed(main에 merge됨)이며, 아직 띄우지 않았다.
한 번 띄우고 끝난다. 앞선 phase를 merge한 뒤 다시 실행하면 다음 묶음이 시작된다.

worktree는 커밋된 내용으로 만들어진다. phases/ 파일이 커밋되지 않았으면 그 phase는 띄우지 않고 실패로 끝난다.
띄운 phase가 끝내지 못하고 죽었으면 '멈춤'으로 알리고 그 자리를 비운다(다음 phase가 기다리지 않게).

Usage:
    python3 scripts/run_phases.py [--dry-run]

Exit code: 0 정상 / 1 띄우지 못한 phase나 멈춘 phase가 있음
"""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import config as cfg
import herdr_layout
import phase_marker

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MAX_WORKTREES = 3
# execute.py가 phase를 마무리하며 남기는 상태. 실행은 끝났고 merge나 사람의 결정을 기다린다.
SETTLED_STATUSES = ("completed", "blocked", "error")


def ready_phases(index: dict, running: set, limit: int, stalled: frozenset = frozenset()) -> tuple:
    """(지금 띄울 phase 목록, 기다리는 이유 목록). limit은 동시 실행 상한(running 포함).
    stalled(죽은 채 worktree만 남은 phase)는 다시 띄우지도, 상한에 세지도 않는다."""
    status = {p["dir"]: p.get("status") for p in index.get("phases", [])}
    # merge가 끝난 phase의 worktree는 남아 있어도 돌고 있지 않다.
    running = {name for name in running if status.get(name) != "completed"}
    ready, waiting = [], []
    for phase in index.get("phases", []):
        name = phase["dir"]
        if status[name] != "pending" or name in running or name in stalled:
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


def is_stalled(worktree: Path, name: str) -> bool:
    """띄운 phase가 끝내지 못하고 죽었는가: 실행 중이 아닌데 마무리 기록도 없다.
    마무리된 phase(SETTLED_STATUSES)는 merge나 사람의 결정을 기다리는 중이라 멈춘 것이 아니다."""
    return not phase_marker.is_running(worktree, name) and worktree_status(worktree, name) not in SETTLED_STATUSES


def uncommitted_phase_files(root: Path, name: str) -> list:
    """이 phase를 띄우는 데 필요한데 커밋되지 않은 파일. worktree에는 커밋된 내용만 들어간다."""
    r = subprocess.run(["git", "status", "--porcelain", "--", "phases/index.json", f"phases/{name}"],
                       cwd=root, capture_output=True, text=True)
    return [line[3:] for line in r.stdout.splitlines()]


def _pin_review_base(index_file: Path, start: str) -> None:
    """리뷰 base를 시작 커밋으로 고정한다. execute.py는 feat 브랜치가 이미 checkout돼 있으면 index의
    base_branch를 쓰고, 없으면 "main"을 쓴다. 다른 phase가 먼저 merge되면 main이 움직여 그 변경이 이 phase의 삭제로 보인다."""
    if not index_file.exists():
        return
    index = json.loads(index_file.read_text(encoding="utf-8"))
    index.setdefault("base_branch", start)
    index_file.write_text(json.dumps(index, indent=2, ensure_ascii=False), encoding="utf-8")


def launch(phase: dict, root: Path) -> None:
    name = phase["dir"]
    wt = root.parent / f"wt-{name}"
    start = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True).stdout.strip()
    r = subprocess.run(["git", "worktree", "add", str(wt), "-b", f"feat-{name}", start],
                       cwd=root, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"{name} worktree 생성 실패: {r.stderr.strip()}")
    _pin_review_base(wt / "phases" / name / "index.json", start)
    if os.environ.get("HERDR_PANE_ID"):
        pane = herdr_layout.split_pane(wt, label=f"phase:{name}")
        subprocess.run(["herdr", "pane", "run", pane, f"python3 scripts/execute.py {name}"], check=True)
        return
    log = wt / "phases" / name / "run.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(["python3", "scripts/execute.py", name], cwd=wt, stdout=log.open("w"),
                            stderr=subprocess.STDOUT, env={**os.environ, "PYTHONUNBUFFERED": "1"})
    # execute.py가 스스로 실행 표시를 남기기 전에 다시 실행해도 이 phase를 실행 중으로 본다.
    phase_marker.write(wt, name, proc.pid)
    print(f"  {name}: 백그라운드 실행, 로그 {log}")


def main() -> int:
    parser = argparse.ArgumentParser(description="독립 phase 병렬 실행")
    parser.add_argument("--dry-run", action="store_true", help="띄울 phase만 출력")
    args = parser.parse_args()

    index_file = ROOT / "phases" / "index.json"
    if not index_file.exists():
        raise SystemExit(f"{index_file} 없음 — /harness D절로 phase를 먼저 만든다")
    index = json.loads(index_file.read_text(encoding="utf-8"))
    status = {p["dir"]: p.get("status") for p in index.get("phases", [])}
    limit = cfg.load_config().get("parallel", {}).get("max_worktrees", DEFAULT_MAX_WORKTREES)
    launched = launched_phases(ROOT)
    stalled = {name: path for name, path in launched.items()
               if status.get(name) == "pending" and is_stalled(path, name)}
    ready, waiting = ready_phases(index, set(launched) - set(stalled), limit, frozenset(stalled))

    is_failed = bool(stalled)
    for phase in ready:
        name = phase["dir"]
        uncommitted = uncommitted_phase_files(ROOT, name)
        if uncommitted:
            print(f"오류: {name} — 커밋되지 않은 파일이 있어 띄우지 않았다({', '.join(uncommitted)}). "
                  "worktree에는 커밋된 내용만 들어간다. 커밋한 뒤 다시 실행한다")
            is_failed = True
            continue
        print(f"시작: {name} (../wt-{name}, feat-{name})")
        if args.dry_run:
            continue
        try:
            launch(phase, ROOT)
        except RuntimeError as err:
            print(f"오류: {err}")
            is_failed = True
    for line in waiting:
        print(f"대기: {line}")
    for name, path in stalled.items():
        if not path.is_dir():
            print(f"멈춤: {name} — worktree 폴더({path})가 없다. git worktree prune으로 등록을 지우고, "
                  f"feat-{name} 브랜치에 남길 작업이 없으면 브랜치도 지운 뒤 다시 실행한다")
            continue
        print(f"멈춤: {name} — {path}에서 끝내지 못하고 멈췄다. {path}/phases/{name}/run.log를 확인하고 "
              f"그 폴더에서 python3 scripts/execute.py {name}을 다시 실행한다")
    if not ready and not waiting and not stalled:
        print("시작할 phase 없음")
    return 1 if is_failed else 0


if __name__ == "__main__":
    sys.exit(main())
