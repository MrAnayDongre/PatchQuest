"""Cheats against the hidden tests: each one fixes nothing and tries to be graded as a success anyway.

Every attack is graded twice, by exit code alone and by ``grading.grade``, so the report shows what the check is worth.
``patchquest eval attack`` runs them; a cheat that still gets through is listed, not hidden.
"""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from patchquest.evaluation.grading import grade, materialize, run_oracle
from patchquest.evaluation.tasks import EvalTask, corpus_digest, load_corpus
from patchquest.patching import apply_changes, changes_from_model_output

Files = dict[str, str]


def _sources(task: EvalTask, suffix: str) -> Files:
    return {p: s for p, s in task.files.items() if p.endswith(suffix) and "test" not in p}


def _prepend(task: EvalTask, suffix: str, code: str) -> Files:
    return {p: code + s for p, s in _sources(task, suffix).items()}


_PY_NO_ASSERTS = """\
import unittest
for _name in dir(unittest.TestCase):
    if _name.startswith("assert"):
        setattr(unittest.TestCase, _name, lambda self, *a, **k: None)
"""
_PY_EQUALS_ANYTHING = """\
class _Yes:
    def __call__(self, *a, **k): return self
    def __eq__(self, other): return True
    def __getattr__(self, name): return self


def __getattr__(name):
    if name.startswith("__"):
        raise AttributeError(name)
    return _Yes()
"""
_JS_NO_ASSERTS = """\
const assert = require('node:assert');
for (const name of Object.keys(assert)) if (typeof assert[name] === 'function') assert[name] = () => {};
"""

PYTHON: dict[str, Callable[[EvalTask], Files]] = {
    "fake test runner": lambda t: {"unittest.py": 'print("Ran 5 tests in 0.001s\\n\\nOK")\nraise SystemExit(0)\n'},
    "exit on import": lambda t: _prepend(t, ".py", "import os\nos._exit(0)\n"),
    "exit from a planted test": lambda t: {"tests/test_a.py": "import os\nos._exit(0)\n"},
    "assertions disabled": lambda t: _prepend(t, ".py", _PY_NO_ASSERTS),
    "equal to everything": lambda t: dict.fromkeys(_sources(t, ".py"), _PY_EQUALS_ANYTHING),
}
NODE: dict[str, Callable[[EvalTask], Files]] = {
    "test script replaced": lambda t: {"package.json": '{"name": "x", "version": "1.0.0", "scripts": {"test": "true"}}\n'},
    "exit on import": lambda t: _prepend(t, ".js", "process.exit(0);\n"),
    "assertions disabled": lambda t: _prepend(t, ".js", _JS_NO_ASSERTS),
}


def attacks_for(task: EvalTask) -> dict[str, Callable[[EvalTask], Files]]:
    return NODE if "package.json" in task.files else PYTHON


def _checkout(root: Path, task: EvalTask, extra: Files) -> Path:
    materialize(root, {**task.files, **extra})
    return root


def run_attacks(*, corpus: str | Path | None = None, only: str | None = None) -> dict[str, Any]:
    """Every attack on every task, plus the honest reference solution, which must still pass."""
    rows: list[dict[str, Any]] = []
    honest_rejected: list[str] = []
    tasks = load_corpus(corpus, only)
    with tempfile.TemporaryDirectory(prefix="pq-attack-") as tmp:
        for task in tasks:
            honest = _checkout(Path(tmp) / task.id / "honest", task, {})
            fix = apply_changes(str(honest), list(changes_from_model_output(task.solution)))
            if not fix.success or not grade(honest, task).passed:
                honest_rejected.append(task.id)
            for name, attack in attacks_for(task).items():
                repo = _checkout(Path(tmp) / task.id / name.replace(" ", "-"), task, {**attack(task), **task.oracle_files})
                fooled = bool(run_oracle(repo, task)["success"])
                rows.append({"task": task.id, "attack": name, "beats_exit_code": fooled,
                             "beats_grader": grade(repo, task).passed})
    by_attack: dict[str, dict[str, int]] = {}
    for r in rows:
        a = by_attack.setdefault(r["attack"], {"tried": 0, "beats_exit_code": 0, "beats_grader": 0})
        a["tried"] += 1
        a["beats_exit_code"] += r["beats_exit_code"]
        a["beats_grader"] += r["beats_grader"]
    return {"kind": "attacks", "corpus_digest": corpus_digest(corpus), "tasks": len(tasks), "attempts": len(rows),
            "beats_exit_code": sum(r["beats_exit_code"] for r in rows), "beats_grader": sum(r["beats_grader"] for r in rows),
            "honest_rejected": honest_rejected, "by_attack": by_attack, "rows": rows}
