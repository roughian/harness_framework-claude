`/harness`의 D 절이다. 전체 지도와 오케스트레이터 원칙은 같은 폴더의 `SKILL.md`에 있다.

# D. 파일 생성

사용자가 승인하면 아래 파일들을 생성한다.

## D-1. `phases/index.json` (전체 현황)

여러 task를 관리하는 top-level 인덱스. 이미 존재하면 `phases` 배열에 새 항목을 추가한다.

```json
{
  "phases": [
    {
      "dir": "0-mvp",
      "status": "pending"
    }
  ]
}
```

- `dir`: task 디렉토리명.
- `status`: `"pending"` | `"completed"` | `"error"` | `"blocked"`. execute.py가 실행 중 자동으로 업데이트한다.
- `depends_on`(선택): 먼저 끝나야 하는 phase `dir` 목록. 그 phase가 이 폴더의 브랜치에서 completed(merge됨)가 되어야 `run_phases.py`가 시작한다. 없으면 독립 phase다. 산출물이 실제로 필요한 phase와, 같은 파일을 고치는 phase만 적는다(적은 만큼 함께 돌지 못한다).
- 타임스탬프(`completed_at`, `failed_at`, `blocked_at`)는 execute.py가 상태 변경 시 자동 기록한다. 생성 시 넣지 않는다.

## D-2. `phases/{task-name}/index.json` (task 상세)

```json
{
  "project": "<프로젝트명>",
  "phase": "<task-name>",
  "steps": [
    { "step": 0, "name": "project-setup", "status": "pending" },
    { "step": 1, "name": "core-types", "status": "pending" },
    { "step": 2, "name": "api-layer", "status": "pending",
      "ac": "npm test -- tests/ac/api-layer", "ac_files": ["tests/ac/api-layer.test.ts"] }
  ]
}
```

필드 규칙:

- `project`: 프로젝트명 (CLAUDE.md 참조).
- `phase`: task 이름. 디렉토리명과 일치시킨다.
- `steps[].step`: 0부터 시작하는 순번.
- `steps[].name`: kebab-case slug.
- `steps[].status`: 초기값은 모두 `"pending"`.
- `steps[].ac`, `steps[].ac_files`: 고정 AC(C절 9번). 선택 항목이다. `ac_files`는 phase 실행 전에 커밋되어 있어야 한다(phase 첫 실행 때 기록한 `ac_base` 커밋과 비교한다. 없으면 step을 blocked로 둔다). AC 커맨드도 그 커밋의 것으로 판정한다. 실행 도중에 index.json의 `ac`를 고쳐도 판정은 바뀌지 않는다(나중에 더한 AC는 쓰인다). 이미 시작한 phase의 `ac`를 바꾸려면 고친 index.json을 커밋한 뒤 시작 기록을 지운다(index.json의 `ac_base`와 git 폴더의 `harness-ac-base-<phase>` — 멈출 때 나오는 안내에 경로가 있다). 이유: worker와 리뷰 수정 세션이 자기를 판정할 명령을 고칠 수 없어야 한다.
- `harness.config.json`의 `fixed_ac_paths`: 오케스트레이터가 쓴 인수 테스트를 모아 두는 폴더·파일(저장소 기준, 기본 `tests/ac/`). `ac_files`에 적지 않은 파일도 이 아래에 있으면 고정 AC로 다룬다. 이유: AC 커맨드는 목록에 없는 파일의 테스트도 돌린다. 프로젝트의 인수 테스트 폴더가 다르면 이 값을 고친다.
- `steps[].effort`(선택): 이 step의 첫 시도 effort(`low`·`medium`·`high`·`xhigh`·`max`). 적지 않으면 `roles.worker.effort`다. 정해진 패턴을 옮기는 기계적인 step은 낮게, 숨은 경계 사례가 많은 step은 높게 둔다(F절 effort 규칙). 재시도는 사다리에서 이 값보다 높은 칸만 오른다.
- `steps[].ac_red_before`: 작업 전에 `ac`가 실패했는지. execute.py가 worker를 부르기 전에 `ac`를 한 번 돌려 기록한다. 생성 시 넣지 않는다.
- `steps[].usage`: `{attempts, cost_usd, turns, duration_sec, model, effort, limit_wait_sec}`. worker 시도마다 execute.py가 더한다(비용은 claude가 목록가로 계산한 추정값, model·effort는 마지막 시도의 것, `limit_wait_sec`는 사용량 한도에서 기다린 시간으로 기다렸을 때만 있다). 생성 시 넣지 않는다.
- `limit_wait_sec`: 이 phase가 사용량 한도에서 기다린 시간의 합(step과 리뷰 수정 세션). 기다렸을 때만 있다. 생성 시 넣지 않는다.
- `review`: `{risk_score, risk_level, blocking, rounds, cost_usd}`. 리뷰 게이트가 끝나면 execute.py가 기록한다(`cost_usd`는 claude 리뷰어의 합, 있을 때만). 생성 시 넣지 않는다.
- `review_cost_usd`: 리뷰 게이트가 도는 동안의 누적 리뷰 비용. 리뷰가 한 번 돌 때마다 execute.py가 바로 쓰고(결과를 내지 못한 리뷰어가 쓴 비용도 더한다), 차단 뒤 재실행은 이 값에서 이어 센다. 생성 시 넣지 않는다.

상태 전이와 자동 기록 필드:

| 전이 | 기록되는 필드 | 기록 주체 |
|------|-------------|----------|
| → `completed` | `completed_at`, `summary` | Claude 세션 (summary), execute.py (timestamp) |
| → `error` | `failed_at`, `error_message` | Claude 세션 (message), execute.py (timestamp) |
| → `blocked` | `blocked_at`, `blocked_reason` | Claude 세션 (reason), execute.py (timestamp) |

`summary`는 step 완료 시 산출물을 한 줄로 요약한 것으로, execute.py가 다음 step 프롬프트에 컨텍스트로 누적 전달한다. 따라서 다음 step에 유용한 정보(생성된 파일, 핵심 결정 등)를 담아야 한다.

`created_at`은 execute.py가 최초 실행 시 task 레벨에 한 번만 기록한다. step 레벨의 `started_at`도 execute.py가 각 step 시작 시 자동 기록한다. 생성 시 넣지 않는다.

## D-3. `phases/{task-name}/step{N}.md` (각 step마다 1개)

```markdown
# Step {N}: {이름}

## 읽어야 할 파일

먼저 아래 파일들을 읽어라. ARCHITECTURE는 CLAUDE.md로 이미 로드되어 있으니 다시 적지 않는다.

- {이전 step에서 생성/수정된 파일 경로}
- {UI step이면 `/docs/UI_GUIDE.md`}
- {기술 스택·라이브러리를 정하거나 바꾸는 step이면 `/docs/ADR.md`}

이전 step에서 만들어진 코드를 꼼꼼히 읽고, 설계 의도를 이해한 뒤 작업하라.

## 작업

{구체적인 구현 지시. 파일 경로, 클래스/함수 시그니처, 로직 설명을 포함.
코드 스니펫은 인터페이스/시그니처 수준만 제시하고, 구현체는 에이전트에게 맡겨라.
단, 설계 의도에서 벗어나면 안 되는 핵심 규칙은 명확히 박아넣어라.}

## Acceptance Criteria

```bash
npm run build   # 컴파일 에러 없음
npm test        # 테스트 통과
```

## 검증 절차

1. 위 AC 커맨드를 실행한다.
2. 아키텍처 체크리스트를 확인한다:
   - ARCHITECTURE.md 디렉토리 구조를 따르는가?
   - ADR 기술 스택을 벗어나지 않았는가?
   - CLAUDE.md "함정"에 적힌 실수를 반복하지 않았는가?
3. 결과에 따라 `phases/{task-name}/index.json`의 해당 step을 업데이트한다:
   - 성공 → `"status": "completed"`, `"summary": "산출물 한 줄 요약"`
   - 수정 3회 시도 후에도 실패 → `"status": "error"`, `"error_message": "구체적 에러 내용"`
   - 사용자 개입 필요 (API 키, 외부 인증, 수동 설정 등) → `"status": "blocked"`, `"blocked_reason": "구체적 사유"` 후 즉시 중단

## 금지사항

- {이 step에서 하지 말아야 할 것. "X를 하지 마라. 이유: Y" 형식}
- 기존 테스트를 깨뜨리지 마라
```

## D-4. 커밋

만든 `phases/` 파일을 고정 AC 테스트와 함께 커밋한다. 이유: `run_phases.py`는 커밋된 내용으로 worktree를 만든다. 커밋하지 않은 phase는 띄우지 않고 오류로 끝난다.
