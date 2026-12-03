# 프로젝트: {프로젝트명}

## 기술 스택
- {프레임워크 (예: Next.js 15)}
- {언어 (예: TypeScript strict mode)}
- {스타일링 (예: Tailwind CSS)}

## 함정
이 저장소에서 틀리기 쉬운 것만 적는다. 코드나 폴더 구조를 보면 알 수 있는 내용은 적지 않는다. 형식: `- 규칙. 이유: 어기면 무엇이 깨지는지. 강제: <훅·테스트 경로 | 없음>`
- {예: API 로직은 app/api/ 라우트 핸들러에만 둔다. 이유: 미들웨어 인증이 그 경로에만 걸린다}
- {예: 클라이언트 컴포넌트에서 외부 API를 직접 부르지 않는다. 이유: API 키가 번들에 노출된다}
- 뒤에서 다시 판정하는 훅(`tdd-guard`, `stop-verify`)과 로컬 리뷰 게이트(`scripts/git_review_gate.py`)는 흔한 실수를 일찍 알리는 장치로 둔다. 드문 설정·철자나 의도적 우회까지 막으려고 코드를 보태지 않고, 판정은 테스트·AC·리뷰에 맡긴다. `dangerous-cmd-guard`는 다르다. 놓친 명령은 바로 실행되므로 막을 명령의 흔한 변형은 뜻으로 판정한다. 이유: 보탤 때마다 리뷰가 그 코드에서 새 구멍을 찾아 수렴하지 않았고(2026-10 리뷰 게이트, 2026-12 통과 기록·Rust 훅), 쓰지 않는 방어 코드가 훅의 대부분이 됐다. 강제: `REVIEW.md`의 "지적하지 말 것"

## 개발 프로세스
- 새 기능은 테스트부터 작성하고, 그 테스트를 통과하는 구현을 쓴다. 이유: tdd-guard 훅이 테스트 없는 구현 파일 편집을 막고(JS/TS·Python·Rust. 그 밖의 언어는 리뷰가 본다), 리뷰는 테스트 누락을 P1으로 본다.
- 커밋 메시지는 conventional commits 형식을 따를 것 (feat:, fix:, docs:, refactor:)
- 다른 프로그램의 기능을 참고하거나 가져오려면 PRD·plan을 쓰기 전에 `feature-import` 스킬을 따른다(rea 분석 → `docs/research/`). 이유: 짐작으로 만든 기능은 AC를 통과해도 원본과 다르게 동작한다.
- research 대상의 코드·문자열은 복사하지 않고 행동만 다시 구현한다. 이유: 라이선스 위반이고, 남의 구조는 ARCHITECTURE와 맞지 않는다.
- Rust는 이득이 있는 곳에만 쓰고 전부 Rust로 만들지 않는다. 어디에 쓸지는 `/harness` I절 기준으로 정해 `docs/ADR.md`에 남기고, 느린 곳이 측정되면 수치와 함께 Rust로 바꾸자고 제안한다. 이유: 기다리는 시간이 대부분인 코드는 언어를 바꿔도 빨라지지 않고, 언어가 늘면 빌드·리뷰 비용이 늘어난다.
- 서로의 결과가 필요 없는 일(파일 읽기·검색·조사·리뷰, 겹치는 파일이 없는 독립 phase)은 한 번에 함께 띄운다. 도구·Agent 호출은 한 메시지에 여러 개 넣고, phase는 `python3 scripts/run_phases.py --watch`로 돌린다. 이유: 순서대로 하면 기다리는 시간만 늘고 결과는 같다.
- 코드를 쓴 에이전트는 자기 코드를 승인하지 않는다. 리뷰는 `python3 scripts/review.py`가 맡는다(작은 변경은 리뷰어 1명, 크거나 민감하면 Claude+Codex 교차).

## 문서 지도
- 항상 로드(아래 import): ARCHITECTURE(구조·공유 컨벤션)
- 설계할 때만: `docs/LESSONS.md`(실수→규칙. 키가 맞는 줄은 worker·리뷰어에게 자동 전달), `docs/PRD.md`(무엇을·왜), `docs/research/`(다른 프로그램에서 가져올 기능의 행동 명세), `docs/PROGRESS.md`(이미 끝난 작업 — 다시 만들지 말 것), `docs/ADR.md`(기술 결정 로그 — 스택·라이브러리를 정하거나 바꿀 때)
- UI step에서만: `docs/UI_GUIDE.md`
- 리뷰어만: `REVIEW.md` / 모델·effort 선택 기록·병렬 설정: `harness.config.json`(오케스트레이터가 artificialanalysis.ai를 보고 갱신, `/harness` F절)
- 워크플로우: `/harness`(`.claude/skills/harness/` — SKILL.md가 지도와 A–C절, 같은 폴더의 파일이 D–I절)

## 기록 규칙
- 실수를 고쳤으면(재시도 끝 성공, 리뷰 P0/P1 수정, 사용자 지적) 원인→규칙 한 줄(300자 이하, 1줄 1규칙)을 `docs/LESSONS.md`에 추가한다. 같은 규칙이 있으면 새 줄을 붙이지 말고 그 줄을 고친다. 50줄을 넘으면 합치거나 `## 함정`으로 옮긴다(리캡이 알려 준다).
- 줄 끝에 `[키: 관련 경로 앞부분이나 단어, …]`를 단다. execute.py·review.py가 키로 관련 줄을 worker·리뷰어 프롬프트에 자동으로 붙인다. 이유: 키가 없으면 그 규칙은 아무에게도 전달되지 않는다.
- 같은 실수가 2번 기록되면 먼저 테스트·훅·검사 스크립트로 막을 수 있는지 보고, 막았으면 LESSONS에서 지운다. 막을 수 없는 판단 규칙만 `## 함정`으로 옮긴다(이유 포함). 이유: 글로 된 규칙은 안 읽으면 아무것도 막지 못한다.
- `docs/PROGRESS.md`는 `scripts/execute.py`가 자동 기록한다. 손으로 고치지 않는다.

## 명령어
npm run dev      # 개발 서버
npm run build    # 프로덕션 빌드
npm run lint     # ESLint
npm run test     # 테스트
python3 scripts/execute.py <phase>   # phase 실행 (+ 교차 리뷰 게이트)
python3 scripts/run_phases.py --watch  # phase를 worktree로 함께 돌리고, 리뷰를 통과한 것을 merge하며 끝까지 진행 (--dry-run: 계획만)
python3 scripts/review.py --base main  # 리뷰만 실행
python3 scripts/pr_review.py --pr <번호>  # PR에 push 리뷰 결과 붙이기(라벨·코멘트·AI Review 체크)
scripts/install_git_hooks.sh           # git pre-push 리뷰 훅 설치 (클론 후 1회)
python3 -m pytest scripts              # 하네스 스크립트·훅 테스트 (scripts/나 .claude/settings.json을 고쳤을 때)

@docs/ARCHITECTURE.md
