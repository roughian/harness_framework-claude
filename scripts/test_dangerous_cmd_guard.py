"""dangerous-cmd-guard.sh 테스트 — 되돌릴 수 없는 명령과 리뷰 건너뛰기를 막고, 평범한 명령은 통과시킨다."""

import json
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).parent / "hooks" / "dangerous-cmd-guard.sh"


def _decision(command):
    r = subprocess.run([str(HOOK)], input=json.dumps({"tool_input": {"command": command}}),
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    if not r.stdout.strip():
        return "allow"
    return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"]


@pytest.mark.parametrize("command", [
    # 리뷰 훅 건너뛰기
    "git commit --no-verify -m x",
    "git push --no-verify fork main",
    "HARNESS_SKIP_GIT_REVIEW=1 git push fork main",
    # 강제 push: 옵션의 위치·철자와 관계없이
    "git push --force fork main",
    "git push fork main --force",
    "git push -f",
    "git push -fu fork main",
    "git push --force-with-lease fork main",
    "git -C ../wt-a push fork main --force",
    'bash -c "git push -f"',
    # 재귀 + 강제 삭제: 묶음·순서·대소문자·긴 옵션
    "rm -rf build",
    "rm -fr build",
    "rm -r -f build",
    "rm -f -R build",
    "rm -Rf build",
    "rm -rfv build",
    "rm --recursive --force build",
    "rm -r build --force",
    "cd build && rm -fr dist",
    "find . -name '*.log' -exec rm -fr {} +",
    # 명령을 경로나 앞말을 붙여 불러도 같은 명령이다(alias를 피하려고 /bin/rm을 쓰는 경우 등)
    "/bin/rm -rf build",
    "\\rm -rf build",
    "command rm -rf build",
    "/usr/bin/git push --force fork main",
    "/usr/bin/git reset --hard HEAD~1",
    "/usr/bin/git clean -fd",
    # 작업 내용을 버리는 git 명령
    "git reset --hard HEAD~1",
    "git reset HEAD~1 --hard",
    "git clean -fdx",
    "git clean -fd",
    "git clean --force -d",
    # 옵션 바로 뒤에 괄호·따옴표·백틱이 붙어도 같은 옵션이다
    "(cd build && git clean -fd)",
    "(git push -f)",
    "x=`git push -f`",
    'sh -c "rm -r -f build"',
    "psql -c 'DROP TABLE users'",
])
def test_dangerous_commands_are_denied(command):
    assert _decision(command) == "deny"


@pytest.mark.parametrize("command", [
    "git push fork main",
    "git push -u fork feat-fix-force-flag",
    "git fetch --force fork",
    "git commit -m x",
    "git commit -m x && git log -n 1",
    "git commit -m 'feat: add -n option'",
    "git commit -m 'docs: push --force is blocked'",
    "git reset --soft HEAD~1",
    "git reset HEAD file.txt",
    "git clean -n",
    "git clean -nd",
    "rm build.log",
    "rm -f my-report.txt",
    "rm -r build",
    # 서로 다른 명령의 옵션은 합쳐 보지 않는다
    "rm -r build && rm -f build.log",
    "rm -f a.txt; ls -R src",
    "npm run confirm -- -rf",
])
def test_normal_commands_pass(command):
    assert _decision(command) == "allow"


def test_guard_blocks_when_jq_is_missing(tmp_path):
    # jq가 없으면 명령을 읽지 못한다. 빈 값으로 통과시키면 가드가 꺼진 채 아무도 모른다.
    bare = tmp_path / "bare-bin"
    bare.mkdir()
    (bare / "cat").symlink_to("/bin/cat")
    r = subprocess.run([str(HOOK)], input=json.dumps({"tool_input": {"command": "ls"}}),
                       capture_output=True, text=True, env={"PATH": str(bare)})
    assert r.returncode == 2 and "jq" in r.stderr
