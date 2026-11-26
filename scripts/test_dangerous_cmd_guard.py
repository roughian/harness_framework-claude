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
    # 전역 옵션의 인자에 공백이 있어도(따옴표·역슬래시) 그 뒤의 하위 명령을 본다. 저장소 경로에 공백이 있는 경우다.
    'git -C "/Volumes/my repo" reset --hard',
    'git -C "/Volumes/my repo" push --force fork main',
    'git -C "/Volumes/my repo" clean -fd',
    "git -C '/Volumes/my repo' reset --hard",
    "git -C /Volumes/my\\ repo reset --hard",
    'git -C "/Volumes/my \\"quoted\\" repo" reset --hard',
    'git -c user.name="A B" push -f',
    'git -C "/a b" -c user.name="A B" reset --hard',
    'bash -c "git -C \'/Volumes/my repo\' clean -fd"',
    # 인자를 따로 받는 다른 전역 옵션도 건너뛴다
    "git --git-dir /x/.git reset --hard",
    "git --work-tree /x --git-dir=/x/.git clean -fd",
    'git --git-dir="/Volumes/my repo/.git" reset --hard',
    "git --namespace ns push --force fork main",
    # 전역 옵션의 값이 호출 안에서 닫히지 않는 따옴표로 끊겨도 통과시키지 않는다
    'git -c user.name="A&B" push -f',
    # 명령 치환으로 적은 경로도 한 인자다(안에 공백이 있다). 겹친 치환은 끝을 알 수 없어 명령 전체에서 찾는다.
    "git -C $(git rev-parse --show-toplevel) reset --hard",
    'git -C "$(git rev-parse --show-toplevel)" clean -fd',
    "git -C `pwd -P` push -f",
    "git -C $(dirname $(pwd)) reset --hard",
    # 따옴표를 붙여 적은 하위 명령도 같은 명령이다
    'git "reset" --hard',
    # 전역 옵션의 따옴표가 호출 안에서 닫히지 않으면(경로 안의 ; & | 에서 끊김) 하위 명령을 알 수 없다. 명령 전체에서 찾는다.
    'git -C "/Volumes/R&D/repo" reset --hard',
    'git -C "/Volumes/a;b/repo" push -f',
    'git -C "/Volumes/a|b/repo" clean -fd',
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
    'git commit -m "fix: block git -C <path> reset --hard"',
    'git -C "/Volumes/my repo" commit -m "docs: reset --hard is blocked"',
    "git reset --soft HEAD~1",
    "git reset HEAD file.txt",
    "git clean -n",
    "git clean -nd",
    # 전역 옵션의 인자(경로·설정값)에 든 낱말은 하위 명령이 아니다
    'git -C "/tmp/my push repo" fetch -f',
    'git -C "/tmp/reset here" status --short',
    'git -C "/Volumes/my repo" push fork main',
    'git -C "/Volumes/my repo" reset --soft HEAD~1',
    'git -C "/Volumes/my repo" clean -n',
    "git --git-dir /x/push/.git fetch --force",
    'git -c user.name="clean reset" commit -m x',
    'git -C "/Volumes/R&D/repo" status',
    'git -C "/Volumes/R&D/repo" fetch --force',
    "git -C $(git rev-parse --show-toplevel) status",
    'git -C "$(git rev-parse --show-toplevel)" push fork main',
    "git -C $(dirname $(pwd)) fetch --force",
    "x=$(git -C /a status)",
    # 괄호·백틱 안에서 하위 명령 없이 끝난 git 호출(--version 등)은 거기서 끝난 것이다. 뒤따르는 다른 명령의 옵션과 엮지 않는다.
    "v=$(git --version); git push fork main; rm -f tmp.txt",
    "echo `git --exec-path` && git push fork main && rm -f a.txt",
    'echo "$(git --version)" && git reset --soft HEAD~1 && grep --hard x',
    "(git -C /a ) && git push fork main && rm -f a.txt",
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
