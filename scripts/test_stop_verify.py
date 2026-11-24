"""stop-verify.sh 테스트 — Stop 훅은 린트·빌드·테스트가 실패하면 exit 2 + stderr로 Claude에게 돌려준다."""

import json
import os
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).parent / "hooks" / "stop-verify.sh"
ALL_CHECKS = ["lint", "build", "test"]

# `npm run <script> --if-present` 대역: 부른 스크립트를 기록하고, NPM_FAIL과 같은 스크립트는 실패한다.
FAKE_NPM = """#!/bin/sh
echo "$2" >> "$NPM_LOG"
pwd -P >> "$NPM_LOG.cwd"
if [ "$2" = "${NPM_FAIL:-}" ]; then
  echo "FAIL $2: 2 problems"
  echo "error from $2" >&2
  exit 1
fi
echo "ok $2"
"""


@pytest.fixture
def project(tmp_path):
    """package.json이 있는 git 저장소. 가짜 npm은 tmp_path/bin에 둔다."""
    repo = tmp_path / "proj"
    repo.mkdir()
    (repo / "package.json").write_text("{}")
    for args in (["init", "-q"], ["add", "-A"],
                 ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    npm = tmp_path / "bin" / "npm"
    npm.parent.mkdir()
    npm.write_text(FAKE_NPM)
    npm.chmod(0o755)
    return repo


def _stop(project, *, fail="", stop_hook_active=False, role=None, cwd=None):
    """훅을 한 번 돌린다. cwd를 주면 훅 입력의 cwd(세션이 일하던 폴더)로 넣는다.
    반환: (종료 코드, stdout, stderr, npm이 돌린 스크립트 목록)"""
    log = project.parent / "npm.log"
    log.unlink(missing_ok=True)
    Path(f"{log}.cwd").unlink(missing_ok=True)
    env = {k: v for k, v in os.environ.items() if k != "HARNESS_ROLE"}
    env.update(PATH=f"{project.parent / 'bin'}:{env['PATH']}", NPM_LOG=str(log), NPM_FAIL=fail,
               CLAUDE_PROJECT_DIR=str(project))
    if role:
        env["HARNESS_ROLE"] = role
    hook_input = {"stop_hook_active": stop_hook_active, **({"cwd": str(cwd)} if cwd else {})}
    r = subprocess.run([str(HOOK)], input=json.dumps(hook_input),
                       capture_output=True, text=True, cwd=project, env=env)
    return r.returncode, r.stdout, r.stderr, (log.read_text().split() if log.exists() else [])


def test_passing_checks_end_quietly(project):
    assert _stop(project) == (0, "", "", ALL_CHECKS)


def test_failure_blocks_with_exit_2_and_reaches_claude_on_stderr(project):
    # exit 1은 막지도 전달하지도 않는다. Claude가 받는 것은 exit 2의 stderr뿐이다.
    code, out, err, _ = _stop(project, fail="test")
    assert code == 2 and out == ""
    assert "FAIL test: 2 problems" in err and "error from test" in err


def test_later_checks_do_not_run_after_a_failure(project):
    code, _, err, ran = _stop(project, fail="lint")
    assert code == 2 and ran == ["lint"] and "FAIL lint" in err


def test_session_already_sent_back_once_is_not_held_again(project):
    # stop_hook_active: 이 세션은 이미 한 번 되돌려졌다. 같은 실패로 끝없이 붙잡지 않는다.
    assert _stop(project, fail="test", stop_hook_active=True) == (0, "", "", [])


def test_read_only_reviewer_session_is_skipped(project):
    assert _stop(project, fail="test", role="reviewer") == (0, "", "", [])


def test_other_roles_are_verified(project):
    assert _stop(project, fail="test", role="worker")[0] == 2


def test_repo_without_package_json_is_skipped(project):
    (project / "package.json").unlink()
    assert _stop(project, fail="test") == (0, "", "", [])


def test_unchanged_tree_is_not_verified_twice(project):
    # 질문에만 답한 세션이 멈출 때마다 전체 검증을 돌리거나 같은 실패를 되풀이해 돌려주지 않는다.
    assert _stop(project, fail="test")[0] == 2
    assert _stop(project, fail="test") == (0, "", "", [])


def test_changed_tree_is_verified_again(project):
    assert _stop(project)[0] == 0
    (project / "new.ts").write_text("export const a = 1\n")  # 미추적 새 파일도 변경이다
    assert _stop(project)[3] == ALL_CHECKS
    (project / "new.ts").write_text("export const a = 2\n")  # 미추적 파일의 내용만 바뀌어도
    assert _stop(project)[3] == ALL_CHECKS


def test_committing_the_same_content_is_not_a_change(project):
    (project / "new.ts").write_text("export const a = 1\n")
    assert _stop(project)[3] == ALL_CHECKS
    for args in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "feat"]):
        subprocess.run(["git", *args], cwd=project, check=True, capture_output=True)
    assert _stop(project)[3] == []


def test_hook_leaves_the_work_tree_and_index_alone(project):
    (project / "new.ts").write_text("export const a = 1\n")
    _stop(project)
    status = subprocess.run(["git", "status", "--porcelain"], cwd=project, capture_output=True, text=True).stdout
    assert status == "?? new.ts\n"


# ---------------------------------------------------------------------------
# worktree: 세션이 일한 체크아웃을 검증한다
# ---------------------------------------------------------------------------

def _npm_ran_in(project):
    """가짜 npm이 돌았던 폴더들(중복 제거)."""
    log = project.parent / "npm.log.cwd"
    return sorted({Path(line).resolve() for line in log.read_text().split()}) if log.exists() else []


@pytest.fixture
def worktree(project, tmp_path):
    path = tmp_path / "wt-a"
    subprocess.run(["git", "worktree", "add", "-q", str(path), "-b", "feat-a"], cwd=project, check=True,
                   capture_output=True)
    return path


def test_session_working_in_a_worktree_is_verified_there(project, worktree):
    # CLAUDE_PROJECT_DIR는 세션을 시작한 폴더에 머문다. worktree에서 일한 세션(isolation: worktree 서브에이전트)을
    # 메인 체크아웃에서 검증하면 그 세션의 변경은 보지도 못한다.
    code, _, _, ran = _stop(project, cwd=worktree)
    assert code == 0 and ran == ALL_CHECKS
    assert _npm_ran_in(project) == [worktree.resolve()]


def test_worktree_failure_is_sent_back_to_the_session(project, worktree):
    code, _, err, _ = _stop(project, fail="test", cwd=worktree)
    assert code == 2 and "FAIL test" in err


def test_worktree_and_main_checkout_keep_separate_verified_states(project, worktree):
    assert _stop(project)[3] == ALL_CHECKS
    assert _stop(project, cwd=worktree)[3] == ALL_CHECKS
    assert _stop(project, cwd=worktree)[3] == []


def test_subfolder_cwd_is_verified_from_the_checkout_root(project):
    (project / "src").mkdir()
    assert _stop(project, cwd=project / "src")[3] == ALL_CHECKS
    assert _npm_ran_in(project) == [project.resolve()]


def test_cwd_in_another_repository_falls_back_to_the_project(project, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "package.json").write_text("{}")
    subprocess.run(["git", "init", "-q"], cwd=other, check=True, capture_output=True)
    assert _stop(project, cwd=other)[3] == ALL_CHECKS
    assert _npm_ran_in(project) == [project.resolve()]


OLD_GIT = """#!/bin/sh
# --path-format을 모르는 옛 git 대역: 그 옵션이 오면 실패하고, 나머지는 진짜 git에 넘긴다.
for arg in "$@"; do
  [ "$arg" = "--path-format=absolute" ] && exit 129
done
exec /usr/bin/git "$@"
"""


def test_unanswered_repository_check_does_not_move_verification_elsewhere(project, tmp_path):
    # 같은 저장소인지 물었는데 git이 답하지 못하면(옛 git) 양쪽 답이 둘 다 빈 값이다. 빈 값끼리 같다고 보면
    # 다른 저장소의 폴더를 이 프로젝트의 worktree로 알고 거기서 검증을 돌린다.
    other = tmp_path / "other"
    other.mkdir()
    (other / "package.json").write_text("{}")
    subprocess.run(["git", "init", "-q"], cwd=other, check=True, capture_output=True)
    shim = project.parent / "bin" / "git"
    shim.write_text(OLD_GIT)
    shim.chmod(0o755)
    assert _stop(project, cwd=other)[3] == ALL_CHECKS
    assert _npm_ran_in(project) == [project.resolve()]
