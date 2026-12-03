`/harness`의 F 절이다. 전체 지도와 오케스트레이터 원칙은 같은 폴더의 `SKILL.md`에 있다.

# F. 오케스트레이션과 병렬 작업

**오케스트레이터는 사용자가 처음 명령을 내린 이 세션이다.** harness는 오케스트레이터 모델을 정하지 않는다.
worker·reviewer 모델도 고정하지 않는다. 오케스트레이터가 실행할 때 고른다. 위임·보고·멈춤의 원칙은 `SKILL.md`의 "오케스트레이터 원칙"에 있다.

herdr 화면 배치 (herdr 안일 때):
- 작업을 시작하면 먼저 `python3 scripts/herdr_layout.py setup`을 실행한다. 이 세션 pane 이름이 "오케스트레이션"이 되고, 오른쪽에 "리캡" pane이 열린다.
  - **탭1에는 오케스트레이션과 리캡만 둔다.** 사람이 보는 곳이다.
  - 리캡은 5초마다 갱신한다. 맨 위 "지금 무슨 일이 일어나고 있나요" 절은 고등학생도 읽을 수 있는 문장으로 진행 단계, 검사 중인 AI 수와 경과 시간, 찾은 문제와 예시, 위험도 이유, 걸린 시간을 보여 준다(`scripts/recap_story.py`). 다른 git worktree에서 도는 phase도 `[브랜치]` 머리말을 붙여 같은 절에 보여 준다(`git worktree list`로 찾는다). 그 아래 "⚠ 사람이 정해야 해요" 칸에 입력을 기다리는 pane, 멈춘 phase, 남은 차단 지적, 실패한 검사관, LESSONS 정리 필요를 모은다. "자세히" 아래에는 작업 탭별 pane 상태, `phases/index.json` 현황, 최근 리뷰 결과를 보여 준다.
- 작업 pane(phase 실행, 병렬 worker)은 `herdr pane split`을 직접 쓰지 말고 `python3 scripts/herdr_layout.py split --cwd <경로> --label <이름>`으로 연다(새 pane_id 출력).
  - "작업 1", "작업 2" … 탭에 **탭당 최대 8개**(2행×4열 격자)로 들어간다. 다 차면 다음 탭을 만든다. 포커스는 옮기지 않는다.
  - `--label`은 리캡에 표시되므로 `phase:1-api`처럼 무엇을 하는지 적는다.

**오케스트레이터의 모델과 effort**는 사용자가 세션을 열 때 정한다. 그 시점의 최상위 모델과 가장 높은 effort로 여는 것이 이 하네스의 전제이고(2026-11 기준 Fable 5.2, `max`), 낮추라고 권하지 않는다. 이 역할에서는 그럴 만하다. 설계·AC·브리프·보고 판정에는 자동으로 확인해 줄 검사가 없고, 틀리면 뒤따르는 worker·리뷰 시간이 통째로 낭비되며, 최상위 모델 위로는 올라갈 모델이 없어 올릴 수 있는 것이 effort뿐이다. 값은 매 턴이 길어지는 것이고, 효과는 phase의 `review.rounds`와 step 재시도가 줄었는지로 잰다.

그 설정은 오케스트레이터에만 둔다. worker와 리뷰어는 `harness.config.json`의 모델·effort로 따로 뜨므로 세션 설정의 영향을 받지 않는다. 세션 안 에이전트는 아래와 같이 물려받지 않게 해 둔다.

- **implementer·reviewer는 정의 파일에 모델과 effort가 고정돼 있다**(`.claude/agents/`: implementer `sonnet`·`high`, reviewer `opus`·`high`). Agent 호출의 `model` 인자는 정의 파일보다 먼저 적용되니, 다른 등급이 필요할 때만 준다.
- **내장 에이전트는 Agent 호출에 `model`을 적는다**(아래 4번의 배정표). `Explore`·`general-purpose`는 생략하면 이 세션의 모델을 따라가고, 모델이 같으면 effort도 물려받는다. 다른 모델을 주면 그 모델의 기본 effort로 돈다. 판단을 맡기는 `Plan`만 생략해 물려받게 한다. fork는 모델과 effort를 바꿀 수 없으니 가벼운 일은 fork 대신 모델을 정한 에이전트에 맡긴다.
- **환경 변수로 고정하지 않는다.** `max`는 설정 파일에 저장되지 않는다(`effortLevel`은 `xhigh`까지). 세션마다 `/effort max`나 `claude --effort max`로 고른다. `CLAUDE_CODE_EFFORT_LEVEL=max`를 셸에 걸면 implementer·reviewer까지 `max`로 돈다(아래 effort 규칙의 마지막 줄).
- **턴이 느린 것이 문제면 effort를 내리지 않고 fast mode를 본다**(`/fast`, Fable 5.2·Opus 5.5). 같은 모델이라 품질은 같고 출력이 최대 2.5배 빨라진다. 토큰 값이 2배이고 구독 한도가 아니라 사용량 크레딧으로 청구되므로 켤지는 사용자가 정한다. 켜고 끌 때마다 대화 전체를 캐시 없이 다시 읽으니 세션을 열 때 정한다. 기본으로 켜 두라고 권하지 않는다. 이유: 켠 동안의 사용량은 구독 한도가 남아 있어도 전부 사용량 크레딧에서 나가는데(code.claude.com/docs/en/fast-mode), 과거 세 프로젝트에서 오케스트레이터가 답을 만든 시간은 프로젝트당 1.5~7.6시간이었고 같은 기간 phase는 13~138시간 돌았다(2026-11-24 측정). 줄일 수 있는 것은 앞의 시간의 60%까지다. 기다리는 시간은 phase를 함께 돌리는 쪽(아래 병렬 규칙)에서 먼저 줄인다.

모델·effort 선택:

1. `harness.config.json`의 `selection.selected_at`이 비었거나 7일이 지났으면, https://artificialanalysis.ai/models 를 WebFetch로 확인한다.
2. 아래 기준으로 고른다.

   | 역할 | 후보 | 모델 기준 | effort |
   |---|---|---|---|
   | worker | `claude` CLI로 돌릴 수 있는 Anthropic 모델 | Intelligence Index 상위권 중 출력 속도·비용이 좋은 것. 순차 step이 많기 때문. 범위와 검사가 정해진 구현은 Sonnet급으로 충분하다 | `high`에서 시작. 실패한 재시도만 `escalation`으로 올린다(기본 `xhigh` → `max`) |
   | reviewer `claude` | Anthropic 모델 | Index 최상위. **worker와 다른 모델**로 고른다. 작성자의 약점을 보완하기 위해서다 | `high` |
   | reviewer `codex` | `codex` CLI로 돌릴 수 있는 OpenAI 모델 | Index 최상위. model id가 불확실하면 비워서 codex 기본값을 쓴다 | codex의 단계 이름을 따른다(아래 effort 규칙의 범위 밖) |
   | 세션 안 에이전트 | implementer·reviewer는 정의 파일의 `model`(별칭), 내장 에이전트는 Agent tool의 `model` 인자(`haiku`·`sonnet`·`opus`·`fable`) | 아래 배정표의 등급. implementer는 worker와 같은 등급, reviewer는 claude 리뷰어와 같은 등급으로 둔다 | frontmatter의 `effort`(implementer·reviewer는 `high`). 없으면 위 "오케스트레이터의 모델과 effort"의 규칙 |

3. `roles.*.model`, `selection.selected_at`(YYYY-MM-DD), `selection.rationale`(점수·속도·비용 한 줄)을 갱신하고, 고른 결과를 사용자에게 알린다.
   - model이 빈 값이면 CLI 기본 모델을, effort가 빈 값이면 모델 기본값을 쓴다.
   - worker나 claude 리뷰어를 다른 등급으로 바꾸면(예: sonnet → opus) `.claude/agents/implementer.md`·`reviewer.md`의 `model` 별칭도 맞춘다. 어긋나면 `scripts/test_config.py`가 실패한다.
   - worker·reviewer 역할에 Fable을 넣으려면 사용자에게 먼저 묻는다. 이유: `claude -p`에서는 Fable 요청이 사용량 크레딧으로 넘어갈 때 묻지 않고 청구된다.

effort 규칙:

- worker·리뷰어·세션 안 에이전트는 처음부터 `max`로 두지 않는다(오케스트레이터는 위 "오케스트레이터의 모델과 effort"). 사람 없이 도는 세션은 `high`가 기본이다. 이유: `high`를 넘으면 한 단계가 한 등급 위 모델만큼 비싸지고 느려지는데, 접근이 틀린 실패는 effort로 고쳐지지 않는다.
- `high`로 모자라면 이 순서로 올린다: (1) 스스로 확인할 검사를 준다(고정 AC, C절 9번) (2) effort를 한 단계 올린다 (3) 그래도 모자라면 한 등급 위 모델을 더 낮은 effort로 써 본다.
- worker는 이 순서를 재시도 사다리로 한다. `roles.worker.escalation`의 각 칸은 `{"effort": …}`나 `{"model": …, "effort": …}`이고, 실패한 재시도마다 한 칸씩 오른다(E절). 모델을 올리는 칸을 넣을 때는 claude 리뷰어와 같은 모델이 되지 않게 한다(작성자와 리뷰어가 같아진다).
- step마다 달리할 수 있다(`steps[].effort`, D-2). 이름 바꾸기나 정해진 패턴을 여러 파일에 옮기는 기계적인 step은 `low`·`medium`, 범위와 검사가 분명한 보통 step은 기본값, 숨은 경계 사례가 많은 step(기존 코드의 버그 수정, 동시성, 보안)은 `high` 이상으로 둔다.
- 올릴지 내릴지는 느낌이 아니라 기록으로 정한다: `phases/<phase>/index.json`의 `steps[].usage`(시도 횟수·턴·비용), `review.cost_usd`, PROGRESS의 사용량 줄. 첫 시도에 거의 통과하면 기본 effort를 한 단계 내려 보고, 재시도가 잦으면 step을 더 작게 나누는 것부터 본다.
- `CLAUDE_CODE_EFFORT_LEVEL` 환경 변수는 `--effort`와 frontmatter보다 먼저 적용된다. 스크립트는 worker·리뷰어를 띄울 때 이 변수를 지우지만, 세션 안 에이전트에는 그대로 적용되니 셸에 걸어 두지 않는다.

느릴 때 볼 것(효과가 큰 순서):

1. **step이 제한 시간에 걸리는가** — `steps[].usage.duration_sec`가 `timeouts_sec.step`에 가깝거나, summary가 "worker가 마무리 전에 끝났지만 고정 AC 통과로…"인 step이 있으면 세션이 일을 마치고도 제한 시간까지 가고 있는 것이다. 그 step의 effort를 한 단계 내리거나 step을 나눈다.
2. **리뷰 수정 라운드가 잦은가** — index의 `review.rounds`. 한 번 붙을 때마다 수정 세션과 검증 리뷰가 더해진다. 같은 종류의 지적이 되풀이되면 그 규칙이 worker에게 전달되고 있는지 본다(LESSONS 줄의 키가 step 파일의 경로·낱말과 맞아야 한다). 테스트로 막을 수 있는 것은 고정 AC로 옮긴다.
3. **리뷰 한 번이 오래 걸리는가** — `review.json`의 `duration_sec`(리뷰어들이 함께 돈 시간)와 `usage.claude.duration_sec`. claude 쪽이 전체보다 훨씬 짧으면 느린 쪽은 codex다. 느린 쪽의 effort를 내려 줄어드는 시간은 다른 리뷰어의 시간까지다(둘이 함께 돈다). 리뷰는 `--watch`가 사람 없이 merge하기 전의 마지막 관문이니 시간만 보고 내리지 않는다. 같은 diff 몇 개를 두 단계로 돌려 찾은 지적을 비교하고, 놓치는 것이 없을 때 내린다(지금 값과 잰 숫자: `harness.config.json`의 `selection.effort_rationale`).
4. **phase 사이가 비거나, 독립 phase를 차례로 돌리고 있지 않은가** — `run_phases.py --watch`로 돌리면 한 묶음이 끝난 뒤 사람을 기다리지 않는다. `--dry-run`의 묶음이 한 줄로만 이어지면 `depends_on`을 다시 본다(아래 3번, 6번).
5. **사용량 한도에서 기다리는가** — phase `index.json`의 `limit_wait_sec`(PROGRESS의 "사용량 한도 대기"). 쌓이고 있으면 함께 돌리는 수를 줄이거나 effort를 내린다. 더 많이 함께 돌려도 한도에 먼저 닿을 뿐이다.
6. **세션 안 에이전트가 이 세션의 설정으로 돌고 있지 않은가** — 오케스트레이터가 최상위 모델·최고 effort라 매 턴이 긴 것은 정해진 값이니 그대로 둔다. Agent 호출에 `model`이 빠져 그 설정을 물려받은 에이전트가 없는지 `/tasks`로 본다(위 "오케스트레이터의 모델과 effort").

병렬화 판단 규칙 — 병렬이 이득인 일은 묻지 않고 병렬로 돌린다. 오케스트레이터는 작업을 나누기 전에 매번 이 순서로 판단한다:

1. **작업 목록을 만들고 의존성을 표시한다.** 각 작업이 건드릴 파일과 필요한 선행 산출물을 적는다.
2. **병렬 가능 = 겹치는 파일이 없고, 서로의 산출물이 필요 없는 작업.** 읽기 전용 작업(탐색·조사·리뷰)은 항상 병렬 가능하다.
3. **넓게 도는 모양으로 계획한다.** 여러 phase가 함께 쓰는 것(타입·인터페이스·공유 컨벤션)을 첫 phase에서 확정하고, 그 위에서 파일 경계로 나눈 phase들을 함께 돌린 뒤, 필요하면 마지막 phase에서 잇는다. `depends_on`에는 산출물이 실제로 필요한 phase만 적는다. 같은 파일을 고치는 phase끼리는 `depends_on`으로 순서를 준다(함께 돌리면 merge에서 충돌한다). phase 안의 step은 직렬로 둔다. 서로의 산출물에 의존하는 한 줄의 작업은 나눠도 빨라지지 않고, 결과를 맞추는 비용만 든다.
4. **병렬 가능한 작업은 한 번에 함께 띄운다**(Agent 호출은 한 메시지에 여러 개). 유형별 배정은 아래 표를 따른다. 모델은 위 "모델·effort 선택" 기준으로 정한다.

   | 작업 유형 | 배정 | 기본 모델 등급 | 실행 위치 |
   |---|---|---|---|
   | 코드베이스 탐색·파일 찾기 | `Explore` 에이전트(범위별로 여러 개) | `haiku` | 세션 안 |
   | 웹·문서 조사 | `general-purpose` 에이전트 | `sonnet` | 세션 안 |
   | 설계 대안 비교 | `Plan` 에이전트 | 이 세션의 모델(인자 생략) | 세션 안 |
   | 파일이 겹치지 않는 작은 구현 | `implementer` 에이전트(worktree 격리) | `sonnet`(정의 파일에 고정) | 세션 안 |
   | 독립 phase 전체 | `run_phases.py --watch`(phase마다 `execute.py`가 돈다) | `roles.worker` | 작업 탭 |
   | 구현 직후 1차 리뷰 | `reviewer` 에이전트 | `opus`(정의 파일에 고정) | 세션 안 |
   | 정식 리뷰 | `scripts/review.py` (작으면 1명, 크거나 민감하면 Claude+Codex) | `roles.reviewers` | 백그라운드 subprocess |
   | 막힌 문제·2차 진단 | `codex:codex-rescue` | codex 기본 | 세션 안 |
   | 같은 모양의 일 수십 개 이상(전 파일 감사, 대량 마이그레이션, 교차 검증 조사) | dynamic workflow(`Workflow` 도구, 저장은 `.claude/workflows/`) | 스크립트가 단계마다 지정 | 백그라운드 |

   - 작은 모델(`haiku`)은 결과를 쉽게 확인할 수 있는 조회·검색에만 쓴다. 작은 모델이 잘못 읽어 메인 세션이 엉뚱한 파일을 헤매면, 그 작업 유형은 한 등급 올린다.
   - `Explore`·`Plan`은 모델을 주지 않으면 이 세션의 모델을 따라간다(Fable 세션의 Explore는 Opus로 돈다). 탐색에는 `haiku`를 꼭 준다. 설계 비교는 판단이 필요한 일이라 이 세션의 모델에 둔다.
   - 등급은 시작점일 뿐이다. 모델 선택 절차에서 더 나은 선택이 나오면 그것을 따른다.
   - 에이전트는 기본으로 백그라운드에서 돌고, 끝나면 알림이 온다. 기다리는 동안 겹치지 않는 다른 일을 한다. 같은 에이전트에 이어서 물을 때는 새로 띄우지 말고 SendMessage로 잇는다(읽은 내용이 남아 있다).
   - `implementer`의 worktree는 이 세션의 HEAD에서 갈라진다(`.claude/settings.json`의 `worktree.baseRef: head`). 넘길 내용(공유 컨벤션, 선행 코드)은 먼저 커밋한다. implementer는 자기 브랜치에 커밋하고 브랜치 이름을 보고한다. 리뷰를 통과하면 그 브랜치를 merge한다.
   - dynamic workflow는 사용자가 "워크플로우로" 또는 `ultracode`라고 말했을 때만 쓴다(에이전트를 수십 개 띄운다). 스크립트는 git·셸을 직접 만지지 못하고 도중에 사람의 승인을 받을 수 없다. 재시도·커밋·worktree·리뷰 게이트가 필요한 구현은 계속 `execute.py`·`run_phases.py`로 한다. 큰 일은 작은 조각으로 먼저 돌려 비용을 본다.

5. **동시 실행 상한**: 독립 phase는 `parallel.max_worktrees`(기본 3)개까지만 동시에 돌린다(`run_phases.py`가 지킨다). 자리는 실제로 돌고 있는 phase만 쓴다(끝나서 merge나 사람의 결정을 기다리는 phase는 자리를 비운다). 올릴지 내릴지는 기록으로 정한다: `limit_wait_sec`가 쌓이면 줄이고, 한 번도 없고 이 Mac이 빌드·테스트를 버티면 하나 올려 본다. N개를 함께 돌리면 사용량 한도도 N배 빨리 쓴다. 세션 안 읽기 전용 에이전트는 이 상한에 포함하지 않는다.
6. **phase를 돌리는 법** — phase가 하나여도 같은 명령을 쓴다:
   ```bash
   # 1) 시작 전에 docs/ARCHITECTURE.md의 "공유 컨벤션"을 확정하고, phases/와 함께 커밋한다(worktree에는 커밋된 내용만 들어간다).
   # 2) 계획이 얼마나 넓게 도는지 본다. 묶음 = 함께 도는 phase. 한 줄로만 이어지면 depends_on을 다시 본다.
   python3 scripts/run_phases.py --dry-run
   # 3) 끝까지 돌린다. Bash의 run_in_background로 실행하면 끝났을 때 이 세션이 다시 불린다. 그동안 다른 일을 한다.
   python3 scripts/run_phases.py --watch
   ```
   - `--watch`는 시작할 수 있는 phase(pending, `depends_on` 완료)를 상한까지 `../wt-<phase>` worktree로 띄우고, 끝난 phase 중 리뷰 게이트를 통과한 것을 이 폴더의 브랜치에 merge한 뒤, 그것을 기다리던 phase를 띄운다. 합치는 것은 리뷰어가 본 바로 그 커밋이고, 그 커밋의 리뷰 결과(`.git/harness-review/results/<커밋>.json`)가 커밋된 내용만 보고 합치려는 범위 전체를 본 것이며 차단 지적이 없고, 고정 AC(`ac_files`와 `fixed_ac_paths` 아래 파일)를 바꾸지 않았고, 위험도가 `parallel.auto_merge_max_risk`(기본 `high`) 이하인 phase다. `critical`은 항상 사람이 본다. 더 조심하려면 `medium`이나 `low`로 둔다. 기본이 `high`인 이유: 과거 phase 65개 중 33개가 high였다(critical 2개). `medium`으로 두면 절반 넘는 phase가 사람을 기다리게 되어 이 실행 방식을 쓰는 뜻이 없어진다. merge는 로컬 브랜치까지이고 push 전 리뷰 게이트는 그대로 돈다. 돌고 있는 것도 띄울 것도 없으면 "merge됨 / 내 결정 필요 / 기다림"을 출력하고 끝난다(exit 1이면 정할 일이 남았다). 이유: 한 묶음이 끝날 때마다 누가 merge하고 다시 실행해 주기를 기다리면 그 사이가 통째로 빈 시간이 된다.
   - 사람에게 남기는 것: 리뷰에서 막힌 phase, step 오류, merge 충돌, 위험도가 상한을 넘는 phase, 리뷰 기록 없이 끝난 phase(합칠 범위 전체를 본 리뷰 결과가 없는 것도 같다), 고정 AC(`ac_files`와 `fixed_ac_paths`)를 바꾼 phase, 끝내지 못하고 죽은 phase. 그 phase를 기다리던 phase는 시작하지 않고, 나머지는 계속 돈다. 해결한 뒤 `--watch`를 다시 실행하면 이어 간다(돌고 있는 phase와 끝난 phase를 worktree에서 읽는다).
   - 도는 동안 이 폴더에서 브랜치를 바꾸지 않고, `phases/index.json`을 커밋하지 않은 채 고쳐 두지 않는다(merge가 그 파일을 바꾼다). 다음 phase 계획을 쓰면 커밋까지 한다. 충돌은 합치기 전에 메모리에서 확인하므로, 충돌하는 phase나 사람이 하던 merge 때문에 이 폴더의 작업이 지워지는 일은 없다.
   - 위험도 high 이상으로 merge된 phase는 결과 끝에 따로 나온다. push 전에 그 phase의 `review.json`을 사용자에게 보여 준다.
   - herdr 안이면 phase가 작업 탭 pane에서, 밖이면 백그라운드로 돈다(로그: `phases/<phase>/run.log`). `--watch`를 끊어도 띄운 phase는 계속 돈다. git이 무시하는 로컬 파일(.env 등)은 `.worktreeinclude`에 적힌 것만 새 worktree로 복사한다. worktree에서도 무시되는 파일만 복사한다: 무시 규칙을 커밋하지 않았거나 worktree에서는 추적 중인 파일은 복사하면 그 phase의 커밋에 실리므로 건너뛰고 알린다(규칙을 커밋한 뒤 다시 띄운다).
   - `--watch` 없이 실행하면 한 번 띄우고 끝난다. merge는 직접 하고, 다시 실행하면 다음 묶음이 시작된다.
7. 병렬 작업이 끝나면 결과를 모아 사용자에게 한 번에 보고한다. 진행 중 상태는 리캡 pane이 보여 주므로 따로 중계하지 않는다. 보고는 아래 세 제목 순서로 쓴다. 사람이 먼저 봐야 할 것을 위에 둔다.
   - **내 결정 필요** — 사용자가 답하거나 승인해야 진행되는 것(차단 리뷰, blocked phase, 선택지)
   - **바뀐 것** — 변경 파일과 테스트 결과
   - **발견한 것** — 작업 중 알게 된 위험, 확인하지 못한 것과 어디까지 봤는지
