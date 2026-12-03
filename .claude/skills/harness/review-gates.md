`/harness`의 G 절이다. 전체 지도와 오케스트레이터 원칙은 같은 폴더의 `SKILL.md`에 있다.

# G. 리뷰가 도는 곳 (3곳)

| 시점 | 장치 | 리뷰 범위 | 막는 조건 |
|---|---|---|---|
| phase 끝 | `scripts/execute.py` 리뷰 게이트 | 첫 리뷰 → 수정 → 검증 리뷰(수정분만), 최대 2번 | 차단 지적이 남음(REVIEW.md 차단 규칙) → blocked |
| `git push` | `.githooks/pre-push` → `scripts/git_review_gate.py` | push 범위. 이미 통과한 커밋(아래 "통과 판정")은 건너뛰고, 직전 push에서 막혔으면 그 지적과 수정분만 검증한다. 검증 2회 뒤에도 남으면 리뷰를 멈추고 사람에게 넘긴다(다시 리뷰: `.review/latest.json` 삭제, 받아들이지 않음: 사람이 자기 터미널에서 `HARNESS_SKIP_GIT_REVIEW=1 git push`) | 차단 지적, 리뷰어 전원 실패, 새 브랜치의 기준(main·origin/main) 없음 |
| PR을 연 뒤 | `python3 scripts/pr_review.py --pr <번호>` (이 Mac에서) | 리뷰하지 않는다. push 때 남은 결과(`.git/harness-review/results/<커밋>.json`)를 붙인다 | 위험도 라벨·코멘트·상태 체크 `AI Review`. 차단 지적이나 critical의 RFC/ADR 링크 누락이면 failure |

- 리뷰어는 리뷰 대상이 아니라 **기준 커밋(base)의 REVIEW.md**로 판정한다(`review.py`가 프롬프트에 붙인다). 변경이 자기를 판정하는 기준을 고칠 수 없게 하기 위해서다. REVIEW.md를 고친 변경은 merge된 뒤의 리뷰부터 새 기준이 적용된다.
- 게이트 자체(REVIEW.md, `harness.config.json`, 리뷰·실행 스크립트, 훅, `.claude/`)를 고친 변경은 크기와 관계없이 교차 리뷰한다(`review.full_review_paths`).
- **통과 판정**은 그 커밋의 리뷰 결과 한 건(`.git/harness-review/results/<커밋>.json`)으로 한다(`review.passing_review`). 차단 0건이고, 커밋된 내용만 본 리뷰이고, 그 리뷰가 본 범위가 판정하려는 범위를 덮어야 통과다. pre-push와 `--watch`의 merge가 같은 판정을 쓰고, 위험도도 그 결과에서 읽는다. rebase·amend로 커밋이 바뀌면 내용이 같아도 다시 리뷰한다. 이유: 같은 내용의 다른 커밋까지 통과로 치려고 둔 기록 파일·막힌 목록·잠금에서 구멍이 계속 나왔다. 리뷰 한 번(몇 분)이 그 장치를 지키는 비용보다 싸다. 옛 버전이 남긴 통과 기록 파일(`.git/harness-review/passed`)은 읽지 않는다. 옛 코드로 도는 worktree가 남아 있는 동안에는 결과를 보관할 때 그 커밋의 옛 줄만 지운다(`review._drop_legacy_rows`).
- 이 프로젝트의 게이트는 `/review`(= `scripts/review.py`)다. Claude Code 내장 `/code-review`는 REVIEW.md를 읽지 않고(CLAUDE.md만 따른다) 리뷰 결과도 남기지 않으므로, 추가로 한 번 더 보는 용도로만 쓴다.
- 커밋에는 리뷰를 걸지 않는다. 커밋마다 리뷰하면 가장 느려지고, push 전 리뷰와 겹친다.
- 로컬 게이트는 **실수로 리뷰를 건너뛰는 것**만 막는다(dangerous-cmd-guard가 AI 세션의 `--no-verify`, `HARNESS_SKIP_GIT_REVIEW=`, `core.hooksPath` 바꾸기를 막는다). 의도적 우회는 막지 않는다. 이 게이트와, 뒤에서 다시 판정하는 훅(tdd-guard, stop-verify)은 일찍 알리는 장치라 드문 설정·철자까지 막으려고 코드를 보태지 않는다(CLAUDE.md `## 함정`). GitHub 상태 체크 `AI Review`는 표시용이다(merge를 막지 않는다).
- 설치: 저장소를 받으면 `scripts/install_git_hooks.sh`를 한 번 실행한다(`core.hooksPath=.githooks`).
- Claude가 push할 때는 `run_in_background`로 실행한다. pre-push 리뷰가 Bash timeout보다 길 수 있다.
- 리뷰어(codex·claude)는 이 Mac의 로그인(OAuth)으로 돈다. API 키나 GitHub Actions가 필요 없다. PR 단계도 리뷰를 다시 돌리지 않는다(기록이 없는 커밋만 지금 리뷰).
- merge를 막으려면(선택) GitHub 저장소 Settings → Branches → main 규칙 → "Require status checks to pass"에서 `AI Review`를 고른다. 이 체크는 `pr_review.py`를 한 번 실행한 뒤부터 목록에 나타난다.
- `harness.config.json`의 `github.reviewers`(medium), `seniors`(high·critical), `notify`(critical 알림)는 사람 리뷰어의 GitHub 아이디다. 혼자 개발하면 비워 둔다(비어 있으면 아무것도 하지 않는다).

## 알려진 한계

2026-12-03에 리뷰가 차단 지적으로 냈고, 사람이 읽고 그대로 두기로 한 것이다. 같은 지적이 다시 나오면 이 목록을 먼저 본다. 고치려면 아래에 적은 만큼의 일이 든다.

- `dangerous-cmd-guard`는 따옴표를 해석하지 않고 명령을 `; & |`에서 끊는다. 그래서 따옴표 안 경로에 `&`나 `#`이 있을 때 두 가지가 어긋난다. `#` 뒤를 주석으로 보아 그 뒤의 `core.hooksPath` 변경을 놓칠 수 있고, `&`에서 호출이 끊기면 `git log --grep` 검색어 속의 `-c core.hooksPath=`를 옵션으로 보아 막을 수 있다. 고치려면 셸 낱말을 끝까지 읽어 호출을 나누도록 가드의 바탕을 바꿔야 한다.
- `dangerous-cmd-guard`는 `; & |`에서 끊은 한 덩어리 안에 `git config` 호출이 여럿 있어도 하나로 본다(문자열 안의 `$(git config …) … $(git config …)`). 그래서 `core.hooksPath`를 두 번 읽고 그 사이에 `set`·`unset`이라는 낱말이 있으면 읽기를 막는다: `echo "$(git config --local core.hooksPath) is set locally, $(git config --global core.hooksPath) globally"`. 위험한 명령을 놓치는 쪽이 아니라 읽기를 막는 쪽이고, `--get`을 붙여 읽거나 따로 읽으면 통과한다. 괄호·`$( )`·백틱으로 감싼 `core.hooksPath` 해제를 막도록 고치면서 생겼고, 고치려면 `changes_hooks_path`가 호출을 하나씩 나눠 판정하도록 고쳐 써야 한다.
- 옛 버전 코드(통과 기록 파일 `.git/harness-review/passed`를 믿는 버전)가 다른 worktree에서 함께 도는 동안의 틈. 새 코드는 결과를 보관하기 전에 그 커밋의 옛 줄을 지우지만, 지운 뒤 결과를 쓰기 전에 잠금이 풀리고, 막힌 변경의 patch-id를 옛 막힌 목록에 적지 않으며, 옛 파일을 읽지 못해도 넘어간다. 옛 코드와 새 코드가 같은 커밋(또는 그것을 rebase한 커밋)을 같은 때에 다룰 때만 생기고, 모든 worktree가 새 코드를 받으면 없어진다. 프레임워크를 받은 저장소에서는 돌고 있던 `--watch`를 다시 띄우고, 그 전에 만든 phase worktree는 새 코드를 merge한 뒤 push한다.
