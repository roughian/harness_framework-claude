"""`.claude/`의 훅 밖 설정 테스트 — worktree 설정, `.worktreeinclude`, `/harness` 스킬의 지도."""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HARNESS_SKILL = ROOT / ".claude" / "skills" / "harness"
# 압축 뒤에는 스킬마다 앞부분(약 5,000토큰)만 다시 붙는다. 한글 기준으로 그 안에 들어오는 글자 수.
SKILL_MAX_CHARS = 6500
SECTION_FILE = re.compile(r"\$\{CLAUDE_SKILL_DIR\}/([\w-]+\.md)")


def _settings():
    return json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))


def test_subagent_worktrees_start_from_the_local_head():
    # 기본값(fresh)은 origin의 기본 브랜치에서 갈라진다. 아직 push하지 않은 커밋(공유 컨벤션, 선행 작업)이
    # isolation: worktree 서브에이전트에게 보이지 않아, 옛 코드 위에서 일하게 된다.
    assert _settings()["worktree"]["baseRef"] == "head"


def test_worktree_include_file_covers_local_env_files():
    # 새 worktree에는 커밋된 파일만 있다. git이 무시하는 환경 파일이 없으면 그것이 필요한 테스트가 worktree마다 실패한다.
    patterns = [line.strip() for line in (ROOT / ".worktreeinclude").read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.startswith("#")]
    assert ".env*" in patterns


def test_harness_skill_map_points_to_existing_section_files():
    # SKILL.md의 지도가 가리키는 파일이 없으면, 그 절은 필요한 순간에 조용히 읽히지 않는다.
    listed = set(SECTION_FILE.findall((HARNESS_SKILL / "SKILL.md").read_text(encoding="utf-8")))
    on_disk = {path.name for path in HARNESS_SKILL.glob("*.md")} - {"SKILL.md"}
    assert listed and listed == on_disk


def test_harness_skill_core_stays_small_enough_to_survive_compaction():
    # 지도와 오케스트레이터 원칙은 긴 세션에서 대화가 압축된 뒤에도 남아야 한다. 길어지면 절 파일로 옮긴다.
    size = len((HARNESS_SKILL / "SKILL.md").read_text(encoding="utf-8"))
    assert size <= SKILL_MAX_CHARS, f"SKILL.md {size}자 — 세부 내용은 같은 폴더의 절 파일로 옮긴다"
