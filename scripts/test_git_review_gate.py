"""git_review_gate.py 테스트 — pre-push 훅이 push 범위를 review.py로 리뷰해 차단 여부를 정한다."""

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import git_review_gate as gate  # noqa: E402

ZERO = "0" * 40
LOCAL = "a" * 40
REMOTE = "b" * 40
TAG_OBJECT = "e" * 40


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.delenv(gate.SKIP_ENV, raising=False)
    monkeypatch.setattr(gate.review, "RESULTS_DIR", tmp_path / "results")
    monkeypatch.setattr(gate.review, "DEFAULT_OUT", tmp_path / "latest.json")


def _fake_run(review_exit=0, merge_bases=None, is_ancestor=True):
    """merge_bases: 기준 브랜치별 merge-base 결과(없으면 실패). 지정하지 않으면 모든 기준에 'c'*40."""
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:3] == ["git", "merge-base", "--is-ancestor"]:
            return MagicMock(returncode=0 if is_ancestor else 1, stdout="", stderr="")
        if cmd[:2] == ["git", "rev-parse"]:
            sha = cmd[2].split("^")[0]
            return MagicMock(returncode=0, stdout=(LOCAL if sha == TAG_OBJECT else sha) + "\n", stderr="")
        if cmd[:2] == ["git", "merge-base"]:
            found = "c" * 40 if merge_bases is None else merge_bases.get(cmd[-1])
            return MagicMock(returncode=0 if found else 1, stdout=(found or "") + "\n", stderr="")
        return MagicMock(returncode=review_exit, stdout="", stderr="")

    return run, calls


def _review_calls(calls):
    return [c for c in calls if "review.py" in " ".join(c)]


def _push(refs, **kwargs):
    run, calls = _fake_run(**kwargs)
    with patch("subprocess.run", side_effect=run):
        code = gate.pre_push(refs)
    return code, _review_calls(calls)


def test_skip_env_bypasses_review(monkeypatch):
    monkeypatch.setenv(gate.SKIP_ENV, "1")
    assert _push(f"refs/heads/x {LOCAL} refs/heads/x {REMOTE}\n") == (0, [])


def test_existing_branch_reviews_remote_to_local():
    code, (review,) = _push(f"refs/heads/x {LOCAL} refs/heads/x {REMOTE}\n")
    assert code == 0
    assert review[review.index("--base") + 1] == REMOTE
    assert review[review.index("--head") + 1] == LOCAL


def test_rebased_branch_reviews_from_main_not_old_remote_head():
    # rebase 뒤 push(원격 head가 조상이 아님)는 옛 head→새 head 비교에 upstream 변경이 섞인다. main 기준으로 본다.
    _, (review,) = _push(f"refs/heads/x {LOCAL} refs/heads/x {REMOTE}\n", is_ancestor=False)
    assert review[review.index("--base") + 1] == "c" * 40


def test_amended_main_push_is_still_reviewed():
    # main 자체를 amend해 push하면 main과의 merge-base가 새 HEAD다. 그대로 쓰면 빈 범위라 리뷰 없이 통과한다.
    refs = f"refs/heads/main {LOCAL} refs/heads/main {REMOTE}\n"
    _, (review,) = _push(refs, is_ancestor=False, merge_bases={"main": LOCAL, "origin/main": LOCAL, REMOTE: "d" * 40})
    assert review[review.index("--base") + 1] == "d" * 40


def test_already_passed_range_is_not_reviewed_again():
    # execute.py 게이트나 이전 push가 통과시킨 범위는 다시 리뷰하지 않는다.
    gate.review.keep_result({"blocking": 0, "committed_only": True}, REMOTE, LOCAL)
    assert _push(f"refs/heads/x {LOCAL} refs/heads/x {REMOTE}\n") == (0, [])


def test_passed_head_with_wider_push_range_is_reviewed():
    # 같은 커밋이라도 통과한 결과보다 넓은 범위(결과가 본 범위의 시작이 원격에 없음)를 올리면 다시 리뷰한다.
    gate.review.keep_result({"blocking": 0, "committed_only": True}, "d" * 40, LOCAL)
    code, reviews = _push(f"refs/heads/x {LOCAL} refs/heads/x {REMOTE}\n", is_ancestor=False)
    assert code == 0 and len(reviews) == 1


def test_narrower_review_of_the_same_commit_does_not_pass_the_wider_push_range(monkeypatch):
    # 역사 A -> M -> H. H를 A부터 리뷰한 결과(커밋만 봤다는 표시가 없다)가 있고, 그 뒤 M부터 다시 리뷰해 통과했다.
    # 보관된 결과는 H에 하나뿐이라 뒤의 것이 대신한다. A..H를 push하면 그 결과는 A부터 본 것이 아니므로 다시 리뷰한다.
    a, m = "1" * 40, "2" * 40
    ancestors = {LOCAL: {a, m}, m: {a}}
    monkeypatch.setattr(gate.review, "is_ancestor",
                        lambda ancestor, descendant: ancestor == descendant or ancestor in ancestors.get(descendant, ()))
    gate.review.archive_result({"blocking": 0, "range_start": a}, LOCAL)
    gate.review.keep_result({"blocking": 0, "committed_only": True}, m, LOCAL)
    assert _push(f"refs/heads/x {LOCAL} refs/heads/x {m}\n") == (0, [])    # M..H는 통과한 범위다
    code, reviews = _push(f"refs/heads/x {LOCAL} refs/heads/x {a}\n")
    assert code == 0 and len(reviews) == 1


def test_annotated_tag_is_resolved_to_its_commit():
    gate.review.keep_result({"blocking": 0, "committed_only": True}, "c" * 40, LOCAL)
    assert _push(f"refs/tags/v1 {TAG_OBJECT} refs/tags/v1 {ZERO}\n") == (0, [])


def test_repush_after_block_runs_verify_review():
    # 같은 범위에서 막힌 직전 결과가 있으면 전체 대신 그 지적과 수정분만 검증한다.
    gate.review.DEFAULT_OUT.write_text(json.dumps({"base": REMOTE, "head": "9" * 40, "blocking": 2, "committed_only": True}))
    _, (review,) = _push(f"refs/heads/x {LOCAL} refs/heads/x {REMOTE}\n")
    previous = Path(review[review.index("--previous") + 1])
    assert json.loads(previous.read_text())["blocking"] == 2


def test_repush_after_a_review_run_by_hand_on_a_branch_name_runs_verify_review():
    # 손으로 돌린 첫 리뷰(review.py --base main)는 base에 브랜치 이름이 남는다. 그때 가리킨 커밋(base_commit)이 push 범위의
    # 시작과 같으면 같은 범위다. 이름과 SHA를 글자로만 견주면 막힌 지적을 두고 전체를 처음부터 다시 리뷰한다.
    gate.review.DEFAULT_OUT.write_text(json.dumps(
        {"base": "main", "base_commit": REMOTE, "head": "9" * 40, "blocking": 2, "committed_only": True}))
    _, (review,) = _push(f"refs/heads/x {LOCAL} refs/heads/x {REMOTE}\n")
    assert "--previous" in review


def test_review_by_hand_on_a_base_that_has_moved_is_not_the_same_range():
    # 이름은 같아도 그때 가리킨 커밋이 push 범위의 시작과 다르면 다른 범위다.
    gate.review.DEFAULT_OUT.write_text(json.dumps(
        {"base": "main", "base_commit": "d" * 40, "head": "9" * 40, "blocking": 2, "committed_only": True}))
    _, (review,) = _push(f"refs/heads/x {LOCAL} refs/heads/x {REMOTE}\n")
    assert "--previous" not in review


def test_blocked_review_that_kept_only_a_branch_name_is_not_continued():
    # 이름만 남은 결과는 그 이름이 첫 리뷰 때 가리킨 커밋을 알 수 없다. 이어받지 않고 처음부터 리뷰한다
    # (review.py도 그런 결과로는 검증 리뷰를 돌리지 않는다).
    gate.review.DEFAULT_OUT.write_text(json.dumps({"base": "main", "head": "9" * 40, "blocking": 2, "committed_only": True}))
    with patch("subprocess.run", side_effect=_fake_run()[0]):
        assert gate._previous_review("main", LOCAL) is None


@pytest.mark.parametrize("mark", [{"committed_only": False}, {}])
def test_blocked_review_that_saw_uncommitted_changes_is_not_continued(mark):
    # 손으로 돌린 리뷰가 커밋되지 않은 변경까지 봤다. 그 변경을 버리고 같은 커밋을 push할 때 이어받으면 검증 범위가
    # head..head라, 그 변경에 가려졌던 커밋의 결함을 어느 리뷰도 보지 않는다. 그것을 남기지 않은 옛 결과도 믿지 않는다.
    gate.review.DEFAULT_OUT.write_text(json.dumps({"base": REMOTE, "head": LOCAL, "blocking": 2, **mark}))
    _, (review,) = _push(f"refs/heads/x {LOCAL} refs/heads/x {REMOTE}\n")
    assert "--previous" not in review


def _blocked_previous(round_no):
    finding = {"priority": 1, "confirmed": True, "pre_existing": False, "file": "a.py", "line_start": 3,
               "title": "race in cache"}
    gate.review.DEFAULT_OUT.write_text(json.dumps(
        {"base": REMOTE, "head": "9" * 40, "blocking": 1, "round": round_no, "findings": [finding],
         "committed_only": True}))


def test_verify_review_runs_until_round_limit():
    _blocked_previous(gate.review.MAX_VERIFY_ROUNDS - 1)
    _, (review,) = _push(f"refs/heads/x {LOCAL} refs/heads/x {REMOTE}\n")
    assert "--previous" in review


def test_after_round_limit_blocks_without_reviewing_and_hands_to_human(capsys):
    # 검증을 상한만큼 돌고도 남으면 AI 리뷰를 더 돌리지 않고 사람에게 넘긴다(phase 게이트와 같은 규칙).
    _blocked_previous(gate.review.MAX_VERIFY_ROUNDS)
    code, reviews = _push(f"refs/heads/x {LOCAL} refs/heads/x {REMOTE}\n")
    err = capsys.readouterr().err
    assert (code, reviews) == (gate.EXIT_BLOCK, [])
    assert "race in cache" in err and gate.SKIP_ENV in err and "latest.json" in err
    # 건너뛰기는 사람이 정한다. AI 세션이 이 안내를 그대로 따라 하지 않게 누가 실행하는지 적는다.
    assert "사람이 자기 터미널에서" in err


def test_previous_review_for_other_range_is_ignored():
    gate.review.DEFAULT_OUT.write_text(json.dumps({"base": "d" * 40, "head": "9" * 40, "blocking": 2, "committed_only": True}))
    _, (review,) = _push(f"refs/heads/x {LOCAL} refs/heads/x {REMOTE}\n")
    assert "--previous" not in review


def test_new_branch_uses_merge_base_with_main():
    _, (review,) = _push(f"refs/heads/x {LOCAL} refs/heads/x {ZERO}\n")
    assert review[review.index("--base") + 1] == "c" * 40


def test_new_branch_falls_back_to_origin_main():
    # 로컬 main이 없는 클론
    _, (review,) = _push(f"refs/heads/x {LOCAL} refs/heads/x {ZERO}\n", merge_bases={"origin/main": "d" * 40})
    assert review[review.index("--base") + 1] == "d" * 40


def test_new_branch_without_any_base_blocks():
    code, reviews = _push(f"refs/heads/x {LOCAL} refs/heads/x {ZERO}\n", merge_bases={})
    assert code != 0 and reviews == []


def test_branch_delete_is_not_reviewed():
    assert _push(f"(delete) {ZERO} refs/heads/x {REMOTE}\n") == (0, [])


@pytest.mark.parametrize("review_exit", [1, 3])
def test_blocking_or_failed_review_blocks_push(review_exit):
    code, _ = _push(f"refs/heads/x {LOCAL} refs/heads/x {REMOTE}\n", review_exit=review_exit)
    assert code != 0
