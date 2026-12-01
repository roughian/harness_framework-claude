#!/bin/bash
# TDD Guard Hook — PreToolUse[Edit|Write]
# 구현 코드를 작성하려 할 때, 해당 모듈의 테스트 파일이 먼저 존재하는지 체크.
# 테스트 없이 구현 코드를 작성하려 하면 차단.
# 판정할 수 없을 때(jq 없음)는 통과가 아니라 차단으로 끝낸다(exit 2 + stderr).

INPUT=$(cat)
if ! command -v jq >/dev/null 2>&1; then
  echo "TDD GUARD: jq가 없어 편집할 파일을 확인할 수 없습니다. jq를 설치한 뒤 다시 시도하세요(macOS: brew install jq)." >&2
  exit 2
fi
FILE_PATH=$(echo "$INPUT" | jq -r '.tool_input.file_path // empty')

# 파일 경로가 없으면 통과
if [ -z "$FILE_PATH" ]; then
  exit 0
fi

# 상대 경로는 세션이 일하던 폴더(훅 입력의 cwd) 기준이다. 프로젝트 루트에 붙여 읽으면, 하위 폴더에서 일하는 세션의
# `ui/bots.js`가 다른 파일을 가리켜 그 폴더에 있는 테스트를 찾지 못한다. cwd가 없으면 아래에서 프로젝트 루트 기준으로 읽는다.
case "$FILE_PATH" in
  /*) ;;
  *)
    SESSION_CWD=$(echo "$INPUT" | jq -r '.cwd // empty')
    case "$SESSION_CWD" in
      /*) FILE_PATH="${SESSION_CWD%/}/${FILE_PATH#./}" ;;
    esac
    ;;
esac
# `..`·`.`이 든 경로는 글자 그대로는 프로젝트 루트와 견줄 수 없다. 가장 가까운, 있는 폴더에서 풀어 쓴다(링크는 따라가지 않는다).
case "$FILE_PATH" in
  /*/../*|/*/./*|/../*|/./*)
    TAIL=$(basename "$FILE_PATH")
    HEAD_DIR=$(dirname "$FILE_PATH")
    while [ ! -d "$HEAD_DIR" ] && [ "$HEAD_DIR" != "/" ]; do
      TAIL="$(basename "$HEAD_DIR")/$TAIL"
      HEAD_DIR=$(dirname "$HEAD_DIR")
    done
    if RESOLVED=$(cd "$HEAD_DIR" 2>/dev/null && pwd); then
      FILE_PATH="${RESOLVED%/}/$TAIL"
    fi
    ;;
esac

# 프로젝트 루트 기준 경로(REL)로 판정한다. 절대 경로 전체로 보면 프로젝트 밖 폴더 이름(…/contest/…, …/tests/…)에 규칙이 걸린다.
PROJECT_ROOT="${CLAUDE_PROJECT_DIR:-$(git rev-parse --show-toplevel 2>/dev/null || pwd)}"
PROJECT_ROOT="${PROJECT_ROOT%/}"
case "$FILE_PATH" in
  "$PROJECT_ROOT"/*) REL="${FILE_PATH#"$PROJECT_ROOT"/}" ;;
  /*) REL="" ;;
  *) REL="${FILE_PATH#./}" ;;
esac

# 파일이 같은 저장소의 다른 worktree에 있으면 그 worktree가 기준 폴더다.
# CLAUDE_PROJECT_DIR는 세션을 시작한 폴더에 머문다. worktree에서 도는 서브에이전트(isolation: worktree)의 파일을
# 메인 체크아웃 기준으로 보면, 그 worktree에 먼저 쓴 테스트를 찾지 못한다.
common_dir() { git -C "$1" rev-parse --path-format=absolute --git-common-dir 2>/dev/null; }
case "$FILE_PATH" in
  /*)
    # 아직 없는 폴더의 새 파일이면 가장 가까운, 있는 폴더에서 찾는다.
    NEAREST=$(dirname "$FILE_PATH")
    while [ ! -d "$NEAREST" ] && [ "$NEAREST" != "/" ]; do
      NEAREST=$(dirname "$NEAREST")
    done
    FILE_ROOT=$(git -C "$NEAREST" rev-parse --show-toplevel 2>/dev/null)
    MAIN_ROOT=$(git -C "$PROJECT_ROOT" rev-parse --show-toplevel 2>/dev/null)
    # 같은 저장소인지는 답을 받았을 때만 믿는다. git이 답하지 못하면 양쪽이 둘 다 빈 값이라 '같다'가 된다.
    MAIN_COMMON=$(common_dir "${MAIN_ROOT:-$PROJECT_ROOT}")
    if [ -n "$FILE_ROOT" ] && [ -n "$MAIN_ROOT" ] && [ "$FILE_ROOT" != "$MAIN_ROOT" ] \
       && [ -n "$MAIN_COMMON" ] && [ "$(common_dir "$FILE_ROOT")" = "$MAIN_COMMON" ]; then
      PROJECT_ROOT="$FILE_ROOT"
      REL="$(git -C "$NEAREST" rev-parse --show-prefix 2>/dev/null)${FILE_PATH#"$NEAREST"/}"
    fi
    ;;
esac

# 프로젝트(와 그 worktree) 밖 파일은 이 프로젝트의 TDD 규칙 대상이 아니다
if [ -z "$REL" ]; then
  exit 0
fi
NAME=$(basename "$REL")

# 테스트 파일 자체를 수정하는 건 허용: 이름이 *.test.* / *.spec.* / *.setup.* 이거나 테스트 폴더 안에 있다.
# 부분 문자열로 맞추지 않는다. latest.ts, Inspector.tsx, contest-app/ 은 테스트가 아니다.
case "$NAME" in
  *.test.*|*.spec.*|*.setup.*)
    exit 0
    ;;
esac
case "/$REL" in
  */__tests__/*|*/__mocks__/*|*/tests/*|*/test/*|*/e2e/*)
    exit 0
    ;;
esac

# 설정/타입/스타일 파일은 테스트 불필요 — 허용
case "$REL" in
  *.json|*.css|*.scss|*.md|*.yml|*.yaml|*.env*|*.config.*|*tailwind*|*postcss*|*next.config*|*tsconfig*)
    exit 0
    ;;
esac

# types/ 폴더는 테스트 불필요 — 허용
case "/$REL" in
  */types/*|*/types.ts|*/types.d.ts)
    exit 0
    ;;
esac

# Next.js 프레임워크 파일은 허용 (layout, page, loading, error, not-found, global styles)
case "/$REL" in
  */layout.tsx|*/layout.ts|*/page.tsx|*/page.ts|*/loading.tsx|*/error.tsx|*/not-found.tsx|*/globals.css)
    exit 0
    ;;
esac

# 소스 파일이면 테스트 파일 존재 여부 확인
case "$NAME" in
  *.ts|*.tsx|*.js|*.jsx)
    DIR=$(dirname "$PROJECT_ROOT/$REL")
    BASENAME=$(printf '%s' "$NAME" | sed -E 's/\.(ts|tsx|js|jsx)$//')

    TEST_FOUND=false

    # 같은 폴더, 그 폴더나 상위 폴더의 __tests__
    for CANDIDATE_DIR in "$DIR" "$DIR/__tests__" "$(dirname "$DIR")/__tests__"; do
      for EXT in ts tsx js jsx; do
        if [ -f "${CANDIDATE_DIR}/${BASENAME}.test.${EXT}" ] || [ -f "${CANDIDATE_DIR}/${BASENAME}.spec.${EXT}" ]; then
          TEST_FOUND=true
          break 2
        fi
      done
    done

    # 프로젝트의 테스트 폴더 아래 어디든 (tests/unit/…, tests/ac/… 등)
    if [ "$TEST_FOUND" = false ]; then
      # find -name은 패턴이라 [id].tsx 같은 이름의 [ ] * ? 를 글자 그대로 맞추게 한다.
      PATTERN=$(printf '%s' "$BASENAME" | sed 's/[][*?\\]/\\&/g')
      # 확장자까지 맞춘다. `.test.*`로 찾으면 스냅샷(cart.test.ts.snap)이나 백업만 남아 있어도 테스트가 있는 것으로 본다.
      NAMES=()
      for EXT in ts tsx js jsx; do
        NAMES+=(-o -name "${PATTERN}.test.${EXT}" -o -name "${PATTERN}.spec.${EXT}")
      done
      for TEST_ROOT in tests test __tests__ src/__tests__; do
        [ -d "$PROJECT_ROOT/$TEST_ROOT" ] || continue
        if find "$PROJECT_ROOT/$TEST_ROOT" -type f \( "${NAMES[@]:1}" \) -print -quit 2>/dev/null | grep -q .; then
          TEST_FOUND=true
          break
        fi
      done
    fi

    if [ "$TEST_FOUND" = false ]; then
      # 문구는 셸에서 만들어 값으로 넘긴다. jq 프로그램 안에 작은따옴표를 쓰면 셸의 따옴표가 거기서 닫혀 이름이 빠진다.
      REASON="TDD GUARD: '${BASENAME}'에 대한 테스트 파일이 존재하지 않습니다. 구현 코드를 작성하기 전에 테스트를 먼저 작성하세요. (테스트 파일 예: ${BASENAME}.test.ts)"
      jq -n --arg reason "$REASON" '{
        hookSpecificOutput: {
          hookEventName: "PreToolUse",
          permissionDecision: "deny",
          permissionDecisionReason: $reason
        }
      }'
    fi
    ;;
  *.rs)
    # Rust는 단위 테스트를 구현과 같은 파일(#[cfg(test)] 모듈)에 두는 것이 관례다. 이름이 같은 테스트 파일을 찾지 않고,
    # 이 파일이 속한 crate에 돌릴 테스트가 있는지를 본다.
    # crate: 가장 가까운 Cargo.toml이 있는 폴더. 프로젝트 밖까지 올라가지 않는다. 없으면 cargo가 돌릴 자리가 없으니 판정하지 않는다.
    CRATE_REL=$(dirname "$REL")
    while [ ! -f "$PROJECT_ROOT/$CRATE_REL/Cargo.toml" ]; do
      if [ "$CRATE_REL" = "." ]; then
        exit 0
      fi
      CRATE_REL=$(dirname "$CRATE_REL")
    done
    if [ "$CRATE_REL" = "." ]; then
      IN_CRATE="$REL"
      TESTS_REL="tests"
    else
      IN_CRATE="${REL#"$CRATE_REL"/}"
      TESTS_REL="$CRATE_REL/tests"
    fi

    # 빌드 스크립트·벤치·예제는 테스트 대상이 아니다. (tests/ 아래는 위에서 이미 통과했다.)
    case "$IN_CRATE" in
      build.rs|benches/*|examples/*)
        exit 0
        ;;
    esac

    # 따로 둔 단위 테스트 파일은 테스트 파일이다: 부모에 `#[cfg(test)] mod tests;`를 두고 본문을 tests.rs에 두는 방식.
    # 이름 전체로 맞춘다. latest.rs, contests.rs는 구현이다.
    case "$NAME" in
      tests.rs|test.rs|*_tests.rs|*_test.rs)
        exit 0
        ;;
    esac

    # 테스트 모듈 표시: 모듈에 붙이는 #[cfg(test)]와 파일 전체에 거는 #![cfg(test)]
    TEST_MARK='#!?\[cfg\(test\)\]'

    # real_file <경로>: 링크를 모두 푼 실제 경로. 폴더는 `cd -P`로 실제 자리를 따라가고(글자로 `..`를 먼저 지우지 않는다),
    # 파일이 링크면 그 대상을 같은 방법으로 다시 푼다. 풀 수 없거나 링크가 돌고 돌면 실패.
    real_file() {
      local path="$1" folder target hops=0
      while :; do
        folder=$(cd -P "$(dirname "$path")" 2>/dev/null && pwd -P) || return 1
        path="${folder%/}/$(basename "$path")"
        [ -L "$path" ] || break
        hops=$((hops + 1))
        [ "$hops" -le 20 ] || return 1
        target=$(readlink "$path") || return 1
        case "$target" in
          /*) path="$target" ;;
          *) path="${folder%/}/$target" ;;
        esac
      done
      printf '%s' "$path"
    }

    # declared_rust_test_exists <crate 폴더>: Cargo.toml의 [[test]] 표가 가리키는 .rs 파일 가운데 실제로 있는 것이 있으면 성공.
    # path를 적지 않은 표는 tests/<name>.rs 나 tests/<name>/main.rs 다. 다른 표([[bench]]·[[example]]·[[bin]]·[lib])의 path는 테스트가 아니다.
    # 프로젝트 밖을 가리키는 경로(절대 경로, 프로젝트를 벗어나는 ..)는 세지 않는다.
    declared_rust_test_exists() {
      local declared real real_root
      while IFS= read -r declared; do
        case "$declared" in
          /*) continue ;;
          *.rs) ;;
          *) continue ;;
        esac
        # 여러 crate가 함께 쓰는 테스트는 crate 밖(../shared/api.rs)에 있을 수 있고, 링크일 수도 있다.
        # 링크를 모두 푼 실제 파일이 프로젝트 안의 일반 파일이면 센다. 글자로 본 경로는 믿지 않는다:
        # 저장소 안의 이름이 밖을 가리키는 링크일 수 있고, 링크 뒤의 `..`는 링크 대상의 위로 간다.
        # 먼저 적힌 경로 그대로 열리는 일반 파일인지 본다(운영체제가 링크를 따라가 판정한다). 아래에서 푼 경로만 보면,
        # 대상 끝에 `/`가 붙어 열리지 않는 링크도 이름을 다듬는 사이에 멀쩡한 파일로 보인다.
        [ -f "$1/$declared" ] || continue
        real=$(real_file "$1/$declared") || continue
        real_root=$(cd -P "$PROJECT_ROOT" 2>/dev/null && pwd -P) || continue
        case "$real" in
          "$real_root"/*) [ -f "$real" ] && return 0 ;;
        esac
      done <<DECLARED
$(awk '
  function value(line,    quote, end) {
    sub(/^[^=]*=[[:space:]]*/, "", line)
    quote = substr(line, 1, 1)
    if (quote != "\"" && quote != "\047") return ""
    line = substr(line, 2)
    end = index(line, quote)
    return end > 1 ? substr(line, 1, end - 1) : ""
  }
  function flush() {
    # test = false 인 대상은 cargo test가 돌리지 않는다.
    if (in_test && !is_off) {
      if (path != "") print path
      else if (name != "") { print "tests/" name ".rs"; print "tests/" name "/main.rs" }
    }
    path = ""; name = ""; is_off = 0
  }
  # TOML은 대괄호 안팎의 공백을 허용한다: [[ test ]]
  /^[[:space:]]*\[/ { flush(); in_test = ($0 ~ /^[[:space:]]*\[\[[[:space:]]*test[[:space:]]*\]\][[:space:]]*(#.*)?$/); next }
  in_test && /^[[:space:]]*test[[:space:]]*=[[:space:]]*false[[:space:]]*(#.*)?$/ { is_off = 1 }
  in_test && /^[[:space:]]*path[[:space:]]*=/ { path = value($0) }
  in_test && /^[[:space:]]*name[[:space:]]*=/ { name = value($0) }
  END { flush() }
' "$1/Cargo.toml" 2>/dev/null)
DECLARED
      return 1
    }

    # rust_autotests_off <crate 폴더>: [package]에 autotests = false 가 있으면 성공. 그러면 cargo는 tests/를 스스로 찾지 않고
    # [[test]]에 적은 것만 돌린다.
    rust_autotests_off() {
      awk '
        /^[[:space:]]*\[/ { in_package = ($0 ~ /^[[:space:]]*\[[[:space:]]*package[[:space:]]*\][[:space:]]*(#.*)?$/); next }
        in_package && /^[[:space:]]*autotests[[:space:]]*=[[:space:]]*false[[:space:]]*(#.*)?$/ { found = 1 }
        END { exit found ? 0 : 1 }
      ' "$1/Cargo.toml" 2>/dev/null
    }

    TEST_FOUND=false
    # 1) crate의 통합 테스트. cargo가 스스로 찾아 돌리는 것은 tests/<이름>.rs 와 tests/<이름>/main.rs 뿐이다(autotests를 끄지 않았을 때).
    #    tests/common/mod.rs 같은 보조 파일만 남았으면 돌 테스트가 없다.
    if ! rust_autotests_off "$PROJECT_ROOT/$CRATE_REL" && [ -d "$PROJECT_ROOT/$TESTS_REL" ] \
       && { find "$PROJECT_ROOT/$TESTS_REL" -mindepth 1 -maxdepth 1 -type f -name '*.rs' -print -quit 2>/dev/null
            find "$PROJECT_ROOT/$TESTS_REL" -mindepth 2 -maxdepth 2 -type f -name main.rs -print -quit 2>/dev/null
          } | grep -q .; then
      TEST_FOUND=true
    # 1-b) Cargo.toml의 [[test]]에 경로를 적어 둔 통합 테스트(tests/ 밖이나 하위 폴더). 그 파일이 crate 안에 실제로 있어야 한다.
    elif declared_rust_test_exists "$PROJECT_ROOT/$CRATE_REL"; then
      TEST_FOUND=true
    # 2) 이 파일에 이미 테스트 모듈이 있다
    elif [ -f "$PROJECT_ROOT/$REL" ] && grep -qE "$TEST_MARK" "$PROJECT_ROOT/$REL"; then
      TEST_FOUND=true
    # 3) 지금 쓰는 내용(Write의 content, Edit의 new_string)이 테스트 모듈을 함께 가져온다
    elif printf '%s' "$INPUT" | jq -r '(.tool_input.content // "") + "\n" + (.tool_input.new_string // "")' 2>/dev/null \
         | grep -qE "$TEST_MARK"; then
      TEST_FOUND=true
    fi

    if [ "$TEST_FOUND" = false ]; then
      REASON="TDD GUARD: '${REL}'이 속한 crate에 테스트가 없습니다. 구현 코드를 작성하기 전에 테스트를 먼저 작성하세요. (통합 테스트 파일 ${TESTS_REL}/<이름>.rs 를 먼저 쓰거나, 이 파일에 #[cfg(test)] 테스트 모듈을 구현과 함께 쓴다)"
      jq -n --arg reason "$REASON" '{
        hookSpecificOutput: {
          hookEventName: "PreToolUse",
          permissionDecision: "deny",
          permissionDecisionReason: $reason
        }
      }'
    fi
    ;;
esac

exit 0
