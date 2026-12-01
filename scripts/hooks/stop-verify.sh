#!/bin/bash
# Stop Verify — Stop 훅, SubagentStop[implementer] 훅
# 세션(또는 implementer 서브에이전트)이 끝나기 전에 린트·빌드·테스트를 돌린다(package.json이 있으면 npm, Cargo.toml이 있으면 cargo). 실패하면 exit 2 + stderr로 Claude에게 돌려줘 세션이 계속 고치게 한다.
# (exit 1은 막지도 전달하지도 않는다. stderr를 stdout으로 돌리면 Claude가 받을 내용이 없다.)
#
# 조용히 끝나는 경우(exit 0):
#   - 통과했다.
#   - HARNESS_ROLE=reviewer: review.py가 띄운 읽기 전용 리뷰어 세션이다. 고칠 수 없고 리뷰 결과만 내야 한다.
#   - stop_hook_active: 이 세션은 이미 한 번 되돌려졌다. 같은 실패로 끝없이 붙잡지 않는다(남은 실패는 execute.py의 AC·리뷰 게이트가 본다).
#   - package.json도 Cargo.toml도 없다: 검증할 것이 없다.
#   - 작업 트리가 지난번에 검증한 상태 그대로다: 질문에만 답한 세션이 멈출 때마다 전체 검증을 돌리지 않는다.

INPUT=$(cat)

if [ "${HARNESS_ROLE:-}" = "reviewer" ]; then
  exit 0
fi
if [ "$(printf '%s' "$INPUT" | jq -r '.stop_hook_active // false' 2>/dev/null)" = "true" ]; then
  exit 0
fi

ROOT="${CLAUDE_PROJECT_DIR:-$(git rev-parse --show-toplevel 2>/dev/null)}"

# 세션이 같은 저장소의 다른 worktree에서 일했으면(훅 입력의 cwd) 그 worktree를 검증한다.
# CLAUDE_PROJECT_DIR는 세션을 시작한 폴더에 머문다. 그대로 쓰면 isolation: worktree 서브에이전트(SubagentStop)의 변경은
# 보지도 못하고 메인 체크아웃만 다시 검증한다.
common_dir() { git -C "$1" rev-parse --path-format=absolute --git-common-dir 2>/dev/null; }
SESSION_CWD=$(printf '%s' "$INPUT" | jq -r '.cwd // empty' 2>/dev/null)
if [ -n "$SESSION_CWD" ] && [ -d "$SESSION_CWD" ] && [ -n "$ROOT" ]; then
  CWD_ROOT=$(git -C "$SESSION_CWD" rev-parse --show-toplevel 2>/dev/null)
  MAIN_ROOT=$(git -C "$ROOT" rev-parse --show-toplevel 2>/dev/null)
  # 같은 저장소인지는 답을 받았을 때만 믿는다. git이 답하지 못하면 양쪽이 둘 다 빈 값이라 '같다'가 된다.
  MAIN_COMMON=$(common_dir "${MAIN_ROOT:-$ROOT}")
  if [ -n "$CWD_ROOT" ] && [ -n "$MAIN_ROOT" ] && [ "$CWD_ROOT" != "$MAIN_ROOT" ] \
     && [ -n "$MAIN_COMMON" ] && [ "$(common_dir "$CWD_ROOT")" = "$MAIN_COMMON" ]; then
    ROOT="$CWD_ROOT"
  fi
fi
cd "$ROOT" 2>/dev/null || exit 0

# cargo_manifests: 이 체크아웃의 Cargo.toml들(한 줄에 하나). .gitignore 대상(target/), .fast/(fast-anything의 포팅 작업 폴더),
# vendor 받은 crate는 뺀다.
# 아직 커밋하지 않은 crate도 넣는다(--others). git 저장소가 아니면 루트의 Cargo.toml만 본다.
cargo_manifests() {
  local manifest
  {
    git -c core.quotePath=false ls-files --cached --others --exclude-standard -- Cargo.toml '*/Cargo.toml' 2>/dev/null \
      || { [ -f Cargo.toml ] && echo Cargo.toml; }
  } | while IFS= read -r manifest; do
    [ -f "$manifest" ] || continue
    case "/$manifest" in
      */.fast/*) continue ;;
    esac
    # `cargo vendor`가 받아 둔 남의 crate(폴더에 .cargo-checksum.json이 있다)는 우리 코드가 아니다.
    [ -f "$(dirname "$manifest")/.cargo-checksum.json" ] && continue
    printf '%s\n' "$manifest"
  done
}

CARGO_MANIFESTS=$(cargo_manifests)
if [ ! -f package.json ] && [ -z "$CARGO_MANIFESTS" ]; then
  exit 0
fi

# tree_state: 작업 트리 내용의 지문. 임시 index에 `git add -A` 한 뒤 `git write-tree`로 구한다.
# 실제 index는 건드리지 않는다. 미추적 파일은 넣고 .gitignore 대상은 뺀다. 커밋만 하고 내용이 같으면 지문도 같다.
tree_state() {
  local work index tree
  work=$(mktemp -d "${TMPDIR:-/tmp}/stop-verify.XXXXXX") || return
  index=$(git rev-parse --git-path index 2>/dev/null)
  # 실제 index를 베껴 시작하면 바뀌지 않은 파일을 다시 해시하지 않는다.
  if [ -f "$index" ]; then
    cp "$index" "$work/index"
  fi
  tree=$(GIT_INDEX_FILE="$work/index" git add -A . >/dev/null 2>&1 && GIT_INDEX_FILE="$work/index" git write-tree 2>/dev/null)
  rm -f "$work/index" "$work/index.lock"
  rmdir "$work" 2>/dev/null
  printf '%s' "$tree"
}

# 지문은 .git 아래에 둔다(worktree마다 따로, 커밋되지 않는다). git 저장소가 아니면 지문 없이 매번 검증한다.
STATE=$(tree_state)
STATE_FILE="$(git rev-parse --git-dir 2>/dev/null)/harness-stop-verify.state"
if [ -n "$STATE" ] && [ "$(cat "$STATE_FILE" 2>/dev/null)" = "$STATE" ]; then
  exit 0
fi

# run_checks: 앞의 검사가 실패하면 뒤의 것은 돌리지 않는다.
run_checks() {
  local manifest root roots="" dir
  if [ -f package.json ]; then
    npm run lint --if-present && npm run build --if-present && npm run test --if-present || return
  fi
  [ -n "$CARGO_MANIFESTS" ] || return 0
  # Cargo.toml은 있는데 cargo가 없으면 검증하지 못한 것이다. 통과로 끝내지 않는다.
  if ! command -v cargo >/dev/null 2>&1; then
    echo "cargo가 없어 Rust 코드를 검증하지 못했습니다. Rust 도구를 설치한 뒤 다시 시도하세요(https://rustup.rs)."
    return 127
  fi
  # 각 manifest가 속한 workspace의 맨 위 manifest를 cargo에게 묻고, 그 폴더마다 한 번씩 돌린다.
  # 폴더 위치로 짐작하지 않는다. 다른 Cargo.toml 아래에 있어도 그 workspace의 구성원이 아닐 수 있다(exclude, 따로 둔 crate).
  # 목록은 3번으로 읽는다. 표준 입력으로 주면 cargo가 돌린 프로그램이 나머지 줄을 읽어 버릴 수 있다.
  while IFS= read -r manifest <&3; do
    root=$(cargo locate-project --workspace --message-format plain --manifest-path "$manifest") || return
    roots="$roots$(dirname "$root")
"
  done 3<<MANIFESTS
$CARGO_MANIFESTS
MANIFESTS
  while IFS= read -r dir <&3; do
    [ -n "$dir" ] || continue
    ( cd "$dir" \
      && cargo fmt --all -- --check \
      && cargo clippy --workspace --all-targets -- -D warnings \
      && cargo test --workspace ) || return
  done 3<<DIRS
$(printf '%s' "$roots" | sort -u)
DIRS
}

RAN=""
if [ -f package.json ]; then
  RAN="npm run lint, build, test"
fi
if [ -n "$CARGO_MANIFESTS" ]; then
  RAN="${RAN:+$RAN, }cargo fmt, clippy, test"
fi

OUTPUT=$(run_checks 2>&1)
CODE=$?

# 통과든 실패든 이 상태는 검증했다. 같은 상태에서 같은 실패를 되풀이해 돌려주지 않는다.
if [ -n "$STATE" ]; then
  printf '%s\n' "$STATE" > "$STATE_FILE"
fi

if [ "$CODE" -eq 0 ]; then
  exit 0
fi

{
  echo "린트·빌드·테스트가 실패했습니다 ($RAN 순서, exit $CODE)."
  echo "이 세션의 변경 때문이면 고친 뒤 끝내세요. 이 세션과 무관하게 이미 실패하던 것이면 그 사실을 알리고 끝내도 됩니다."
  echo "마지막 출력:"
  printf '%s\n' "$OUTPUT" | tail -n 40
} >&2
exit 2
