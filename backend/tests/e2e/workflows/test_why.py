"""``patchquest why``: name the step that lost a run only when reruns support it, and never touch the repository."""

from __future__ import annotations

import random

import pytest

from patchquest import cli
from patchquest.application import TaskService
from patchquest.config import get_config
from patchquest.database import get_db
from patchquest.evaluation.planted import FILES, STEPS, SimulatedModel, failed_run, skills
from patchquest.runtime.why import CannotExplain, explain, fisher, model_steps

CERTAIN = {"planning": 1.0, "patching": 1.0, "testing": 0.0}


@pytest.fixture
def repo(tmp_path):
    return tmp_path / "repo"


async def lost_run(svc, repo, step="planning", skill=None):
    model = SimulatedModel(skill or CERTAIN, random.Random(0), fail_at=step)  # noqa: S311
    run_id = await failed_run(svc, repo, model)
    model.fail_at = None
    return run_id, model


def tree(repo):
    return {p.relative_to(repo).as_posix(): p.read_text() for p in repo.rglob("*") if p.is_file()}


@pytest.mark.parametrize("step", STEPS)
async def test_names_the_step_where_the_mistake_was_planted(repo, step):
    svc = TaskService()
    skill = {k: round(v) for k, v in skills(step, 1.0).items()}  # certain, so the test cannot be flaky
    run_id, _ = await lost_run(svc, repo, step, skill)
    found = await explain(svc, run_id)
    assert found.lost_at == step
    assert tree(repo) == FILES  # every rerun worked in a shadow copy


async def test_names_nothing_when_no_rerun_ever_works(repo):
    svc = TaskService()
    run_id, _ = await lost_run(svc, repo, skill=skills(None, 0))
    found = await explain(svc, run_id, runs=3)
    assert found.lost_at is None and "not bad luck" in found.reading


async def test_one_rerun_per_step_is_never_enough_to_name_a_step(repo):
    svc = TaskService()
    run_id, _ = await lost_run(svc, repo)
    found = await explain(svc, run_id, runs=1)
    assert found.lost_at is None and "could be chance" in found.reading


async def test_refuses_when_the_files_are_not_what_the_run_started_from(repo):
    svc = TaskService()
    run_id, _ = await lost_run(svc, repo, "patching")
    (repo / "rates.py").write_text("def surcharge(cents):\n    return 0\n")
    with pytest.raises(CannotExplain, match=r"rates\.py no longer has the content"):
        await explain(svc, run_id)


async def test_steps_that_cannot_change_the_test_result_are_not_rerun(repo):
    svc = TaskService()
    run_id, _ = await lost_run(svc, repo)
    assert [phase for phase, _ in model_steps(run_id)] == ["planning", "patching", "testing"]


async def test_reruns_are_not_remembered_as_rejections_and_restore_the_approval_timeout(repo):
    svc = TaskService()
    run_id, _ = await lost_run(svc, repo)
    before = get_config().safety.approval_timeout_seconds
    await explain(svc, run_id, runs=2)
    assert get_config().safety.approval_timeout_seconds == before
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM memories WHERE key LIKE ?", ("run:%",)).fetchone()[0] == 0


def test_fisher_matches_known_values():
    assert fisher(5, 5, 0, 5) == pytest.approx(1 / 252)
    assert fisher(3, 4, 1, 4) == pytest.approx(17 / 70)  # the lady tasting tea
    assert fisher(0, 5, 0, 5) == 1.0


def test_cli_reports_a_missing_run(capsys):
    assert cli.main(["why", "nope"]) == cli.EXIT_USAGE
    assert "no run nope" in capsys.readouterr().err


def test_cli_demo_explains_a_failed_run_without_a_model(capsys):
    assert cli.main(["why", "--demo"]) == cli.EXIT_OK
    assert "planning" in capsys.readouterr().out
    assert cli.main(["why"]) == cli.EXIT_USAGE
