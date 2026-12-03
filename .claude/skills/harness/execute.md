`/harness`의 E 절이다. 전체 지도와 오케스트레이터 원칙은 같은 폴더의 `SKILL.md`에 있다.

# E. 실행

실행 전에 F절의 "모델·effort 선택"을 확인한다(선택이 없거나 7일이 지났으면 먼저 고른다).

```bash
python3 scripts/execute.py {task-name}              # 순차 실행 + 리뷰 게이트
python3 scripts/execute.py {task-name} --push        # 실행 후 push (risk high 이상이면 생략)
python3 scripts/execute.py {task-name} --no-review   # 리뷰 게이트 생략
```

평소에는 `python3 scripts/run_phases.py --watch`로 돌린다(F절 6번). 시작할 수 있는 phase를 함께 띄우고, 리뷰를 통과한 phase를 merge한 뒤 다음 묶음을 띄우며, 끝나면 결과를 모아 알린다. 위의 `execute.py`는 그 안에서 phase마다 도는 실행기다. 멈춘 phase를 그 worktree에서 다시 돌리거나, worktree 없이 이 폴더에서 phase 하나를 돌릴 때 직접 쓴다.

execute.py가 자동으로 처리하는 것:

- `feat-{task-name}` 브랜치 생성/checkout. 실행 직전 브랜치를 리뷰 base로 기억한다.
- 모델 — step은 `harness.config.json`의 `worker` 선택(model·effort·timeout)으로 실행한다. 헤더에 모델·effort·권한 모드와 선택 일자를 보여 주고, 오래됐으면 경고한다.
- 재시도 사다리 — 첫 시도는 `roles.worker`의 effort(step에 `effort`가 있으면 그 값)로 돌고, 실패한 재시도만 `roles.worker.escalation`에서 지금보다 높은 칸을 하나씩 오른다(기본 `high` → `xhigh` → `max`). 시간 초과로 끝난 시도는 올리지 않고 같은 단계로 이어서 한다. 이유: 결과를 자동으로 확인할 수 있으면(고정 AC) 처음부터 높게 돌리는 것보다, 낮게 돌리고 실패한 것만 올려 다시 돌리는 편이 싸다.
- 권한 — worker는 `roles.worker.permission_mode`로 돈다(기본 `auto`: 도구 호출마다 분류기가 본다). `bypassPermissions`는 컨테이너·VM처럼 격리된 곳에서만 쓴다. 거부된 호출이 있으면 다음 시도의 프롬프트와 `error_message`에 남는다. worker에는 프로젝트 `.mcp.json`의 MCP 서버만 붙는다(사용자 개인 MCP는 붙지 않는다).
- 컨텍스트 — 규칙 문서는 CLAUDE.md import로 claude가 직접 로드한다. 프롬프트에는 이전 step summary와 작업 규칙만 넣는다.
- 자가 교정 — 실패나 타임아웃 시 최대 3회 재시도하며, 이전 에러를 프롬프트에 피드백한다. 시간 초과로 끊긴 시도 뒤의 재시도에는 끊겼다는 사실과, 남은 변경에서 이어서 하라는 지시를 준다.
- 끝내는 기준 — 프롬프트에 제한 시간(`timeouts_sec.step`)과 "AC가 통과하면 바로 status를 기록하고 끝낸다"를 적어 준다. 이유: 끝내는 기준이 없으면 세션이 일을 마치고도 제한 시간까지 다듬다가 끊긴다.
- 고정 AC — step에 `ac`가 있으면 worker가 completed라고 해도 AC를 직접 돌려 실패하면 재시도로 돌린다. 반대로 worker가 시간 초과로 status를 못 바꿨어도 AC가 통과하면 완료로 처리하고 커밋한다(체크포인트). 체크포인트는 작업 전에 AC가 실패하던 step에만 쓴다. 처음부터 통과하는 AC는 worker가 아무것도 하지 않아도 통과하기 때문이다.
- 사용량 한도 — worker가 한도에 걸리면 재시도 횟수를 쓰지 않고 5분부터 두 배씩(최대 30분 간격) 기다린 뒤 같은 시도를 다시 한다. 합계가 `timeouts_sec.limit_wait`(기본 6시간)을 넘으면 step을 blocked로 둔다. 기다린 시간은 `limit_wait_sec`에 남는다(함께 돌리는 phase 수를 정하는 근거, F절 5번).
- 2단계 커밋 — 코드 변경(`feat`)과 메타데이터(`chore`)를 분리 커밋한다.
- 사용량 — 시도마다 claude가 알려 준 비용(목록가 추정)·턴·시간을 `steps[].usage`에 더하고, 리뷰 비용은 `review.cost_usd`에 남긴다. phase가 끝나면 PROGRESS에 합계가 들어간다. effort·모델·사다리를 바꿀지는 이 기록과 재시도 횟수를 보고 정한다(F절 effort 규칙).
- **리뷰 게이트** — 모든 step이 끝나면 `scripts/review.py`로 리뷰한다(병렬 subprocess). 결과는 `phases/{task-name}/review.json`에 남는다.
  - 리뷰어는 리뷰 대상이 아니라 기준 커밋(base)의 REVIEW.md로 판정한다(G절).
  - 첫 리뷰: 변경이 작고(`review.single_reviewer_max_lines`, 기본 100줄) 민감 경로(`review.full_review_paths`)가 아니면 리뷰어 1명, 아니면 Claude+Codex 교차.
  - P0/P1이 있으면 worker가 수정(`fix(...)` 커밋)하고 **검증 리뷰**를 한다. 이전 차단 지적과 그 뒤의 수정 diff만 보고, 지적했던 리뷰어만 다시 돈다. 최대 2번이다.
  - 수정 세션의 커밋도 step과 같은 기준을 지난다: 세션이 고정 AC 경로(모든 step의 `ac_files`와 `harness.config.json`의 `fixed_ac_paths`)에서 바꾼 것을 커밋 전에 되돌리고, 그 뒤에 모든 step의 `ac`를 다시 돌린다. AC가 실패하거나 세션이 그 경로에 새 파일을 만들었으면 phase를 blocked로 둔다(수정은 커밋해 두고 새 파일은 커밋에서 뺀다). 이유: 리뷰어는 읽기 전용이라 AC를 돌리지 못한다. 이 확인이 없으면 수정이 AC를 느슨하게 고치거나 깨뜨린 채 검증 리뷰만 통과해 `--watch`가 합친다.
  - 되돌리는 것은 그 세션이 바꾼 것뿐이다. 세션을 돌리기 전에 고정 AC 경로에 커밋되지 않은 변경이 있으면 세션을 돌리지 않고 멈춘다(사람이 고치던 것과 섞이면 가릴 수 없다).
  - 세션이 사용량 한도로 끊겨도 그 세션이 고정 AC에서 바꾼 것은 되돌린다(세션이 스스로 커밋한 것도). 세션 도중에 execute.py가 죽어 되돌리지 못했으면, 재실행이 세션을 시작한 커밋(`.git` 폴더의 `harness-fix-session-<phase>` 파일)과 견줘 고정 AC가 달라졌을 때 멈춘다.
  - 그래도 남으면 phase를 blocked로 두고 종료한다(exit 2). 재실행하면 전체를 다시 보지 않고 남은 지적만 검증한다. 재실행은 고정 AC부터 다시 본다(막힌 사이에 사람이 고친 것도 같은 기준을 지난다). 이때는 아무것도 되돌리지 않는다: 고정 AC 경로에 커밋되지 않은 변경이 있으면 그대로 둔 채 멈춰서 알린다.
  - 리뷰에서 막힌 phase를 다시 실행하기 전에 그 작업 폴더를 깨끗하게 만든다. 순서: (1) 고정 AC가 남긴 산출물이 `git status`에 보이면 먼저 `.gitignore`에 넣는다(이미 추적 중이면 `git rm --cached`). (2) 고친 것과, execute.py가 막히면서 고쳐 둔 `index.json`·`review.json`을 커밋한다. 이유: 커밋되지 않은 변경이 남은 채 재실행하면 검증 리뷰가 "커밋되지 않은 변경을 본 리뷰"가 되어 통과로 남지 않고, 안내에 따라 전체 리뷰를 한 번 더 해야 한다. 산출물을 무시하지 않고 커밋하면 다음 AC 실행이 그 파일을 고쳐 같은 일이 되풀이된다. execute.py가 재실행 때 대신 커밋하게 하는 방식은 리뷰에서 막혔다(2026-12-03, LESSONS).
  - 통과한 커밋의 리뷰 결과는 `.git/harness-review/results/<커밋>.json`에 남아 pre-push와 `--watch`의 merge가 다시 리뷰하지 않는다(worktree들이 함께 쓴다). 커밋된 내용만 본 리뷰만 통과로 친다(G절 "통과 판정").
- **진행 기록** — completed, blocked, error로 끝날 때마다 `docs/PROGRESS.md`에 결과를 append하고 커밋한다.
- execute.py의 push는 pre-push 리뷰를 건너뛴다(`HARNESS_SKIP_GIT_REVIEW=1`). 위 리뷰 게이트가 같은 일을 하기 때문이다.

에러 복구:

- **step error**: `phases/{task-name}/index.json`에서 해당 step의 `status`를 `"pending"`으로 바꾸고 `error_message`를 삭제한 뒤 재실행한다.
- **step blocked**: `blocked_reason`의 사유를 해결한 뒤, `status`를 `"pending"`으로 바꾸고 `blocked_reason`을 삭제한 뒤 재실행한다.
- **리뷰 수정 뒤 고정 AC 때문에 blocked**: 수정이 틀렸으면 그 브랜치에서 고쳐 커밋하고 재실행한다. AC가 틀렸으면(지적이 AC 자체를 고치라는 것) 오케스트레이터가 AC를 고쳐 커밋한 뒤 재실행한다. worker나 수정 세션이 고친 AC는 받아들이지 않는다. 고정 AC를 바꾼 phase는 `--watch`가 합치지 않으니, 끝나면 바뀐 AC를 확인하고 직접 merge한다.
- **끝까지 돌지 못한 수정 세션 뒤로 고정 AC가 달라져 blocked**: 사유에 적힌 파일을 `git diff`로 확인한다. 수정 세션이 바꾼 것이면 되돌려 커밋하고 재실행한다. 오케스트레이터가 고친 것이면 사유에 적힌 `harness-fix-session-<phase>` 파일을 지우고 재실행한다.
- **리뷰 blocked** (task 레벨 `blocked_reason`이 `review:`로 시작): `review.json`의 P0/P1을 직접 고치거나, 고치지 않기로 정했으면 그 사유를 사람이 기록한다. 그 작업 폴더의 변경을 모두 커밋한 뒤 재실행한다(위 리뷰 게이트의 재실행 줄). 재실행은 남은 지적만 검증한다.
