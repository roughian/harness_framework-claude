"""
harness.config.json 로더 — worker/reviewers의 모델 선택 기록·effort·권한 모드와 timeout.

모델은 고정하지 않는다. 오케스트레이터(사용자가 처음 명령한 세션)가 실행 전에
artificialanalysis.ai/models를 보고 골라 기록한다. 비어 있으면 CLI 기본 모델을 쓴다.
effort는 역할마다 고른다. 첫 시도는 낮게 두고, 재시도 때만 worker의 escalation 사다리로 올린다.
"""

import json
import os
from datetime import date
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = ROOT / "harness.config.json"

SINGLE_ROLES = ("worker",)
SUPPORTED_CLIS = ("claude", "codex")
ROLE_KEYS = ("cli", "model", "effort")
TIMEOUT_KEYS = ("step", "review")
# claude CLI의 --effort 값. codex의 단계 이름은 다르므로 claude 역할에만 검사한다.
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
ESCALATION_KEYS = ("model", "effort")
# plan은 고칠 수 없고, default는 -p에서 dontAsk와 같다(물어볼 사람이 없어 거부된다).
WORKER_PERMISSION_MODES = ("auto", "bypassPermissions", "acceptEdits", "dontAsk")
DEFAULT_WORKER_PERMISSION_MODE = "auto"
# claude는 이 환경 변수를 --effort보다 먼저 본다. 남겨 두면 역할별 effort가 조용히 무시된다.
EFFORT_ENV = "CLAUDE_CODE_EFFORT_LEVEL"
# run_phases.py --watch가 사람 없이 merge하는 위험도의 상한으로 고를 수 있는 값(낮은 순).
# critical은 고를 수 없다(REVIEW.md: RFC·ADR 링크가 없으면 머지 차단).
AUTO_MERGE_RISK_LEVELS = ("low", "medium", "high")
DEFAULT_AUTO_MERGE_MAX_RISK = "high"


class ConfigError(Exception):
    """harness.config.json이 없거나 형식이 잘못됨."""


def _check_effort(label: str, effort) -> None:
    if effort and effort not in EFFORT_LEVELS:
        raise ConfigError(f"{label}: 알 수 없는 effort '{effort}' (허용: {EFFORT_LEVELS}, 빈 값은 모델 기본값)")


def _check_role(label: str, role: dict):
    missing = [k for k in ROLE_KEYS if k not in role]
    if missing:
        raise ConfigError(f"{label}: 필수 키 누락 {missing}")
    if role["cli"] not in SUPPORTED_CLIS:
        raise ConfigError(f"{label}: 지원하지 않는 cli '{role['cli']}' (허용: {SUPPORTED_CLIS})")
    if role["cli"] == "claude":
        _check_effort(label, role["effort"])


def _check_escalation(ladder) -> None:
    """roles.worker.escalation: 재시도 때 한 칸씩 올릴 {model, effort} 목록."""
    label = "roles.worker.escalation"
    if ladder is None:
        return
    if not isinstance(ladder, list):
        raise ConfigError(f"{label}: 목록이어야 한다")
    for number, step in enumerate(ladder, 1):
        if not isinstance(step, dict) or not step or set(step) - set(ESCALATION_KEYS):
            raise ConfigError(f"{label}[{number}]: {ESCALATION_KEYS} 중 하나 이상만 적는다 — {step!r}")
        # 칸에는 올릴 곳을 적는다. 빈 값을 받으면 그 칸에서 모델·effort가 CLI 기본값으로 바뀌어, 올리는 칸인지 견줄 수 없다.
        if any(not isinstance(value, str) or not value for value in step.values()):
            raise ConfigError(f"{label}[{number}]: 빈 값은 쓸 수 없다(바꾸지 않을 것은 적지 않는다) — {step!r}")
        _check_effort(f"{label}[{number}]", step.get("effort"))


def _check_fixed_ac_paths(paths) -> None:
    """fixed_ac_paths: 저장소 기준 폴더·파일 경로의 목록. git의 경로 인자로 그대로 쓰므로, 저장소 전체나 저장소 밖을
    가리키는 값과 뜻을 뒤집는 특수 표기(`:(exclude)…`)는 받지 않는다."""
    label = "fixed_ac_paths"
    if paths is None:
        return
    if not isinstance(paths, list):
        raise ConfigError(f"{label}: 목록이어야 한다")
    for path in paths:
        if not isinstance(path, str) or not path.strip():
            raise ConfigError(f"{label}: 빈 값은 쓸 수 없다 — {path!r}")
        parts = Path(path).parts
        if path.startswith((":", "/")) or ".." in parts or not [part for part in parts if part != "."]:
            raise ConfigError(f"{label}: 저장소 안의 폴더·파일 경로만 적는다 — {path!r}")


def _validate(data: dict):
    roles = data.get("roles", {})
    for name in SINGLE_ROLES:
        if name not in roles:
            raise ConfigError(f"roles.{name} 누락")
        _check_role(f"roles.{name}", roles[name])
    worker = roles["worker"]
    _check_escalation(worker.get("escalation"))
    mode = worker.get("permission_mode")
    if mode and mode not in WORKER_PERMISSION_MODES:
        raise ConfigError(f"roles.worker.permission_mode: 알 수 없는 값 '{mode}' (허용: {WORKER_PERMISSION_MODES})")

    reviewers = roles.get("reviewers") or []
    if not reviewers:
        raise ConfigError("roles.reviewers가 비어 있음")
    names = [r.get("name") for r in reviewers]
    if None in names or len(set(names)) != len(names):
        raise ConfigError(f"roles.reviewers의 name은 필수이며 중복 불가: {names}")
    for r in reviewers:
        _check_role(f"roles.reviewers[{r['name']}]", r)

    parallel = data.get("parallel") or {}
    if "auto_merge_max_risk" in parallel and parallel["auto_merge_max_risk"] not in AUTO_MERGE_RISK_LEVELS:
        raise ConfigError(f"parallel.auto_merge_max_risk: 알 수 없는 값 '{parallel['auto_merge_max_risk']}' "
                          f"(허용: {AUTO_MERGE_RISK_LEVELS})")

    _check_fixed_ac_paths(data.get("fixed_ac_paths"))

    timeouts = data.get("timeouts_sec", {})
    for key in TIMEOUT_KEYS:
        if not isinstance(timeouts.get(key), int):
            raise ConfigError(f"timeouts_sec.{key} 누락 또는 정수 아님")


def load_config(path: Optional[Path] = None) -> dict:
    p = Path(path) if path else CONFIG_FILE
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError as err:
        raise ConfigError(f"{p} 없음") from err
    except json.JSONDecodeError as err:
        raise ConfigError(f"{p} JSON 파싱 실패: {err}") from err
    _validate(data)
    return data


def selection_age_days(config: dict, today: date) -> Optional[int]:
    """마지막 모델 선택 후 지난 일수. 선택 기록이 없으면 None."""
    selected_at = config.get("selection", {}).get("selected_at")
    if not selected_at:
        return None
    return (today - date.fromisoformat(selected_at)).days


def auto_merge_max_risk(config: dict) -> str:
    """--watch가 사람 없이 merge하는 위험도의 상한. 이보다 높은 phase는 리뷰를 통과해도 사람의 결정을 기다린다."""
    return (config.get("parallel") or {}).get("auto_merge_max_risk", DEFAULT_AUTO_MERGE_MAX_RISK)


def fixed_ac_paths(config: dict) -> list:
    """오케스트레이터가 쓴 인수 테스트가 모여 있는 경로(저장소 기준). step의 ac_files에 적지 않은 파일도 이 아래에 있으면
    고정 AC로 다룬다. AC 커맨드는 목록에 없는 파일의 테스트도 돌리므로, 목록만 지키면 그 파일을 느슨하게 고친 변경이
    사람 없이 합쳐진다. 리뷰 수정 세션이 이 경로를 고치면 되돌리고, 이 경로를 바꾼 phase는 --watch가 합치지 않는다."""
    return list(config.get("fixed_ac_paths") or [])


def _raises(base: dict, rung: dict) -> bool:
    """사다리의 이 칸이 base보다 실제로 올리는 칸인가: 모델을 다른 것으로 바꾸거나 effort가 더 높다.
    base와 같은 모델 이름을 다시 적은 것은 바꾼 것이 아니다. 이름이 적혀 있다는 것만으로 올리는 칸으로 보면
    effort가 base보다 낮은 칸으로 내려간다. effort를 적지 않은 칸은 effort를 올리지 않는다.
    effort 단계를 견줄 수 없으면(base의 빈 값은 CLI 기본값) effort를 적은 칸은 올리는 칸으로 본다."""
    if rung.get("model") and rung["model"] != base.get("model"):
        return True
    effort = rung.get("effort")
    if not effort:
        return False
    if effort not in EFFORT_LEVELS or base.get("effort") not in EFFORT_LEVELS:
        return True
    return EFFORT_LEVELS.index(effort) > EFFORT_LEVELS.index(base["effort"])


def _first_attempt_role(config: dict, effort: Optional[str]) -> dict:
    """첫 시도의 worker 역할. effort를 주면(step의 effort) 그 값에서 시작한다."""
    worker = config["roles"]["worker"]
    return {**worker, "effort": effort} if effort else worker


def escalation_ladder(config: dict, effort: Optional[str] = None) -> list:
    """실패한 재시도가 차례로 쓰는 worker 역할들(첫 시도는 들어 있지 않다). 사다리에서 첫 시도보다 올리는 칸만 쓴다.
    낮거나 같은 칸으로 가면 재시도가 첫 시도보다 약해진다. 실제로 쓰는 칸은 여기서만 정한다. 보여 주는 쪽(execute.py 헤더)이
    escalation을 따로 세면 쓰지 않는 칸까지 보여 준다."""
    base = _first_attempt_role(config, effort)
    return [{**base, **rung} for rung in base.get("escalation") or [] if _raises(base, rung)]


def worker_role(config: dict, level: int = 0, effort: Optional[str] = None) -> dict:
    """재시도 단계에 맞는 worker 역할. level 0은 첫 시도이고, 1부터 escalation_ladder를 한 칸씩 오른다(끝 칸은 되풀이).
    결과를 자동으로 확인할 수 있으면(고정 AC) 처음부터 높은 effort로 돌리는 것보다, 낮게 돌리고 실패한 것만 올려
    다시 돌리는 편이 싸다."""
    ladder = escalation_ladder(config, effort)
    if level <= 0 or not ladder:
        return _first_attempt_role(config, effort)
    return ladder[min(level, len(ladder)) - 1]


def claude_args(role: dict) -> list:
    args = []
    if role.get("model"):
        args += ["--model", role["model"]]
    if role.get("effort"):
        args += ["--effort", role["effort"]]
    return args


def permission_args(role: dict) -> list:
    """worker의 권한 모드. 기본값 auto는 도구 호출마다 분류기를 거친다."""
    return ["--permission-mode", role.get("permission_mode") or DEFAULT_WORKER_PERMISSION_MODE]


def child_env(extra: Optional[dict] = None) -> dict:
    """claude·codex를 띄울 때 쓰는 환경. 역할의 effort가 그대로 적용되도록 EFFORT_ENV를 뺀다."""
    env = {key: value for key, value in os.environ.items() if key != EFFORT_ENV}
    env.update(extra or {})
    return env


def codex_args(role: dict) -> list:
    """model이 비어 있으면 ~/.codex/config.toml 기본 모델을 쓴다."""
    args = []
    if role.get("model"):
        args += ["-m", role["model"]]
    if role.get("effort"):
        args += ["-c", f'model_reasoning_effort="{role["effort"]}"']
    return args
