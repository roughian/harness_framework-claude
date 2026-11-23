#!/bin/bash
# TDD Guard Hook — PreToolUse[Edit|Write]
# 구현 코드를 작성하려 할 때, 해당 모듈의 테스트 파일이 먼저 존재하는지 체크.
# 테스트 없이 구현 코드를 작성하려 하면 차단.

INPUT=$(cat)
FILE_PATH=$(echo "$INPUT" | jq -r '.tool_input.file_path // empty')

# 파일 경로가 없으면 통과
if [ -z "$FILE_PATH" ]; then
  exit 0
fi

# 프로젝트 루트 기준 경로(REL)로 판정한다. 절대 경로 전체로 보면 프로젝트 밖 폴더 이름(…/contest/…, …/tests/…)에 규칙이 걸린다.
PROJECT_ROOT="${CLAUDE_PROJECT_DIR:-$(git rev-parse --show-toplevel 2>/dev/null || pwd)}"
PROJECT_ROOT="${PROJECT_ROOT%/}"
case "$FILE_PATH" in
  "$PROJECT_ROOT"/*) REL="${FILE_PATH#"$PROJECT_ROOT"/}" ;;
  /*) exit 0 ;;  # 프로젝트 밖 파일은 이 프로젝트의 TDD 규칙 대상이 아니다
  *) REL="${FILE_PATH#./}" ;;
esac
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
      jq -n --arg name "$BASENAME" '{
        hookSpecificOutput: {
          hookEventName: "PreToolUse",
          permissionDecision: "deny",
          permissionDecisionReason: ("TDD GUARD: '" + $name + "'에 대한 테스트 파일이 존재하지 않습니다. 구현 코드를 작성하기 전에 테스트를 먼저 작성하세요. (테스트 파일 예: " + $name + ".test.ts)")
        }
      }'
    fi
    ;;
esac

exit 0
