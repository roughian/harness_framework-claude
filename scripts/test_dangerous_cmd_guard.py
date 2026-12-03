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
    # 리뷰 훅 경로 바꾸기(core.hooksPath): pre-push 리뷰 훅을 꺼 버린다. --no-verify와 같은 우회다. 키는 대소문자를 가리지 않는다.
    "git -c core.hooksPath=/dev/null push fork main",
    "git -c core.hookspath=x commit -m x",
    "git -C ../wt-a -c core.hooksPath=/tmp/h push fork main",
    "git config core.hooksPath /dev/null",
    "git config --global core.hooksPath x",
    "git config --local core.hooksPath x",
    "git config core.hookspath x",
    "git config --unset core.hooksPath",
    "git config --global --unset core.hooksPath",
    "git config set core.hooksPath x",
    "git config unset core.hooksPath",
    'git -C "/Volumes/my repo" config core.hooksPath x',
    'bash -c "git config core.hooksPath x"',
    "cd x && git config core.hooksPath y",
    # `+`로 시작하는 refspec은 강제 push다
    "git push origin +main",
    'git push origin "+HEAD:main"',
    "git push origin '+a:b'",
    "git -C ../x push fork +a:b",
    "git push fork main +feat:feat",
    "git push -u fork +main",
    # 줄 잇기(역슬래시+줄바꿈)로 나눠 적어도 같은 명령이다
    "git push \\\n  --force fork main",
    "rm -r \\\n -f build",
    "git push --no\\\n-verify fork main",
    "git config core.hooks\\\nPath x",
    "git push origin \\\n  +main",
    # 전역 옵션의 경로 안 & 때문에 호출부가 끊겨 하위 명령을 알 수 없어도 같다
    'git -C "/Volumes/R&D/repo" push origin +main',
    'git -C "/Volumes/R&D/repo" push --dry-run origin "+HEAD:main"',
    'git -C "/Volumes/R&D/repo" config core.hooksPath x',
    'git -C "/Volumes/R&D/repo" config --unset core.hooksPath',
    "git config core.hooksPath .x 2>/dev/null",
    "git config core.hooksPath .x >/dev/null 2>&1",
    # 경로 안의 & 뒤에 온 전역 옵션 -c 도 같다(호출부가 끊겨 하위 명령을 알 수 없는 길)
    'git -C "/fixture/R&D" -c core.hooksPath=.githooks status',
    'git -C "/Volumes/R&D/repo" -c core.hookspath=/dev/null push fork main',
    # 경로 안에 하위 명령과 같은 낱말이 있어도 그 뒤의 전역 옵션을 본다
    'git -C "/Volumes/my push dir" -c core.hooksPath=/dev/null push fork main',
    "git config core.hooksPath .x # 바꾼다",
    # 호출을 감싼 괄호·명령 치환·백틱이 키 바로 뒤에서 닫혀도 같은 명령이다
    "(git config --unset core.hooksPath)",
    "(cd repo && git config --unset core.hooksPath)",
    "(cd repo && git config unset core.hooksPath)",
    "x=$(git config --unset core.hooksPath)",
    "x=`git config --unset-all core.hooksPath`",
    # 키 뒤에 온 옵션은 git이 값으로 읽는다: `<키> --get`은 값을 "--get"으로 바꾼다(git 2.54에서 확인)
    "git config core.hooksPath --get",
    "git config core.hooksPath --unset",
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
    # hooksPath를 읽는 것, git 밖에서 그 낱말을 쓰는 것은 막지 않는다
    "git config --get core.hooksPath",
    "git config get core.hooksPath",
    "git config --list",
    "git config --global --get core.hooksPath",
    "git config user.name x",
    "grep -rn hooksPath scripts",
    "scripts/install_git_hooks.sh",
    'git commit -m "docs: core.hooksPath is read by the install script"',
    # 일반 push와, 이름 안에 +가 든 것은 강제가 아니다
    "git push origin main",
    "git push -u origin feat-x",
    "git push origin feature+fix",
    "git push origin HEAD:feature+fix",
    'git commit -m "a + b"',
    'git commit -m "+1 for this"',
    "git -C ../x push fork main",
    # 줄 잇기로 나눈 평범한 명령
    "git push \\\n  fork main",
    "rm -r \\\n build",
    # 하위 명령을 알 수 없는 경우(경로 안의 &)에도 평범한 push와 읽기는 통과한다
    'git -C "/Volumes/R&D/repo" push origin main',
    'git -C "/Volumes/R&D/repo" config --get core.hooksPath',
    'git -C "/Volumes/R&D/repo" config core.hooksPath',
    # 리다이렉션은 값이 아니다: 읽기다
    "git config core.hooksPath 2>/dev/null",
    "git config core.hooksPath >/dev/null",
    "git config core.hooksPath > /dev/null",
    "git config core.hooksPath 2>&1",
    "git config core.hooksPath &>/dev/null",
    "git config --global core.hooksPath 2>/dev/null",
    # 셸 주석도 값이 아니다
    "git config core.hooksPath # 설치 확인",
    # -c 는 git의 전역 옵션일 때만 본다. 하위 명령 뒤의 검색 문구·메시지에 같은 글이 있어도 막지 않는다
    'git log --grep "-c core.hooksPath=x"',
    'git commit -m "note: -c core.hooksPath=x is refused by the guard"',
    # 괄호·명령 치환·백틱 안에서 읽는 것도 읽기다(값을 변수에 담거나 비교하는 흔한 꼴)
    "hooks=$(git config core.hooksPath)",
    'echo "$(git config core.hooksPath)"',
    "x=`git config core.hooksPath`",
    "(cd repo && git config --get core.hooksPath)",
    '[ "$(git config core.hooksPath)" = .githooks ] && echo ok',
    # 감싼 괄호·백틱이 닫힌 뒤의 글은 그 호출의 인자가 아니다. 거기 있는 set·--unset은 하위 명령도 옵션도 아니다
    'echo "$(git config core.hooksPath) is set locally"',
    'echo "$(git config core.hooksPath) --unset was not used"',
    'echo "hooks: `git config core.hooksPath` unset by nobody"',
])
def test_normal_commands_pass(command):
    assert _decision(command) == "allow"


@pytest.mark.parametrize("command", ["git config core.hooksPath x", "git push origin +main"])
def test_denial_names_the_hooks_path_and_plus_refspec_rules(command):
    r = subprocess.run([str(HOOK)], input=json.dumps({"tool_input": {"command": command}}),
                       capture_output=True, text=True)
    reason = json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
    assert "core.hooksPath" in reason and "`+`로 시작하는 강제 push" in reason


def test_guard_blocks_when_jq_is_missing(tmp_path):
    # jq가 없으면 명령을 읽지 못한다. 빈 값으로 통과시키면 가드가 꺼진 채 아무도 모른다.
    bare = tmp_path / "bare-bin"
    bare.mkdir()
    (bare / "cat").symlink_to("/bin/cat")
    r = subprocess.run([str(HOOK)], input=json.dumps({"tool_input": {"command": "ls"}}),
                       capture_output=True, text=True, env={"PATH": str(bare)})
    assert r.returncode == 2 and "jq" in r.stderr
