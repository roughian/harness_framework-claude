"""tdd-guard.sh 테스트 — 테스트 없는 구현 파일 편집을 막고, 테스트·설정 파일과 테스트가 있는 구현은 통과시킨다.

pytest의 임시 폴더 경로에는 'test'가 들어 있다. 프로젝트 루트 기준이 아니라 경로 전체의 부분 문자열로 판정하면
아래의 차단 사례가 모두 통과해 버린다.
"""

import json
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).parent / "hooks" / "tdd-guard.sh"


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    return root


def _touch(project, *paths):
    for rel in paths:
        path = project / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("// x\n")


def _decision(project, rel_or_abs, *, as_relative=False):
    target = rel_or_abs if as_relative or str(rel_or_abs).startswith("/") else str(project / rel_or_abs)
    r = subprocess.run([str(HOOK)], input=json.dumps({"tool_input": {"file_path": target}}),
                       capture_output=True, text=True, cwd=project,
                       env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "CLAUDE_PROJECT_DIR": str(project)})
    assert r.returncode == 0, r.stderr
    if not r.stdout.strip():
        return "allow"
    return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"]


@pytest.mark.parametrize("path", [
    "src/lib/pay.ts",
    # 이름이나 폴더에 test·spec이 '들어 있기만' 한 구현 파일
    "src/lib/latest.ts",
    "src/components/Inspector.tsx",
    "contest-app/src/lib/pay.ts",
    "src/lib/attestation.js",
])
def test_implementation_without_a_test_is_denied(project, path):
    assert _decision(project, path) == "deny"


def test_relative_path_is_judged_the_same_way(project):
    assert _decision(project, "src/lib/pay.ts", as_relative=True) == "deny"


@pytest.mark.parametrize("source,test", [
    ("src/lib/ok.ts", "src/lib/ok.test.ts"),
    ("src/lib/ok.ts", "src/lib/ok.spec.tsx"),
    ("src/lib/ok.ts", "src/lib/__tests__/ok.test.ts"),
    ("src/lib/ok.ts", "src/__tests__/ok.test.ts"),
    # 프로젝트 최상위 테스트 폴더(/harness D-2의 예: tests/ac/…)
    ("src/lib/cart.ts", "tests/cart.test.ts"),
    ("src/lib/cart.ts", "tests/unit/cart.spec.ts"),
    ("src/lib/cart.ts", "test/cart.test.js"),
    ("src/pages/[id].tsx", "tests/[id].test.tsx"),
])
def test_implementation_with_a_test_passes(project, source, test):
    _touch(project, test)
    assert _decision(project, source) == "allow"


@pytest.mark.parametrize("leftover", [
    "tests/__snapshots__/cart.test.ts.snap",
    "tests/cart.test.ts.bak",
    "tests/cart.spec.md",
])
def test_file_that_only_looks_like_a_test_does_not_count(project, leftover):
    # 테스트는 지워지고 스냅샷·백업만 남았으면 돌릴 테스트가 없는 것이다.
    _touch(project, leftover)
    assert _decision(project, "src/lib/cart.ts") == "deny"


def test_bracket_file_name_is_not_read_as_a_pattern(project):
    # [id]를 글자 묶음으로 읽으면 i.test.tsx가 [id].tsx의 테스트로 잡힌다.
    _touch(project, "tests/i.test.tsx")
    assert _decision(project, "src/pages/[id].tsx") == "deny"


@pytest.mark.parametrize("path", [
    "src/lib/pay.test.ts",
    "src/lib/pay.spec.tsx",
    "src/__tests__/helpers.ts",
    "tests/helpers/db.ts",
    "e2e/login.ts",
    "jest.setup.ts",
    # 설정·타입·프레임워크 파일
    "package.json",
    "next.config.js",
    "src/types/user.ts",
    "src/app/page.tsx",
    "src/app/dashboard/layout.tsx",
])
def test_test_and_config_files_pass(project, path):
    assert _decision(project, path) == "allow"


def test_file_outside_the_project_is_not_this_projects_business(project, tmp_path):
    assert _decision(project, str(tmp_path / "elsewhere" / "pay.ts")) == "allow"


def test_file_name_with_quotes_still_yields_valid_json(project):
    assert _decision(project, 'src/lib/we"ird.ts') == "deny"
