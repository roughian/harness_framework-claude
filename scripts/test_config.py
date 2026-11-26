"""config.py 테스트 — 모델 선택 기록 로드·검증, 모델을 고정하지 않는지 확인."""

import json
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import config as cfg

ROOT = Path(__file__).resolve().parent.parent


def _write(tmp_path, data):
    p = tmp_path / "harness.config.json"
    p.write_text(json.dumps(data))
    return p


@pytest.fixture
def valid_config():
    return {
        "selection": {"source": "https://artificialanalysis.ai/models", "selected_at": "2026-10-10", "rationale": ""},
        "roles": {
            "worker": {"cli": "claude", "model": "claude-sonnet-5-5", "effort": "max"},
            "reviewers": [
                {"name": "claude", "cli": "claude", "model": "claude-opus-5-5", "effort": "max"},
                {"name": "codex", "cli": "codex", "model": "", "effort": "max"},
            ],
        },
        "parallel": {"max_worktrees": 3},
        "timeouts_sec": {"step": 3600, "review": 1800},
    }


class TestLoadConfig:
    def test_loads_valid_file(self, tmp_path, valid_config):
        loaded = cfg.load_config(_write(tmp_path, valid_config))
        assert loaded["roles"]["worker"]["model"] == "claude-sonnet-5-5"

    def test_missing_role_raises(self, tmp_path, valid_config):
        del valid_config["roles"]["worker"]
        with pytest.raises(cfg.ConfigError, match="worker"):
            cfg.load_config(_write(tmp_path, valid_config))

    def test_empty_reviewers_raises(self, tmp_path, valid_config):
        valid_config["roles"]["reviewers"] = []
        with pytest.raises(cfg.ConfigError, match="reviewers"):
            cfg.load_config(_write(tmp_path, valid_config))

    def test_unknown_cli_raises(self, tmp_path, valid_config):
        valid_config["roles"]["reviewers"][1]["cli"] = "gemini"
        with pytest.raises(cfg.ConfigError, match="cli"):
            cfg.load_config(_write(tmp_path, valid_config))

    def test_duplicate_reviewer_name_raises(self, tmp_path, valid_config):
        valid_config["roles"]["reviewers"][1]["name"] = "claude"
        with pytest.raises(cfg.ConfigError, match="name"):
            cfg.load_config(_write(tmp_path, valid_config))

    def test_missing_timeout_raises(self, tmp_path, valid_config):
        del valid_config["timeouts_sec"]["step"]
        with pytest.raises(cfg.ConfigError, match="step"):
            cfg.load_config(_write(tmp_path, valid_config))

    def test_orchestrator_role_not_required(self, tmp_path, valid_config):
        assert "orchestrator" not in valid_config["roles"]
        cfg.load_config(_write(tmp_path, valid_config))

    def test_repo_config_is_valid(self):
        cfg.load_config()


class TestAutoMergeRisk:
    """--watch가 사람 없이 합치는 위험도의 상한(parallel.auto_merge_max_risk). critical은 고를 수 없다."""

    @pytest.mark.parametrize("level", ["low", "medium", "high"])
    def test_levels_below_critical_are_accepted(self, tmp_path, valid_config, level):
        valid_config["parallel"]["auto_merge_max_risk"] = level
        assert cfg.auto_merge_max_risk(cfg.load_config(_write(tmp_path, valid_config))) == level

    @pytest.mark.parametrize("level", ["critical", "all", ""])
    def test_critical_or_unknown_level_raises(self, tmp_path, valid_config, level):
        valid_config["parallel"]["auto_merge_max_risk"] = level
        with pytest.raises(cfg.ConfigError, match="auto_merge_max_risk"):
            cfg.load_config(_write(tmp_path, valid_config))

    def test_defaults_to_high_when_not_set(self, valid_config):
        # 지금까지도 리뷰를 통과한 phase는 위험도와 관계없이 바로 합쳐 왔다. push는 high부터 사람이 확인한다.
        assert cfg.auto_merge_max_risk(valid_config) == "high"
        assert cfg.auto_merge_max_risk({}) == "high"


class TestFixedAcPaths:
    """fixed_ac_paths: step의 ac_files에 적지 않은 인수 테스트도 고정 AC로 다루게 하는 경로 목록(저장소 기준)."""

    def test_listed_folders_and_files_are_returned(self, tmp_path, valid_config):
        valid_config["fixed_ac_paths"] = ["tests/ac/", "e2e/smoke.spec.ts"]
        assert cfg.fixed_ac_paths(cfg.load_config(_write(tmp_path, valid_config))) == ["tests/ac/", "e2e/smoke.spec.ts"]

    def test_nothing_is_fixed_when_not_set(self, tmp_path, valid_config):
        assert cfg.fixed_ac_paths(cfg.load_config(_write(tmp_path, valid_config))) == []
        assert cfg.fixed_ac_paths({"fixed_ac_paths": None}) == []

    @pytest.mark.parametrize("paths", [
        "tests/ac/",            # 목록이 아니다
        ["tests/ac/", ""],      # 빈 값: git에 넘기면 저장소 전체를 뜻한다
        ["tests/ac/", 3],
        ["/etc/passwd"],        # 저장소 밖
        ["../other-repo/tests"],
        ["tests/../../x"],
        [":(exclude)tests/ac"],  # git 경로 문법의 특수 표기: 뜻이 뒤집힌다
        ["."],                   # 저장소 전체: 모든 변경이 고정 AC 변경이 된다
    ])
    def test_value_that_is_not_a_list_of_paths_inside_the_repo_raises(self, tmp_path, valid_config, paths):
        valid_config["fixed_ac_paths"] = paths
        with pytest.raises(cfg.ConfigError, match="fixed_ac_paths"):
            cfg.load_config(_write(tmp_path, valid_config))


class TestEffort:
    """effort는 역할마다 고른다. 오타는 실행 때가 아니라 설정을 읽을 때 잡는다."""

    @pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max", ""])
    def test_claude_role_accepts_documented_levels_and_cli_default(self, tmp_path, valid_config, effort):
        valid_config["roles"]["worker"]["effort"] = effort
        cfg.load_config(_write(tmp_path, valid_config))

    @pytest.mark.parametrize("role", ["worker", "reviewer"])
    def test_claude_role_rejects_unknown_level(self, tmp_path, valid_config, role):
        target = valid_config["roles"]["worker"] if role == "worker" else valid_config["roles"]["reviewers"][0]
        target["effort"] = "ultra"
        with pytest.raises(cfg.ConfigError, match="effort"):
            cfg.load_config(_write(tmp_path, valid_config))

    def test_codex_effort_is_not_checked_against_claude_levels(self, tmp_path, valid_config):
        valid_config["roles"]["reviewers"][1]["effort"] = "minimal"
        cfg.load_config(_write(tmp_path, valid_config))

    def test_repo_does_not_pin_every_claude_role_to_max(self):
        # max는 높은 단계에서 얻는 것을 재 본 작업에만 쓴다. 기본값은 high 이하로 두고 재시도 때만 올린다.
        roles = cfg.load_config()["roles"]
        claude_roles = [roles["worker"]] + [r for r in roles["reviewers"] if r["cli"] == "claude"]
        assert all(r["effort"] != "max" for r in claude_roles)


class TestWorkerEscalation:
    """재시도 때만 effort(또는 모델)를 올린다. 첫 시도는 기본 역할로 돈다."""

    WORKER = {"cli": "claude", "model": "claude-sonnet-5-5", "effort": "high",
              "escalation": [{"effort": "xhigh"}, {"model": "claude-opus-5-5", "effort": "high"}]}

    def _config(self, **worker):
        return {"roles": {"worker": {**self.WORKER, **worker}}}

    def test_first_attempt_uses_the_base_role(self):
        role = cfg.worker_role(self._config(), 0)
        assert (role["model"], role["effort"]) == ("claude-sonnet-5-5", "high")

    def test_each_level_takes_one_step_and_keeps_what_it_does_not_name(self):
        config = self._config()
        assert (cfg.worker_role(config, 1)["model"], cfg.worker_role(config, 1)["effort"]) == ("claude-sonnet-5-5", "xhigh")
        assert (cfg.worker_role(config, 2)["model"], cfg.worker_role(config, 2)["effort"]) == ("claude-opus-5-5", "high")

    def test_last_step_repeats_past_the_end(self):
        assert cfg.worker_role(self._config(), 9)["model"] == "claude-opus-5-5"

    def test_step_effort_replaces_the_base_effort_for_the_first_attempt(self):
        # 정해진 패턴을 옮기는 step은 낮게, 경계 사례가 많은 step은 높게. 오케스트레이터가 step마다 정한다.
        role = cfg.worker_role(self._config(), 0, effort="low")
        assert (role["model"], role["effort"]) == ("claude-sonnet-5-5", "low")

    def test_retry_climbs_only_to_rungs_above_the_effort_it_started_from(self):
        # 지금보다 낮거나 같은 칸으로 '올리면' 재시도가 첫 시도보다 약해진다.
        config = {"roles": {"worker": {"cli": "claude", "model": "m", "effort": "medium",
                                       "escalation": [{"effort": "high"}, {"effort": "xhigh"}]}}}
        efforts = lambda start: [cfg.worker_role(config, level, effort=start)["effort"] for level in (0, 1, 2)]
        assert efforts("low") == ["low", "high", "xhigh"]
        assert efforts("high") == ["high", "xhigh", "xhigh"]
        assert efforts("max") == ["max", "max", "max"]
        assert efforts(None) == ["medium", "high", "xhigh"]

    def test_rung_that_changes_the_model_is_kept_whatever_the_effort(self):
        role = cfg.worker_role(self._config(), 1, effort="max")
        assert (role["model"], role["effort"]) == ("claude-opus-5-5", "high")

    def test_rung_that_names_the_workers_own_model_is_judged_by_its_effort(self):
        # 칸마다 모델 이름을 다시 적은 사다리. 이름이 적혀 있다는 것만으로 올리는 칸으로 보면,
        # max로 시작한 step의 재시도가 xhigh로 내려간다(교차 리뷰 지적).
        config = {"roles": {"worker": {"cli": "claude", "model": "m", "effort": "high",
                                       "escalation": [{"model": "m", "effort": "xhigh"}, {"model": "m", "effort": "max"}]}}}
        efforts = lambda start: [cfg.worker_role(config, level, effort=start)["effort"] for level in (0, 1, 2)]
        assert efforts("max") == ["max", "max", "max"]
        assert efforts("xhigh") == ["xhigh", "max", "max"]
        assert efforts(None) == ["high", "xhigh", "max"]

    def test_rung_that_only_repeats_the_workers_model_is_not_a_step(self):
        # 모델도 effort도 바꾸지 않는 칸에서 재시도 한 번을 첫 시도와 똑같이 쓰지 않는다.
        config = {"roles": {"worker": {"cli": "claude", "model": "m", "effort": "high",
                                       "escalation": [{"model": "m"}, {"effort": "max"}]}}}
        assert cfg.worker_role(config, 1)["effort"] == "max"

    def test_no_ladder_keeps_the_base_role(self):
        config = {"roles": {"worker": {"cli": "claude", "model": "m", "effort": "high"}}}
        assert cfg.worker_role(config, 2)["effort"] == "high"

    @pytest.mark.parametrize("ladder", [
        {"effort": "xhigh"},           # 목록이 아니다
        [{}],                          # 바꾸는 것이 없다
        [{"effort": "ultra"}],         # 없는 단계
        [{"timeout": 10}],             # model·effort만 바꿀 수 있다
        ["xhigh"],
        [{"effort": ""}],              # 빈 값은 올릴 곳이 아니다(effort가 CLI 기본값으로 내려간다)
        [{"model": "", "effort": "max"}],   # 빈 모델 이름은 모델을 CLI 기본값으로 바꾼다
        [{"model": None}],
    ])
    def test_invalid_ladder_raises(self, tmp_path, valid_config, ladder):
        valid_config["roles"]["worker"]["escalation"] = ladder
        with pytest.raises(cfg.ConfigError, match="escalation"):
            cfg.load_config(_write(tmp_path, valid_config))

    def test_valid_ladder_loads(self, tmp_path, valid_config):
        valid_config["roles"]["worker"]["escalation"] = self.WORKER["escalation"]
        cfg.load_config(_write(tmp_path, valid_config))


class TestWorkerPermissionMode:
    def test_defaults_to_auto(self):
        # bypassPermissions는 격리된 컨테이너·VM용이다. 개발자 Mac에서 도는 worker는 호출마다 분류기를 거친다.
        assert cfg.permission_args({"cli": "claude"}) == ["--permission-mode", "auto"]

    def test_configured_mode_is_used(self):
        assert cfg.permission_args({"permission_mode": "bypassPermissions"}) == ["--permission-mode", "bypassPermissions"]

    def test_unknown_mode_raises(self, tmp_path, valid_config):
        valid_config["roles"]["worker"]["permission_mode"] = "plan"
        with pytest.raises(cfg.ConfigError, match="permission_mode"):
            cfg.load_config(_write(tmp_path, valid_config))

    def test_repo_worker_does_not_bypass_permissions(self):
        assert cfg.permission_args(cfg.load_config()["roles"]["worker"]) == ["--permission-mode", "auto"]


class TestChildEnv:
    def test_effort_env_var_is_not_passed_on(self, monkeypatch):
        # claude는 CLAUDE_CODE_EFFORT_LEVEL을 --effort보다 먼저 본다(실측: env low + --effort high → low).
        monkeypatch.setenv("CLAUDE_CODE_EFFORT_LEVEL", "max")
        monkeypatch.setenv("KEEP_ME", "1")
        env = cfg.child_env()
        assert "CLAUDE_CODE_EFFORT_LEVEL" not in env and env["KEEP_ME"] == "1"

    def test_extra_values_are_added(self):
        assert cfg.child_env({"HARNESS_ROLE": "reviewer"})["HARNESS_ROLE"] == "reviewer"


class TestCliArgs:
    def test_claude_args(self):
        role = {"cli": "claude", "model": "claude-opus-5-5", "effort": "max"}
        assert cfg.claude_args(role) == ["--model", "claude-opus-5-5", "--effort", "max"]

    def test_claude_args_empty_model_omitted(self):
        role = {"cli": "claude", "model": "", "effort": "high"}
        assert cfg.claude_args(role) == ["--effort", "high"]

    def test_codex_args(self):
        role = {"cli": "codex", "model": "gpt-x", "effort": "max"}
        assert cfg.codex_args(role) == ["-m", "gpt-x", "-c", 'model_reasoning_effort="max"']

    def test_codex_args_empty_model_uses_codex_default(self):
        role = {"cli": "codex", "model": "", "effort": ""}
        assert cfg.codex_args(role) == []


class TestSelectionAge:
    def test_empty_selection_returns_none(self, valid_config):
        valid_config["selection"]["selected_at"] = ""
        assert cfg.selection_age_days(valid_config, date(2026, 10, 17)) is None

    def test_missing_selection_returns_none(self, valid_config):
        del valid_config["selection"]
        assert cfg.selection_age_days(valid_config, date(2026, 10, 17)) is None

    def test_returns_days_since_selection(self, valid_config):
        assert cfg.selection_age_days(valid_config, date(2026, 10, 17)) == 7


def _frontmatter(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    block = text.split("---")[1]
    return dict(
        (k.strip(), v.strip())
        for k, v in (line.split(":", 1) for line in block.strip().splitlines() if ":" in line)
    )


class TestOrchestratorNotPinned:
    """오케스트레이터의 모델·effort는 사용자가 세션을 열 때 정한다. 프로젝트 설정이 덮지 않는다."""

    def test_settings_does_not_pin_orchestrator_model(self):
        settings = json.loads((ROOT / ".claude" / "settings.json").read_text())
        assert "model" not in settings
        assert "effortLevel" not in settings


class TestSessionAgentsArePinned:
    """오케스트레이터 세션은 최상위 모델·최고 effort로 열린다. 세션 안 에이전트는 모델과 effort를 정의 파일에 둔다.
    없으면 그 세션의 것을 물려받아, 맡긴 일마다 가장 비싼 설정으로 돈다."""

    AGENTS = ROOT / ".claude" / "agents"
    # 정의 파일의 model은 등급 별칭이다. 버전이 올라가도 그 등급의 최신 모델을 가리킨다.
    ALIASES = ("haiku", "sonnet", "opus")

    def _model(self, agent: str) -> str:
        return _frontmatter(self.AGENTS / agent).get("model", "")

    @pytest.mark.parametrize("agent", ["implementer.md", "reviewer.md"])
    def test_agent_pins_a_model_tier(self, agent):
        assert self._model(agent) in self.ALIASES

    @pytest.mark.parametrize("agent", ["implementer.md", "reviewer.md"])
    def test_agent_pins_an_effort_below_max(self, agent):
        effort = _frontmatter(self.AGENTS / agent).get("effort")
        assert effort in cfg.EFFORT_LEVELS and effort != "max"

    def test_reviewer_is_a_different_model_from_the_implementer(self):
        # 작성자와 리뷰어가 같은 모델이면 같은 약점을 함께 놓친다.
        assert self._model("implementer.md") != self._model("reviewer.md")

    def test_agents_follow_the_selected_worker_and_reviewer(self):
        # 모델 선택 기록(harness.config.json)이 바뀌면 여기서 어긋남이 드러난다. 그때 정의 파일의 별칭도 함께 바꾼다.
        roles = cfg.load_config()["roles"]
        claude_reviewer = next(r for r in roles["reviewers"] if r["cli"] == "claude")
        for agent, role in (("implementer.md", roles["worker"]), ("reviewer.md", claude_reviewer)):
            if role.get("model"):
                assert self._model(agent) in role["model"], f"{agent}의 model이 {role['model']}과 다른 등급이다"
