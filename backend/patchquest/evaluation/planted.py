"""Runs that were lost at a known step, for the tests and the demo of ``patchquest why``.

The model is simulated: it gets each step right with a set probability and is forced to go wrong at one of them. The
pipeline, checkpoints, forks and tests are the real ones.
"""

from __future__ import annotations

import random
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from patchquest.agents.providers_scripted import ScriptedProvider
from patchquest.application import TaskService
from patchquest.evaluation.grading import materialize

STEPS = ("planning", "patching", "testing")  # "testing" is where failing tests are repaired
RARELY = 0.1


def skills(planted: str | None, skill: float) -> dict[str, float]:
    """How reliable the simulated model is at each step, so that ``planted`` is the step that really lost the run.
    A bad patch only loses a run whose repairs seldom work; a bad repair only one whose patches do. None: the model
    cannot do the task at all, and the right answer is to name no step."""
    if planted is None:
        return dict.fromkeys(STEPS, 0.0)
    return {"planning": skill, "patching": RARELY if planted == "testing" else skill,
            "testing": skill if planted == "testing" else RARELY}


TEST_CMD = "python3 -m unittest discover -s tests -q"

# The task never names the module at fault, so a coder that was not shown rates.py cannot fix it: a bad plan is fatal.
TASK = "Totals come out too low. Make the checkout amount right."
FILES = {
    "rates.py": "def surcharge(cents):\n    return cents * 5 // 1000\n",
    "greeting.py": "def hello(name):\n    return 'hello ' + name\n",
    "tests/test_flow.py": (
        "import os, sys, unittest\n"
        "sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"
        "from rates import surcharge\n\n\n"
        "class T(unittest.TestCase):\n"
        "    def test_surcharge(self):\n"
        "        self.assertEqual(surcharge(1000), 50)\n"),
}
_NO_CHANGE = {"edits": [], "create": [], "delete": [], "rationale": "no change needed"}


def _edit(path: str, search: str, replace: str) -> dict[str, Any]:
    return {**_NO_CHANGE, "edits": [{"path": path, "search": search, "replace": replace}], "rationale": "simulated"}


RIGHT = _edit("rates.py", "// 1000", "// 100")
WRONG = _edit("rates.py", "// 1000", "// 10")
BLIND = _edit("greeting.py", "'hello '", "'hi '")  # what a coder does when it was shown the wrong file
REPAIRED = _edit("rates.py", "// 10\n", "// 100\n")


@dataclass
class SimulatedModel:
    """Right at each step with probability ``skill[step]``. ``fail_at`` makes the next answers go wrong there."""

    skill: dict[str, float]
    rng: random.Random
    fail_at: str | None = None
    name: str = field(default_factory=lambda: f"simulated-{uuid.uuid4().hex[:8]}")

    def __post_init__(self) -> None:
        many = 10_000  # one responder answers every call; the scripted provider wants a list
        ScriptedProvider.register(self.name, {
            "planner": [self._plan] * many, "coder": [self._patch] * many, "repair": [self._repair] * many})

    def _right(self, step: str) -> bool:
        if self.fail_at is not None:
            return STEPS.index(step) < STEPS.index(self.fail_at)
        return self.rng.random() < self.skill[step]

    def _plan(self, _messages: list[dict[str, str]]) -> dict[str, Any]:
        files = ["rates.py"] if self._right("planning") else ["greeting.py"]
        return {"plan": "simulated", "files_to_inspect": files, "tests_likely_needed": [], "expected_patch_scope": "1 file",
                "stop_conditions": [], "test_commands": [TEST_CMD]}

    def _patch(self, messages: list[dict[str, str]]) -> dict[str, Any]:
        if '<file path="rates.py">' not in messages[-1]["content"]:
            return BLIND
        # A mistake planted in the repair needs something to repair, so the patch before it is wrong as well.
        return RIGHT if self._right("patching") and self.fail_at != "testing" else WRONG

    def _repair(self, messages: list[dict[str, str]]) -> dict[str, Any]:
        return REPAIRED if "b/rates.py" in messages[-1]["content"] and self._right("testing") else _NO_CHANGE


async def failed_run(svc: TaskService, repo: Path, model: SimulatedModel) -> str:
    materialize(repo, FILES)
    run = svc.create_run(repo_path=str(repo), task=TASK, provider="scripted", model=model.name,
                         overrides={"agent.promote_policy": "never"})
    done = await svc.run_to_completion(run["id"])
    if done["verdict"] == "passed":
        raise RuntimeError(f"the planted mistake at {model.fail_at} did not make the run fail")
    return run["id"]
