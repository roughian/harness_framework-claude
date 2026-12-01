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


def _manifest(project, crate, text):
    (project / crate / "Cargo.toml").write_text(text)


@pytest.mark.parametrize("declared", [
    '[[test]]\nname = "api"\npath = "integration/api.rs"\n',
    "[package]\nname = 'core'\n\n[[test]]\n  name = 'api'\n  path = 'integration/api.rs'  # 따로 둔 자리\n\n[dependencies]\n",
])
def test_rust_integration_test_declared_in_the_manifest_counts(project, crate, declared):
    # tests/ 밖에 두고 Cargo.toml의 [[test]]에 경로를 적은 통합 테스트도 cargo가 돌린다.
    _touch(project, f"{crate}/integration/api.rs")
    _manifest(project, crate, declared)
    assert _rust_decision(project, f"{crate}/src/lib.rs") == {}


def test_rust_declared_test_whose_file_is_missing_does_not_count(project, crate):
    _manifest(project, crate, '[[test]]\nname = "api"\npath = "integration/api.rs"\n')
    assert _rust_decision(project, f"{crate}/src/lib.rs").get("permissionDecision") == "deny"


@pytest.mark.parametrize("other", [
    '[[bench]]\nname = "speed"\npath = "perf/speed.rs"\n',
    '[[example]]\nname = "demo"\npath = "demo/main.rs"\n',
    '[lib]\npath = "src/lib.rs"\n',
    '[[test]]\nname = "api"\n\n[[bin]]\nname = "tool"\npath = "src/lib.rs"\n',
])
def test_rust_path_of_another_target_is_not_a_test(project, crate, other):
    _touch(project, f"{crate}/perf/speed.rs", f"{crate}/demo/main.rs")
    _manifest(project, crate, other)
    assert _rust_decision(project, f"{crate}/src/lib.rs").get("permissionDecision") == "deny"


def test_rust_declared_test_shared_with_other_crates_in_the_project_counts(project, crate):
    # 여러 crate가 함께 쓰는 통합 테스트를 crate 밖(저장소 안)에 두고 path로 가리킬 수 있다. cargo는 그 파일을 돌린다.
    _manifest(project, crate, '[[test]]\nname = "api"\npath = "../shared/api.rs"\n')
    assert _rust_decision(project, f"{crate}/src/lib.rs").get("permissionDecision") == "deny"
    _touch(project, "crates/shared/api.rs")
    assert _rust_decision(project, f"{crate}/src/lib.rs") == {}


@pytest.mark.parametrize("link", ["folder", "file"])
def test_rust_declared_test_reached_through_a_link_out_of_the_project_does_not_count(project, crate, link):
    # 저장소 안의 이름이 링크면 실제 파일은 밖에 있다(이웃 체크아웃 등). 이 저장소가 지키는 테스트가 아니다.
    outside = project.parent / "neighbour"
    outside.mkdir()
    (outside / "api.rs").write_text("// x\n")
    if link == "folder":
        (project / "crates" / "shared").symlink_to(outside)
    else:
        (project / "crates" / "shared").mkdir()
        (project / "crates" / "shared" / "api.rs").symlink_to(outside / "api.rs")
    _manifest(project, crate, '[[test]]\nname = "api"\npath = "../shared/api.rs"\n')
    assert _rust_decision(project, f"{crate}/src/lib.rs").get("permissionDecision") == "deny"


def test_rust_declared_test_behind_a_link_then_dots_is_judged_where_it_really_is(project, crate):
    # crates/far 가 밖의 깊은 폴더를 가리키면 crates/far/../api.rs 는 글자로는 crates/api.rs 지만 실제로는 밖의 파일이다.
    outside = project.parent / "neighbour"
    (outside / "deep").mkdir(parents=True)
    (outside / "api.rs").write_text("// x\n")
    (project / "crates" / "far").symlink_to(outside / "deep")
    _touch(project, "crates/keep.txt")
    _manifest(project, crate, '[[test]]\nname = "api"\npath = "../far/../api.rs"\n')
    assert _rust_decision(project, f"{crate}/src/lib.rs").get("permissionDecision") == "deny"


def test_rust_declared_test_linked_to_a_file_inside_the_project_counts(project, crate):
    _touch(project, "shared/tests/api.rs")
    (project / crate / "integration").mkdir()
    (project / crate / "integration" / "api.rs").symlink_to(project / "shared" / "tests" / "api.rs")
    _manifest(project, crate, '[[test]]\nname = "api"\npath = "integration/api.rs"\n')
    assert _rust_decision(project, f"{crate}/src/lib.rs") == {}


def test_rust_declared_test_link_that_cannot_be_opened_does_not_count(project, crate):
    # 대상 끝에 `/`가 붙은 링크는 일반 파일을 폴더로 열려고 해 열리지 않는다. cargo도 그 테스트를 읽지 못한다.
    _touch(project, f"{crate}/integration/real_api.rs")
    (project / crate / "integration" / "api.rs").symlink_to("real_api.rs/")
    _manifest(project, crate, '[[test]]\nname = "api"\npath = "integration/api.rs"\n')
    assert _rust_decision(project, f"{crate}/src/lib.rs").get("permissionDecision") == "deny"


def test_rust_declared_test_link_that_goes_in_circles_does_not_count(project, crate):
    (project / crate / "integration").mkdir()
    (project / crate / "integration" / "api.rs").symlink_to("api.rs")
    _manifest(project, crate, '[[test]]\nname = "api"\npath = "integration/api.rs"\n')
    assert _rust_decision(project, f"{crate}/src/lib.rs").get("permissionDecision") == "deny"


@pytest.mark.parametrize("path", ["../../../outside/api.rs", "/etc/api.rs"])
def test_rust_declared_test_path_cannot_point_outside_the_project(project, crate, path):
    # 프로젝트 밖의 파일은 이 저장소가 지키는 테스트가 아니다.
    outside = project.parent / "outside"
    outside.mkdir()
    (outside / "api.rs").write_text("// x\n")
    _manifest(project, crate, f'[[test]]\nname = "api"\npath = "{path}"\n')
    assert _rust_decision(project, f"{crate}/src/lib.rs").get("permissionDecision") == "deny"


def test_rust_declared_test_without_a_path_is_looked_up_by_its_name(project, crate):
    # path를 적지 않은 [[test]]는 tests/<name>.rs 다.
    _manifest(project, crate, "[package]\nname = 'core'\nautotests = false\n\n[[test]]\nname = 'api'\n")
    assert _rust_decision(project, f"{crate}/src/lib.rs").get("permissionDecision") == "deny"
    _touch(project, f"{crate}/tests/api.rs")
    assert _rust_decision(project, f"{crate}/src/lib.rs") == {}


def test_rust_declared_test_that_is_switched_off_does_not_count(project, crate):
    # test = false 인 대상은 cargo test가 돌리지 않는다.
    _touch(project, f"{crate}/integration/api.rs")
    _manifest(project, crate, '[[test]]\nname = "api"\npath = "integration/api.rs"\ntest = false\n')
    assert _rust_decision(project, f"{crate}/src/lib.rs").get("permissionDecision") == "deny"
    _manifest(project, crate, '[[test]]\nname = "api"\npath = "integration/api.rs"\ntest = true\n')
    assert _rust_decision(project, f"{crate}/src/lib.rs") == {}


def test_rust_table_names_written_with_spaces_are_read(project, crate):
    # TOML은 [[ test ]], [ package ] 처럼 써도 같은 표다.
    _touch(project, f"{crate}/integration/api.rs", f"{crate}/tests/parse.rs")
    _manifest(project, crate, '[ package ]\nautotests = false\n')
    assert _rust_decision(project, f"{crate}/src/lib.rs").get("permissionDecision") == "deny"
    _manifest(project, crate, '[ package ]\nautotests = false\n\n[[ test ]]\nname = "api"\npath = "integration/api.rs"\n')
    assert _rust_decision(project, f"{crate}/src/lib.rs") == {}


def test_rust_declared_test_without_a_path_may_live_in_its_own_folder(project, crate):
    # path를 적지 않은 [[test]]는 tests/<name>.rs 이거나 tests/<name>/main.rs 다.
    _manifest(project, crate, "[package]\nname = 'core'\nautotests = false\n\n[[test]]\nname = 'cli'\n")
    _touch(project, f"{crate}/tests/cli/helper.rs")
    assert _rust_decision(project, f"{crate}/src/lib.rs").get("permissionDecision") == "deny"
    _touch(project, f"{crate}/tests/cli/main.rs")
    assert _rust_decision(project, f"{crate}/src/lib.rs") == {}


@pytest.mark.parametrize("setting", ["autotests = false", "autotests=false  # 직접 적는다", 'name = "core"\nautotests = false'])
def test_rust_tests_cargo_was_told_not_to_find_do_not_count(project, crate, setting):
    # autotests = false 면 cargo는 tests/ 를 스스로 찾지 않는다. [[test]]에 적은 것만 돈다.
    _touch(project, f"{crate}/tests/parse.rs")
    _manifest(project, crate, f"[package]\n{setting}\n")
    assert _rust_decision(project, f"{crate}/src/lib.rs").get("permissionDecision") == "deny"
    _manifest(project, crate, f"[package]\n{setting}\n\n[[test]]\nname = 'parse'\n")
    assert _rust_decision(project, f"{crate}/src/lib.rs") == {}


def test_rust_autotests_setting_of_another_table_is_not_the_packages(project, crate):
    _touch(project, f"{crate}/tests/parse.rs")
    _manifest(project, crate, "[package]\nname = 'core'\n\n[package.metadata.x]\nautotests = false\n")
    assert _rust_decision(project, f"{crate}/src/lib.rs") == {}


# ---------------------------------------------------------------------------
# 상대 경로: 세션이 일하던 폴더(훅 입력의 cwd) 기준이다
# ---------------------------------------------------------------------------

def _decision_from(project, cwd, file_path):
    payload = {"cwd": str(cwd), "tool_input": {"file_path": file_path}}
    r = subprocess.run([str(HOOK)], input=json.dumps(payload), capture_output=True, text=True, cwd=project,
                       env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "CLAUDE_PROJECT_DIR": str(project)})
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] if r.stdout.strip() else "allow"


def test_relative_path_from_a_subfolder_finds_the_test_there(project):
    # 세션이 app/ 에서 ui/bots.js 를 고친다. 프로젝트 루트에 붙여 읽으면 app/__tests__/bots.test.js 를 찾지 못한다.
    _touch(project, "app/ui/bots.js", "app/__tests__/bots.test.js")
    assert _decision_from(project, project / "app", "ui/bots.js") == "allow"
    assert _decision_from(project, project / "app", "./ui/bots.js") == "allow"
    assert _decision_from(project, project / "app" / "ui", "../ui/bots.js") == "allow"


def test_relative_path_from_a_subfolder_is_still_denied_without_a_test(project):
    _touch(project, "app/ui/bots.js", "ui/__tests__/bots.test.js")  # 루트에 붙여 읽었을 때만 맞는 자리의 테스트
    assert _decision_from(project, project / "app", "ui/bots.js") == "deny"


def test_relative_path_from_a_worktree_is_judged_in_that_worktree(worktrees):
    main, nested = worktrees["main"], worktrees["nested"]
    _touch(nested, "tests/cart.test.ts")
    assert _decision_from(main, nested, "src/lib/cart.ts") == "allow"
    assert _decision_from(main, main, "src/lib/cart.ts") == "deny"


def test_relative_path_from_outside_the_project_is_not_this_projects_business(project, tmp_path):
    other = tmp_path / "elsewhere"
    other.mkdir()
    assert _decision_from(project, other, "src/lib/pay.ts") == "allow"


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
