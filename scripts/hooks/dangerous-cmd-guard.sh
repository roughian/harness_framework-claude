#!/bin/bash
# Dangerous Command Guard — PreToolUse[Bash]
# 되돌릴 수 없는 명령과 리뷰 건너뛰기를 막는다.
#   - rm에 재귀와 강제 옵션이 함께 있을 때, git push 강제(--force, -f, `+`로 시작하는 refspec), git reset --hard, git clean 강제, DROP TABLE
#   - git --no-verify, HARNESS_SKIP_GIT_REVIEW=, 리뷰 훅 경로 바꾸기(git -c core.hooksPath=…, git config로 core.hooksPath 설정·삭제)
#     (리뷰 훅 건너뛰기. 받아들이지 않을 지적은 사람이 자기 터미널에서 정한다. core.hooksPath를 읽는 것은 막지 않는다)
# 한 가지 철자가 아니라 옵션의 뜻으로 판정한다(-rf, -fr, -r -f, -Rf, --recursive --force는 같은 명령이다).
# 줄 잇기(역슬래시+줄바꿈)는 먼저 이어 붙인 뒤 판정한다.
# 따옴표는 해석하지 않으므로 문자열 안의 명령도 막는다(bash -c, xargs, find -exec를 놓치지 않기 위해서다).
# 따옴표를 보는 곳은 git의 하위 명령을 찾을 때뿐이다(git_subcommand): 전역 옵션의 인자가 어디서 끝나는지 알아야 한다.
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

# 줄 잇기를 이어 붙인다: `git push \<줄바꿈> --force`도 같은 명령이다.
COMMAND=${COMMAND//$'\\\n'/}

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

# 셸 낱말 하나의 모양. 따옴표로 묶인 구간("…", '…'), 역슬래시로 이은 글자(\ ), 명령 치환($(…), `…`)까지 한 낱말로 읽는다.
# 값을 풀거나 실행하지 않고 인자가 어디서 끝나는지만 본다. 공백으로만 나누면 공백이 든 경로의 뒷부분이 다음 낱말로 읽힌다.
SHELL_WORD='^[[:space:]]*(("([^"\\]|\\.)*"|'\''[^'\'']*'\''|\\.|\$\([^()]*\)|`[^`]*`|[^[:space:]"'\''\\()`])+)'

# git_subcommand <호출부>: git 뒤의 전역 옵션과 그 인자(-C <경로>, -c <설정>, --git-dir <경로> …)를 건너뛴 첫 낱말.
# 하위 명령에 닿기 전에 낱말이 끝나는 곳을 알 수 없으면 ?를 낸다: 따옴표가 호출부 안에서 닫히지 않았거나
# (문자열 안의 ; & | 에서 호출부가 끊긴다) 명령 치환이 겹쳐 있다.
# 둘째 인자로 globals를 주면 하위 명령 대신 그 앞의 글(전역 옵션과 그 인자)을 낸다.
git_subcommand() {
  local all="${1#*git}" want="${2:-}" rest word skip_next=""
  rest="$all"
  while [[ $rest =~ $SHELL_WORD ]]; do
    word=${BASH_REMATCH[1]}
    rest=${rest:${#BASH_REMATCH[0]}}
    if [ -z "$skip_next" ] && [ "${word#-}" = "$word" ]; then
      if [ "$want" = globals ]; then
        printf '%s' "${all:0:$(( ${#all} - ${#rest} - ${#BASH_REMATCH[0]} ))}"
        return
      fi
      # 따옴표를 붙여 적은 하위 명령("reset", \reset)도 같은 명령이다.
      printf '%s' "$word" | tr -d "\"'\\\\"
      return
    fi
    # 옵션이나 그 인자다. 바로 뒤가 공백이 아니면 낱말이 거기서 끝난 것이 아니다.
    case "${rest:0:1}" in
      ''|[[:space:]]) ;;
      ')'|'`') return ;;  # 호출부를 감싼 괄호·백틱이 닫혔다. 하위 명령 없이 끝난 호출이다($(git --version)).
      *) printf '?'; return ;;  # 읽지 못한 따옴표·괄호 앞에서 멈췄다.
    esac
    if [ -n "$skip_next" ]; then
      skip_next=""
      continue
    fi
    case "$word" in
      -C|-c|--git-dir|--work-tree|--namespace|--config-env|--attr-source) skip_next=1 ;;
    esac
  done
  # 낱말로 읽지 못한 글자가 남았다. 닫는 괄호·백틱이면 호출이 끝난 것이고, 그 밖에는 닫히지 않은 따옴표나 겹친 치환이다.
  case "${rest#"${rest%%[![:space:]]*}"}" in
    ''|')'*|'`'*) ;;
    *) printf '?' ;;
  esac
}

# has_word <낱말|낱말>: 명령 전체에 그 낱말이 따로 떨어져 있는가(다른 낱말이나 경로의 한 조각이 아닌).
has_word() {
  printf '%s\n' "$COMMAND" | grep -qE "(^|[^[:alnum:]_./-])($1)([^[:alnum:]_./-]|\$)"
}

# changes_hooks_path <git config 호출부>: core.hooksPath를 설정하거나 지우는가. 읽기(--get, get, --list)는 아니다.
# 키는 대소문자를 가리지 않는다. 값이 따라오지 않는 `git config core.hooksPath`는 읽기다.
# 호출을 감싼 괄호·백틱이 키 바로 뒤에서 닫혀도 같은 키다: (cd x && git config --unset core.hooksPath), $(…), `…`.
# 하위 명령(set, unset)과 옵션은 키 앞까지만 본다. git은 키 뒤의 낱말을 값으로 읽고(`<키> --get`은 값을 "--get"으로 바꾼다),
# 감싼 괄호가 닫힌 뒤의 글은 그 호출의 것이 아니다(echo "$(git config core.hooksPath) is set locally"의 set).
changes_hooks_path() {
  local key='(^|[[:space:]"'\''])core\.hookspath([[:space:]"'\'')`]|$)' before
  # 리다이렉션(2>/dev/null, > f, 2>&1, &>f)과 뒤에 붙인 셸 주석(# …)은 값이 아니다. 호출부가 & 에서 끊겨 `2>`만 남은 것도 뗀다.
  set -- "$(printf '%s\n' "$1" | sed -E -e 's/[0-9&]*>>?[[:space:]]*&?[^[:space:]]*//g' -e 's/[[:space:]]#.*$//')"
  printf '%s\n' "$1" | grep -qiE "$key" || return 1
  before=$(printf '%s\n' "$1" | grep -oiE '^.*core\.hookspath')
  if options "$before" | grep -qxE -e '--(get|get-all|get-regexp|list)|-l'; then
    return 1
  fi
  printf '%s\n' "$before" | grep -qE '[[:space:]](set|unset)[[:space:]]' && return 0
  options "$before" | grep -qxE -e '--(unset|unset-all|replace-all|add)' && return 0
  printf '%s\n' "$1" | grep -qiE "core\.hookspath[\"']?[[:space:]]+[^[:space:]]"
}

# forces_refspec <git push 호출부>: `+`로 시작하는 refspec이 있는가(+main, "+HEAD:main"). 이름 안의 +(feature+fix)는 아니다.
forces_refspec() {
  printf '%s\n' "$1" | grep -qE "(^|[[:space:]])[\"']?\\+[^[:space:]]"
}

# overrides_hooks_path <글>: git 전역 옵션 `-c core.hooksPath=<경로>`가 있는가. 그 호출 동안 리뷰 훅 경로를 바꾼다.
overrides_hooks_path() {
  printf '%s\n' "$1" | grep -qiE '(^|[[:space:]])-c[[:space:]]*["'\'']?core\.hookspath='
}

is_dangerous() {
  local call sub
  if printf '%s\n' "$COMMAND" | grep -qE 'DROP[[:space:]]+TABLE|git[[:space:]].*--no-verify|HARNESS_SKIP_GIT_REVIEW='; then
    return 0
  fi
  while IFS= read -r call; do
    if is_recursive "$call" && is_forced "$call"; then
      return 0
    fi
  done < <(calls rm)
  while IFS= read -r call; do
    sub=$(git_subcommand "$call")
    # 전역 옵션은 하위 명령 앞에만 온다. 그 앞만 본다(뒤의 검색 문구·커밋 메시지에 같은 글이 있어도 막지 않는다).
    # 하위 명령을 알 수 없으면(?) 아래에서 명령 전체를 본다.
    if [ "$sub" != '?' ] && overrides_hooks_path "$(git_subcommand "$call" globals)"; then
      return 0
    fi
    case "$sub" in
      push) { is_forced "$call" || forces_refspec "$call"; } && return 0 ;;
      clean) is_forced "$call" && return 0 ;;
      config) changes_hooks_path "$call" && return 0 ;;
      reset) options "$call" | grep -qx -e '--hard' && return 0 ;;
      '?')
        # 하위 명령을 알 수 없다. 통과시키지 않고 명령 전체에서 찾는다(다른 명령의 옵션에 걸릴 수 있어도 놓치는 것보다 낫다).
        if has_word 'push|clean' && is_forced "$COMMAND"; then
          return 0
        fi
        if has_word 'reset' && options "$COMMAND" | grep -qx -e '--hard'; then
          return 0
        fi
        if has_word 'push' && forces_refspec "$COMMAND"; then
          return 0
        fi
        if has_word 'config' && changes_hooks_path "$COMMAND"; then
          return 0
        fi
        if overrides_hooks_path "$COMMAND"; then
          return 0
        fi
        ;;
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
    "permissionDecisionReason": "위험한 명령어가 감지되었습니다. 재귀 강제 삭제(rm -rf와 그 변형), git push 강제(--force, -f, `+`로 시작하는 강제 push), git reset --hard, git clean 강제, DROP TABLE, 리뷰 훅 건너뛰기(git --no-verify, HARNESS_SKIP_GIT_REVIEW=), 리뷰 훅 경로 바꾸기(core.hooksPath)는 실행할 수 없습니다."
  }
}
EOF
fi

exit 0
