"""``patchquest why RUN``: which step lost a failed run."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any


def register(sub: Any) -> None:
    w = sub.add_parser("why", help="find the step that lost a failed run by rerunning it from its checkpoints")
    w.add_argument("run_id", nargs="?")
    w.add_argument("--demo", action="store_true", help="explain a made-up failed run (simulated model, throwaway database)")
    w.add_argument("--runs", type=int, default=8, help="reruns per step (default 8)")
    w.add_argument("--jobs", type=int, default=4, help="reruns at the same time (default 4)")
    w.add_argument("--json", action="store_true")


async def _demo(options: dict[str, Any]) -> Any:
    """A run whose plan pointed the coder at the wrong file, explained like any other."""
    import random

    from patchquest.evaluation.planted import TASK, SimulatedModel, failed_run, skills
    from patchquest.evaluation.runner import isolated_environment
    from patchquest.runtime.why import explain

    with isolated_environment() as (svc, repos):
        model = SimulatedModel(skills("planning", 0.9), random.Random(0), fail_at="planning")  # noqa: S311
        run_id = await failed_run(svc, repos / "shop", model)
        model.fail_at = None
        print(f'A simulated model was asked: "{TASK}" It failed. Rerunning it from each step:', file=sys.stderr)
        return await explain(svc, run_id, **options)


def run(args: argparse.Namespace) -> int:
    from patchquest.application import get_service
    from patchquest.application.service import ForkBlocked, ForkError, RunNotFound
    from patchquest.cli import EXIT_FAILED, EXIT_OK, EXIT_USAGE
    from patchquest.runtime.why import CannotExplain, explain

    if bool(args.run_id) == args.demo:
        print("error: pass a run id, or --demo", file=sys.stderr)
        return EXIT_USAGE
    if args.runs < 1 or args.jobs < 1:
        print("error: --runs and --jobs must be at least 1", file=sys.stderr)
        return EXIT_USAGE

    def progress(phase: str, tally: Any) -> None:
        if not args.json:
            print(f"  from {phase:<10} {tally.passed}/{tally.tried} reruns succeed", file=sys.stderr)

    try:
        options: dict[str, Any] = {"runs": args.runs, "jobs": args.jobs, "progress": progress}
        result = asyncio.run(_demo(options) if args.demo else explain(get_service(), args.run_id, **options))
    except RunNotFound:
        print(f"error: no run {args.run_id}\nhint: `patchquest status` lists recent runs", file=sys.stderr)
        return EXIT_USAGE
    except (CannotExplain, ForkBlocked, ForkError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_FAILED
    if args.json:
        print(json.dumps(result.to_dict()))
        return EXIT_OK
    print(f"\n{'step':<12}{'redo it':>9}{'keep it':>9}")
    for s in result.steps:
        mark = "  <- lost here" if s.phase == result.lost_at else ""
        print(f"{s.phase:<12}{f'{s.redo.passed}/{s.redo.tried}':>9}{f'{s.keep.passed}/{s.keep.tried}':>9}{mark}")
    print(f"\n{result.reading}")
    return EXIT_OK
