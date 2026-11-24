#!/bin/bash
# Dangerous Command Guard — PreToolUse[Bash]
# 되돌릴 수 없는 명령과 리뷰 건너뛰기를 막는다.
#   - rm에 재귀와 강제 옵션이 함께 있을 때, git push 강제, git reset --hard, git clean 강제, DROP TABLE
#   - git --no-verify, HARNESS_SKIP_GIT_REVIEW= (리뷰 훅 건너뛰기. 받아들이지 않을 지적은 사람이 자기 터미널에서 정한다)
# 한 가지 철자가 아니라 옵션의 뜻으로 판정한다(-rf, -fr, -r -f, -Rf, --recursive --force는 같은 명령이다).
# 따옴표는 해석하지 않으므로 문자열 안의 명령도 막는다(bash -c, xargs, find -exec를 놓치지 않기 위해서다).
# 로컬 게이트는 실수 방지용이다. 셸을 가진 행위자의 의도적 우회는 막지 않는다(AI Review 상태 체크는 표시용).
# 판정할 수 없을 때(jq 없음)는 통과가 아니라 차단으로 끝낸다(exit 2 + stderr). 빈 값으로 통과시키면 가드가 꺼진 채 아무도 모른다.

INPUT=$(cat)
if ! command -v jq >/dev/null 2>&1; then
  echo "위험 명령 가드: jq가 없어 명령을 확인할 수 없습니다. jq를 설치한 뒤 다시 시도하세요(macOS: brew install jq)." >&2
  exit 2
fi
COMMAND=$(echo "$INPUT" | jq -r '.tool_input.command // empty')

if [ -z "$COMMAND" ]; then
  exit 0
fi

# calls <이름>: 그 명령을 부르는 자리마다, 이름부터 그 명령이 끝나는 곳(; & | 줄바꿈)까지를 한 줄씩 낸다.
# 이름 앞이 글자·숫자·_ . - 이면 다른 낱말의 끝이다(confirm, x.rm, my-rm). /bin/rm 같은 경로 호출은 같은 명령이므로 / 는 거르지 않는다.
calls() {
  printf '%s\n' "$COMMAND" | grep -oE "(^|[^[:alnum:]_.-])$1[[:space:]][^;&|]*"
}

# options <호출부>: 옵션 토큰(-x, --long)만 한 줄씩 낸다. 따옴표와, 뒤에 붙은 괄호·백틱 같은 기호는 떼어 낸다.
options() {
  printf '%s\n' "$1" | grep -oE '(^|[[:space:]])-[^[:space:]]+' | tr -d "[:blank:]\"'" | sed -E 's/[^[:alnum:]]+$//'
}

# -rf처럼 묶인 짧은 옵션 안의 글자도 본다.
is_recursive() { options "$1" | grep -qE -e '^(-[a-zA-Z]*[rR][a-zA-Z]*|--recursive)$'; }
is_forced() { options "$1" | grep -qE -e '^(-[a-zA-Z]*f[a-zA-Z]*|--force.*)$'; }

# git_subcommand <호출부>: git 뒤의 전역 옵션(-C <경로>, -c <설정>)을 건너뛴 첫 단어.
git_subcommand() {
  local word skip_next=""
  set -f  # 단어로 나눌 때 * 같은 글자가 파일 이름으로 풀리지 않게
  set -- $1
  set +f
  shift
  for word in "$@"; do
    if [ -n "$skip_next" ]; then
      skip_next=""
      continue
    fi
    case "$word" in
      -C|-c) skip_next=1 ;;
      -*) ;;
      *) printf '%s' "$word"; return ;;
    esac
  done
}

is_dangerous() {
  local call
  if printf '%s\n' "$COMMAND" | grep -qE 'DROP[[:space:]]+TABLE|git[[:space:]].*--no-verify|HARNESS_SKIP_GIT_REVIEW='; then
    return 0
  fi
  while IFS= read -r call; do
    if is_recursive "$call" && is_forced "$call"; then
      return 0
    fi
  done < <(calls rm)
  while IFS= read -r call; do
    case "$(git_subcommand "$call")" in
      push|clean) is_forced "$call" && return 0 ;;
      reset) options "$call" | grep -qx -e '--hard' && return 0 ;;
    esac
  done < <(calls git)
  return 1
}

if is_dangerous; then
  cat << 'EOF'
{
  "hookSpecificOutput": {
    "hookEventName": "PreToolUse",
    "permissionDecision": "deny",
    "permissionDecisionReason": "위험한 명령어가 감지되었습니다. 재귀 강제 삭제(rm -rf와 그 변형), git push 강제, git reset --hard, git clean 강제, DROP TABLE, 리뷰 훅 건너뛰기(git --no-verify, HARNESS_SKIP_GIT_REVIEW=)는 실행할 수 없습니다."
  }
}
EOF
fi

exit 0
