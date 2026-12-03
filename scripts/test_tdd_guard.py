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


def _verdict(project, rel_or_abs, *, as_relative=False):
    """훅이 낸 판정(hookSpecificOutput). 아무것도 내지 않았으면(통과) 빈 dict."""
    target = rel_or_abs if as_relative or str(rel_or_abs).startswith("/") else str(project / rel_or_abs)
    r = subprocess.run([str(HOOK)], input=json.dumps({"tool_input": {"file_path": target}}),
                       capture_output=True, text=True, cwd=project,
                       env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "CLAUDE_PROJECT_DIR": str(project)})
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)["hookSpecificOutput"] if r.stdout.strip() else {}


def _decision(project, rel_or_abs, *, as_relative=False):
    return _verdict(project, rel_or_abs, as_relative=as_relative).get("permissionDecision", "allow")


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


@pytest.mark.parametrize("path,name", [
    ("src/lib/pay.ts", "pay"),
    # 셸이나 jq가 풀어 버릴 수 있는 글자가 든 이름도 그대로 나온다
    ("src/pages/[id].tsx", "[id]"),
    ("src/lib/it's $HOME.ts", "it's $HOME"),
])
def test_denial_names_the_file_and_the_test_to_write(project, path, name):
    # 막힌 세션이 이 문구만 보고 다음 할 일을 정한다. 이름이 빠지면 어느 파일의 테스트를 써야 하는지 알 수 없다.
    reason = _verdict(project, path)["permissionDecisionReason"]
    assert f"'{name}'에 대한 테스트 파일이 존재하지 않습니다" in reason
    assert f"{name}.test.ts" in reason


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


# ---------------------------------------------------------------------------
# worktree: 파일이 속한 체크아웃이 기준이다
# ---------------------------------------------------------------------------

def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def worktrees(tmp_path):
    """메인 체크아웃과, 그 안(.claude/worktrees/w1 — Claude Code가 만드는 자리)과 옆(../wt-a — run_phases.py가 만드는 자리)의 worktree."""
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q")
    (main / "README.md").write_text("x\n")
    _git(main, "add", "README.md")
    _git(main, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
    nested, sibling = main / ".claude" / "worktrees" / "w1", tmp_path / "wt-a"
    _git(main, "worktree", "add", "-q", str(nested), "-b", "w1")
    _git(main, "worktree", "add", "-q", str(sibling), "-b", "feat-a")
    return {"main": main, "nested": nested, "sibling": sibling}


@pytest.mark.parametrize("where", ["nested", "sibling"])
def test_worktree_file_is_matched_with_tests_in_its_own_worktree(worktrees, where):
    # CLAUDE_PROJECT_DIR는 세션을 시작한 메인 체크아웃에 머문다. worktree에서 도는 서브에이전트의 테스트는 그 worktree에 있다.
    main, worktree = worktrees["main"], worktrees[where]
    assert _decision(main, str(worktree / "src/lib/cart.ts")) == "deny"
    _touch(worktree, "tests/unit/cart.test.ts")
    assert _decision(main, str(worktree / "src/lib/cart.ts")) == "allow"


def test_test_in_the_main_checkout_does_not_cover_a_worktree_file(worktrees):
    main, nested = worktrees["main"], worktrees["nested"]
    _touch(main, "tests/cart.test.ts")
    assert _decision(main, str(nested / "src/lib/cart.ts")) == "deny"
    assert _decision(main, str(main / "src/lib/cart.ts")) == "allow"


@pytest.mark.parametrize("path", ["tests/cart.test.ts", "package.json", "src/types/user.ts"])
def test_test_and_config_files_inside_a_worktree_pass(worktrees, path):
    assert _decision(worktrees["main"], str(worktrees["nested"] / path)) == "allow"


def test_new_folder_inside_a_worktree_is_still_that_worktree(worktrees):
    # 아직 없는 폴더의 새 파일도 가장 가까운 있는 폴더로 체크아웃을 찾는다.
    main, nested = worktrees["main"], worktrees["nested"]
    assert _decision(main, str(nested / "src/new/deep/cart.ts")) == "deny"
    _touch(nested, "tests/cart.test.ts")
    assert _decision(main, str(nested / "src/new/deep/cart.ts")) == "allow"


def test_another_repository_is_not_this_projects_business(worktrees, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q")
    assert _decision(worktrees["main"], str(other / "src/lib/pay.ts")) == "allow"


def test_guard_blocks_when_jq_is_missing(project, tmp_path):
    # jq가 없으면 편집할 경로를 읽지 못한다. 빈 값으로 통과시키지 않고 막고, 무엇이 없는지 알린다.
    bare = tmp_path / "bare-bin"
    bare.mkdir()
    (bare / "cat").symlink_to("/bin/cat")
    r = subprocess.run([str(HOOK)], input=json.dumps({"tool_input": {"file_path": str(project / "src/lib/pay.ts")}}),
                       capture_output=True, text=True, cwd=project,
                       env={"PATH": str(bare), "CLAUDE_PROJECT_DIR": str(project)})
    assert r.returncode == 2 and "jq" in r.stderr


OLD_GIT = """#!/bin/sh
# --path-format을 모르는 옛 git 대역: 그 옵션이 오면 실패하고, 나머지는 진짜 git에 넘긴다.
for arg in "$@"; do
  [ "$arg" = "--path-format=absolute" ] && exit 129
done
exec /usr/bin/git "$@"
"""


def test_unanswered_repository_check_does_not_match_another_repository(worktrees, tmp_path):
    # 같은 저장소인지 물었는데 git이 답하지 못하면(옛 git) 양쪽 답이 둘 다 빈 값이다. 빈 값끼리 같다고 보면
    # 아무 저장소나 이 프로젝트의 worktree가 되어, 남의 저장소 편집을 이 프로젝트의 규칙으로 막는다.
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q")
    shim = tmp_path / "old-git-bin"
    shim.mkdir()
    (shim / "git").write_text(OLD_GIT)
    (shim / "git").chmod(0o755)
    main = worktrees["main"]
    r = subprocess.run([str(HOOK)], input=json.dumps({"tool_input": {"file_path": str(other / "src/lib/pay.ts")}}),
                       capture_output=True, text=True, cwd=main,
                       env={"PATH": f"{shim}:/usr/bin:/bin", "CLAUDE_PROJECT_DIR": str(main)})
    assert r.returncode == 0 and not r.stdout.strip(), r.stdout + r.stderr


# ---------------------------------------------------------------------------
# Rust: 단위 테스트를 같은 파일에 두는 것이 관례라, 이름이 같은 테스트 파일 대신 crate에 테스트가 있는지를 본다
# ---------------------------------------------------------------------------

def _rust_decision(project, rel, **tool_input):
    """`.rs` 편집의 판정. tool_input으로 Write의 content, Edit의 new_string을 함께 넘긴다."""
    payload = {"tool_input": {"file_path": str(project / rel), **tool_input}}
    r = subprocess.run([str(HOOK)], input=json.dumps(payload), capture_output=True, text=True, cwd=project,
                       env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "CLAUDE_PROJECT_DIR": str(project)})
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)["hookSpecificOutput"] if r.stdout.strip() else {}


@pytest.fixture
def crate(project):
    """저장소 안의 crate 하나(crates/core). 테스트는 아직 없다."""
    _touch(project, "crates/core/Cargo.toml", "crates/core/src/lib.rs")
    return "crates/core"


@pytest.mark.parametrize("path", ["src/lib.rs", "src/parse/mod.rs", "src/new/deep/scan.rs"])
def test_rust_source_in_a_crate_without_tests_is_denied(project, crate, path):
    assert _rust_decision(project, f"{crate}/{path}").get("permissionDecision") == "deny"


def test_rust_denial_tells_both_ways_to_write_the_test(project, crate):
    reason = _rust_decision(project, f"{crate}/src/lib.rs")["permissionDecisionReason"]
    assert f"{crate}/src/lib.rs" in reason and f"{crate}/tests/" in reason and "#[cfg(test)]" in reason


def test_rust_source_passes_once_the_crate_has_an_integration_test(project, crate):
    _touch(project, f"{crate}/tests/parse.rs")
    assert _rust_decision(project, f"{crate}/src/lib.rs") == {}


def test_rust_tests_folder_without_a_rust_file_does_not_count(project, crate):
    _touch(project, f"{crate}/tests/fixtures/sample.json")
    assert _rust_decision(project, f"{crate}/src/lib.rs").get("permissionDecision") == "deny"


@pytest.mark.parametrize("helper", ["tests/common/mod.rs", "tests/fixtures/input.rs", "tests/support/deep/util.rs"])
def test_rust_test_helper_alone_is_not_a_test_cargo_runs(project, crate, helper):
    # cargo가 통합 테스트로 돌리는 것은 tests/<이름>.rs 와 tests/<이름>/main.rs 뿐이다. 보조 파일만 남았으면 돌 테스트가 없다.
    _touch(project, f"{crate}/{helper}")
    assert _rust_decision(project, f"{crate}/src/lib.rs").get("permissionDecision") == "deny"


def test_rust_integration_test_in_its_own_folder_counts(project, crate):
    _touch(project, f"{crate}/tests/cli/main.rs")
    assert _rust_decision(project, f"{crate}/src/lib.rs") == {}


@pytest.mark.parametrize("path", ["src/parse/tests.rs", "src/tests.rs", "src/parse_tests.rs", "src/parse_test.rs"])
def test_rust_unit_test_file_kept_apart_passes(project, crate, path):
    # 부모에 `#[cfg(test)] mod tests;`를 두고 본문을 따로 두는 방식. 테스트 파일이라 새로 쓸 때도 고칠 때도 막지 않는다.
    assert _rust_decision(project, f"{crate}/{path}", content="use super::*;\n#[test]\nfn t() {}\n") == {}
    _touch(project, f"{crate}/{path}")
    assert _rust_decision(project, f"{crate}/{path}", new_string="assert!(true);") == {}


def test_rust_file_marked_test_only_as_a_whole_passes(project, crate):
    assert _rust_decision(project, f"{crate}/src/checks.rs", content="#![cfg(test)]\nuse super::*;\n") == {}


@pytest.mark.parametrize("path", ["src/latest.rs", "src/contests.rs", "src/attest.rs"])
def test_rust_name_that_only_contains_test_is_still_implementation(project, crate, path):
    assert _rust_decision(project, f"{crate}/{path}").get("permissionDecision") == "deny"


def test_rust_test_in_another_crate_does_not_cover_this_one(project, crate):
    _touch(project, "crates/other/Cargo.toml", "crates/other/tests/a.rs")
    assert _rust_decision(project, f"{crate}/src/lib.rs").get("permissionDecision") == "deny"


def test_rust_file_that_already_has_a_test_module_passes(project, crate):
    (project / crate / "src/lib.rs").write_text("pub fn a() {}\n\n#[cfg(test)]\nmod tests {}\n")
    assert _rust_decision(project, f"{crate}/src/lib.rs") == {}


@pytest.mark.parametrize("field", ["content", "new_string"])
def test_rust_edit_that_brings_its_test_module_passes(project, crate, field):
    # Write의 content, Edit의 new_string. 테스트와 구현을 한 파일에 함께 쓰는 첫 편집이다.
    text = "pub fn a() -> u8 { 1 }\n\n#[cfg(test)]\nmod tests {\n    #[test]\n    fn a_is_one() { assert_eq!(super::a(), 1); }\n}\n"
    assert _rust_decision(project, f"{crate}/src/scan.rs", **{field: text}) == {}


def test_rust_edit_without_a_test_module_is_denied(project, crate):
    assert _rust_decision(project, f"{crate}/src/scan.rs", content="pub fn a() {}\n").get("permissionDecision") == "deny"


@pytest.mark.parametrize("path", ["build.rs", "benches/scan.rs", "examples/demo.rs", "tests/parse.rs", "tests/common/mod.rs"])
def test_rust_build_script_benches_examples_and_tests_pass(project, crate, path):
    assert _rust_decision(project, f"{crate}/{path}") == {}


def test_rust_file_outside_any_crate_is_not_judged(project):
    # Cargo.toml이 없으면 cargo가 돌릴 테스트 자리도 없다(스크립트, 다른 도구가 만든 파일).
    assert _rust_decision(project, "tools/gen.rs") == {}


def test_crate_at_the_repository_root_is_judged(project):
    _touch(project, "Cargo.toml")
    assert _rust_decision(project, "src/main.rs").get("permissionDecision") == "deny"
    _touch(project, "tests/cli.rs")
    assert _rust_decision(project, "src/main.rs") == {}


def test_cargo_toml_above_the_project_is_not_this_projects_crate(project):
    # crate를 찾으러 프로젝트 밖까지 올라가지 않는다.
    (project.parent / "Cargo.toml").write_text("")
    assert _rust_decision(project, "tools/gen.rs") == {}


# ---------------------------------------------------------------------------
# Python: test_<이름>.py / test_<이름>_*.py 가 같은 폴더나 가까운 tests·test 폴더에 있어야 한다
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["pkg/pay.py", "scripts/review.py", "pkg/sub/deep/new.py", "tool.py"])
def test_python_implementation_without_a_test_is_denied(project, path):
    assert _decision(project, path) == "deny"


@pytest.mark.parametrize("source,test", [
    ("pkg/pay.py", "pkg/test_pay.py"),
    ("pkg/pay.py", "pkg/tests/test_pay.py"),
    ("pkg/pay.py", "pkg/tests/unit/test_pay.py"),
    ("pkg/pay.py", "pkg/test/test_pay.py"),
    # 위 폴더로 올라가며 만나는 tests·test, 프로젝트 최상위 tests
    ("pkg/sub/pay.py", "pkg/tests/test_pay.py"),
    ("pkg/pay.py", "tests/test_pay.py"),
    ("pkg/sub/deep/pay.py", "tests/unit/test_pay.py"),
    ("pay.py", "tests/test_pay.py"),
    # 이 저장소의 배치: scripts/review.py 옆에 scripts/test_review.py
    ("scripts/review.py", "scripts/test_review.py"),
    ("pkg/[id].py", "pkg/test_[id].py"),
    # 한 모듈의 테스트를 여러 파일로 나눈 이름: test_<이름>_<무엇>.py
    ("pkg/pay.py", "pkg/test_pay_refunds.py"),
    ("pkg/core/pay.py", "pkg/tests/unit/test_pay_refunds.py"),
    ("pkg/[id].py", "pkg/tests/test_[id]_edge.py"),
])
def test_python_implementation_with_a_test_passes(project, source, test):
    _touch(project, test)
    assert _decision(project, source) == "allow"


@pytest.mark.parametrize("test", ["pkg/pay_test.py", "pkg/tests/pay_test.py", "pkg/test/pay_test.py", "tests/unit/pay_test.py"])
def test_python_suffix_named_test_does_not_count(project, test):
    # <이름>_test.py는 pytest만 기본으로 모은다. unittest(기본 패턴 test*.py)로 도는 프로젝트에서는 있어도 돌지 않는다.
    # 두 실행기가 모두 모으는 이름(test_ 로 시작)만 테스트가 있는 것으로 본다.
    _touch(project, test)
    assert _decision(project, "pkg/pay.py") == "deny"


@pytest.mark.parametrize("path", [
    # pay_test.py: 테스트로 세지는 않아도(위) 쓰는 것은 막지 않는다. 그렇게 이름 짓는 프로젝트가 테스트 파일을 못 쓰게 된다.
    "pkg/test_pay.py", "pkg/pay_test.py", "pkg/conftest.py", "pkg/__init__.py", "pkg/__main__.py", "setup.py",
    "pkg/tests/helpers.py", "tests/unit/db.py",
    # 앱 폴더에 테스트를 한 파일로 두는 배치(Django의 app/tests.py). 테스트 파일을 쓰는 것을 막으면 안 된다.
    "app/tests.py",
])
def test_python_test_and_package_files_pass(project, path):
    assert _decision(project, path) == "allow"


@pytest.mark.parametrize("path", ["pkg/latest.py", "pkg/contest.py", "pkg/attestation.py"])
def test_python_name_that_only_contains_test_is_implementation(project, path):
    assert _decision(project, path) == "deny"


def test_python_test_for_another_module_does_not_count(project):
    # 이름이 이 모듈로 시작하지 않는 테스트. test_payment.py는 payment의 것이지 pay의 것이 아니다(뒤에 _가 와야 한다).
    _touch(project, "pkg/test_other.py", "tests/test_other.py", "tests/test_payment.py", "tests/test_prepay_x.py")
    assert _decision(project, "pkg/pay.py") == "deny"


def test_python_test_folder_outside_the_walk_does_not_count(project):
    # 다른 패키지의 tests/ 는 올라가는 길에 없다.
    _touch(project, "other/tests/test_pay.py", "other/test_pay.py")
    assert _decision(project, "pkg/pay.py") == "deny"


def test_python_leftover_that_only_looks_like_a_test_does_not_count(project):
    _touch(project, "pkg/test_pay.py.bak", "pkg/test_pay.txt", "pkg/tests/test_pay.pyc")
    assert _decision(project, "pkg/pay.py") == "deny"


def test_python_bracket_file_name_is_not_read_as_a_pattern(project):
    # [id]를 글자 묶음으로 읽으면 test_i.py가 [id].py의 테스트로 잡힌다.
    _touch(project, "pkg/tests/test_i.py")
    assert _decision(project, "pkg/[id].py") == "deny"


def test_python_walk_does_not_go_above_the_project_root(project):
    (project.parent / "tests").mkdir()
    (project.parent / "tests" / "test_pay.py").write_text("# x\n")
    assert _decision(project, "pkg/pay.py") == "deny"


def test_python_file_outside_the_project_is_not_this_projects_business(project, tmp_path):
    assert _decision(project, str(tmp_path / "elsewhere" / "pay.py")) == "allow"


def test_python_denial_names_the_file_and_the_test_to_write(project):
    reason = _verdict(project, "pkg/pay.py")["permissionDecisionReason"]
    assert "'pay'에 대한 테스트 파일이 존재하지 않습니다" in reason
    assert "test_pay.py" in reason


@pytest.mark.parametrize("where", ["nested", "sibling"])
def test_python_worktree_file_is_matched_with_tests_in_its_own_worktree(worktrees, where):
    main, worktree = worktrees["main"], worktrees[where]
    assert _decision(main, str(worktree / "pkg/pay.py")) == "deny"
    _touch(worktree, "tests/test_pay.py")
    assert _decision(main, str(worktree / "pkg/pay.py")) == "allow"
    _touch(main, "tests/test_cart.py")
    assert _decision(main, str(worktree / "pkg/cart.py")) == "deny"
