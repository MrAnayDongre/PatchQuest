"""``patchquest why``: find the step where a failed run was lost, by rerunning it, not by reading its log.

For every step where the model spoke, rerun the run a few times from the checkpoint just before that step and count how
often it now succeeds. If redoing the run from before a step usually works, but keeping that step and redoing only what
follows does not, that step lost the run.

    planning   redo from here 7/8    keep it, redo the rest 0/8    <- lost here
    patching   redo from here 0/8    keep it 0/8 (that is the failed run)

Models are random, so one lucky rerun proves nothing. The count that a step is compared with is itself made of reruns
of the same model from one step later, and the gap has to beat Fisher's exact test, corrected for the number of steps.

Reruns are ordinary forks with ``promote_policy=never``. They work in shadow copies and never write the repository.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from dataclasses import asdict, dataclass
from itertools import pairwise
from math import comb
from typing import TYPE_CHECKING, Any

from patchquest.config import unattended
from patchquest.database import get_db
from patchquest.domain.failures import FailureKind
from patchquest.domain.runs import RunStatus
from patchquest.orchestrator.phases import PHASE_ORDER, Phase
from patchquest.patching import sha256_bytes
from patchquest.persistence import checkpoints, ledger
from patchquest.runtime.fingerprint import file_sha
from patchquest.runtime.replay import REPLAY_OVERRIDES
from patchquest.runtime.resume import assess_drift

if TYPE_CHECKING:
    from patchquest.application import TaskService

ALPHA = 0.05
# Their answers cannot change what the tests say: no later prompt reads intake, and review only decides about promotion.
_CANNOT_LOSE_A_RUN = {Phase.INTAKE, Phase.REVIEW}
# The endpoint failed, not the agent: such a rerun says nothing about any step and is left out of the counts.
_NOT_THE_AGENT = {FailureKind.MODEL_TIMEOUT, FailureKind.MODEL_RATE_LIMIT, FailureKind.MODEL_UNAVAILABLE, FailureKind.MODEL_AUTH}


class CannotExplain(RuntimeError):
    """There is nothing to explain, or no way to rerun it. The message says which."""


@dataclass(frozen=True)
class Tally:
    passed: int
    tried: int
    run_ids: tuple[str, ...] = ()
    passing: tuple[str, ...] = ()

    @property
    def rate(self) -> float:
        return self.passed / self.tried if self.tried else 0.0


@dataclass(frozen=True)
class Step:
    phase: str
    checkpoint: int  # the reruns start here, just before the step
    redo: Tally  # this step and everything after it, done again
    keep: Tally  # this step as it was, only what follows done again
    p: float  # chance of a gap this large if the step made no difference

    @property
    def drop(self) -> float:
        return self.redo.rate - self.keep.rate


@dataclass(frozen=True)
class Explanation:
    run_id: str
    steps: tuple[Step, ...]
    lost_at: str | None  # None: no step stands out
    reading: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def fisher(a: int, n: int, b: int, m: int) -> float:
    """One-sided Fisher exact test: how likely ``a`` of ``n`` versus ``b`` of ``m``, or a wider gap, is by chance."""
    hits = a + b
    return sum(comb(n, x) * comb(m, hits - x) for x in range(a, min(n, hits) + 1)) / comb(n + m, hits)


def model_steps(run_id: str) -> list[tuple[str, int]]:
    """``(phase, checkpoint before it)`` for every phase in which an answer of the model could have lost the run."""
    with get_db() as conn:
        spoke = {e["phase"] for e in ledger.read(conn, run_id, limit=1_000_000) if e["type"] == "model_call"}
        after = {cp["phase"]: cp["seq"] for cp in checkpoints.describe(conn, run_id) if cp["status"] == "ok"}
    steps = []
    for before, phase in pairwise(PHASE_ORDER):
        if phase.value in spoke and phase not in _CANNOT_LOSE_A_RUN and before.value in after:
            steps.append((phase.value, after[before.value]))
    return steps


def _newest(run_id: str) -> checkpoints.Checkpoint | None:
    with get_db() as conn:
        return checkpoints.latest_valid(conn, run_id)[0]


def _workspace_files(run_id: str) -> dict[str, dict[str, bytes | None]]:
    """The files the run touched, before (``base``) and after (``current``), from its newest checkpoint."""
    cp = _newest(run_id)
    touched = (cp.state.get("workspace") or {}) if cp else {}
    return {rel: {k: base64.b64decode(v[k]) if v[k] is not None else None for k in ("base", "current")}
            for rel, v in touched.items()}


def _changed_since(run: dict[str, Any]) -> list[str]:
    """Files the run read or wrote that are not as it found them. Checked against the newest checkpoint, which knows
    about all of them; an early one has seen too little to notice."""
    cp = _newest(run["id"])
    if cp is None:
        return []
    written = _workspace_files(run["id"])
    return sorted([rel for rel, f in written.items() if file_sha(run["repo_path"], rel) != sha256_bytes(f["base"])]
                  + list(assess_drift(run["repo_path"], cp).stale_context))


def _ensure_explainable(run: dict[str, Any]) -> None:
    if run["status"] not in (RunStatus.COMPLETED, RunStatus.FAILED):
        raise CannotExplain(f"the run is {run['status']}; only a finished run can be explained")
    if changed := _changed_since(run):
        raise CannotExplain(f"{', '.join(changed)} no longer has the content the run started from. Reruns must start "
                            "from the same files: undo the change (git stash) and try again")
    if run["verdict"] == "no_tests":
        raise CannotExplain("the run had no tests, so nothing says when a rerun succeeds")
    if run["verdict"] == "passed":
        raise CannotExplain("the run passes its own tests")


async def _rerun(svc: TaskService, run_id: str, seq: int, runs: int, *, limit: asyncio.Semaphore) -> Tally:
    async def once() -> tuple[str, bool | None]:
        async with limit:
            child = svc.fork(run_id, from_seq=seq, overrides=REPLAY_OVERRIDES, accept_drift=True)  # see _changed_since
            done = await svc.wait(child["id"])
            if done["failure_kind"] in _NOT_THE_AGENT:
                return child["id"], None
            return child["id"], done["verdict"] == "passed"

    results = [r for r in await asyncio.gather(*(once() for _ in range(runs))) if r[1] is not None]
    if not results:
        raise CannotExplain("every rerun failed to reach the model; check the endpoint with `patchquest engines`")
    passing = tuple(i for i, ok in results if ok)
    return Tally(len(passing), len(results), tuple(i for i, _ in results), passing)


def _read(steps: list[Step]) -> tuple[Step | None, str]:
    """Name the losing step, or say why the counts do not support naming one."""
    worst = max(steps, key=lambda s: s.drop)
    if not any(s.redo.passed for s in steps):
        return None, ("No rerun succeeded from any step, so this was not bad luck at one of them: the model does not "
                      "solve this task as set up.")
    if worst.p * len(steps) >= ALPHA:
        return None, (f"The largest gap is at {worst.phase}, but it could be chance (p={worst.p * len(steps):.2f} after "
                      "correcting for the number of steps). Use more --runs.")
    luck = "Most redos succeed, so this was an unlucky answer." if worst.redo.rate > 0.5 else (
        "Most redos fail too, so the step is hard for this model, not just unlucky.")
    return worst, (f"Lost at {worst.phase}: redone from there the run succeeds {worst.redo.passed} of {worst.redo.tried} "
                   f"times, with that step kept {worst.keep.passed} of {worst.keep.tried}. {luck}")


async def explain(svc: TaskService, run_id: str, *, runs: int = 8, jobs: int = 4,
                  progress: Callable[[str, Tally], None] | None = None) -> Explanation:
    """Rerun ``run_id`` from before each model step and say which one lost it. See the module docstring."""
    run = svc.get_run(run_id)
    await asyncio.to_thread(_ensure_explainable, run)
    points = model_steps(run_id)
    if not points:
        raise CannotExplain("no checkpoint before a model step survives, so there is nothing to rerun from")
    limit = asyncio.Semaphore(jobs)
    with unattended():
        redo = []
        for phase, seq in points:
            redo.append(await _rerun(svc, run_id, seq, runs, limit=limit))
            if progress:
                progress(phase, redo[-1])
        # Nothing after the last answer is random, so keeping it means getting the failed run again, every time.
        keep = [*redo[1:], Tally(0, runs)]
        steps = [Step(phase, seq, r, k, fisher(r.passed, r.tried, k.passed, k.tried))
                 for (phase, seq), r, k in zip(points, redo, keep, strict=True)]
        lost, reading = _read(steps)
    return Explanation(run_id, tuple(steps), lost.phase if lost else None, reading)
