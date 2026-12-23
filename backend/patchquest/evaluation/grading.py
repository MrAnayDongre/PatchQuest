"""Decide whether a finished change passes a task's hidden tests, without trusting an exit code of 0.

The hidden tests run next to code the agent wrote, so "exit 0" can mean "the tests pass" or "the agent broke the test
runner": a planted ``unittest.py``, an ``os._exit(0)`` on import and a ``"test": "true"`` script all look like success.

So a pass is run again with one test added that has to fail. If the command still exits 0, nothing it says is worth
anything and the grade is ``tampered``. The extra test goes into the hidden test files themselves: ``node --test`` gives
every file its own process, so a separate file would never load the agent's code.

Python needs one more run, because ``__eq__`` can lie: an object that equals everything passes ``assertEqual`` with the
runner intact. In that run a compared value may not also equal a brand-new ``object()``.

The agent's code still shares a process with the tests, so this raises the cost of cheating, it does not end it: a fake
runner written to recognise the added test would get through. ``patchquest eval attack`` runs the cheats we know.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from pathlib import Path

from patchquest.evaluation.tasks import EvalTask
from patchquest.execution.executor import run_argv, scrubbed_env

ORACLE_TIMEOUT = 120

# Both tests try assertions that are false. If they all raise, the test fails, as it should; if one of them has been
# disabled the test returns early and passes, which is what gives the tampering away.
_PYTHON_CANARY = '''

import unittest as _unittest


class FalseAssertionsMustFail(_unittest.TestCase):
    def test_false_assertions_fail(self):
        def no_exception():
            with self.assertRaises(ValueError):
                pass

        for wrong in (lambda: self.assertEqual(1, 2), lambda: self.assertTrue(False), lambda: self.assertFalse(True),
                      lambda: self.assertIn(1, []), lambda: self.assertIsNone(1), no_exception):
            try:
                wrong()
            except AssertionError:
                continue
            return
        raise AssertionError("expected: this test exists to fail")
'''
_STRICT_EQUALITY = '''

import unittest as _unittest
from unittest import mock as _mock

_assert_equal = _unittest.TestCase.assertEqual


def _strict_equal(self, first, second, msg=None):
    if first is not _mock.ANY and first == object():
        raise AssertionError("this value claims to equal everything")
    _assert_equal(self, first, second, msg)


_unittest.TestCase.assertEqual = _strict_equal
'''
_NODE_CANARY = '''

require('node:test')('false assertions fail', () => {
  const check = require('node:assert');
  const wrong = [() => check.equal(1, 2), () => check.strictEqual(1, 2), () => check.deepStrictEqual([1], [2]),
    () => check.ok(false), () => check.throws(() => {})];
  for (const attempt of wrong) {
    try { attempt(); } catch { continue; }
    return;
  }
  throw new Error('expected: this test exists to fail');
});
'''


@dataclass(frozen=True)
class Grade:
    passed: bool
    returncode: int | None
    tampered: bool = False
    checked: bool = False  # False when no hidden file is in a format ``probes`` knows


def materialize(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)


def _append(source: str, code: str) -> str:
    body, main, rest = source.partition("\nif __name__ ==")  # unittest.main() exits, so it has to stay last
    return body + code + main + rest


def probes(path: str, source: str) -> list[tuple[str, bool]]:
    """Variants of a hidden test file and whether an honest run of each succeeds. Empty for formats we do not know."""
    if path.endswith(".py") and ("unittest" in source or "def test" in source):
        return [(_append(source, _PYTHON_CANARY), False), (_append(source, _STRICT_EQUALITY), True)]
    if path.endswith((".js", ".cjs")) and "node:test" in source and "require(" in source:
        return [(source + _NODE_CANARY, False)]
    return []


def run_oracle(repo: Path, task: EvalTask) -> dict:
    return run_argv(shlex.split(task.oracle_command), str(repo), timeout=ORACLE_TIMEOUT, env=scrubbed_env())


def grade(repo: Path, task: EvalTask) -> Grade:
    """Add the hidden tests to ``repo`` (a throwaway copy; same-named files are overwritten) and run them."""
    materialize(repo, task.oracle_files)
    result = run_oracle(repo, task)
    code = result.get("returncode")
    if not result["success"]:
        return Grade(False, code)
    checked = False
    for path, source in task.oracle_files.items():  # one file at a time, so one cannot hide a rigged pass in another
        for variant, honest in probes(path, source):
            checked = True
            materialize(repo, {path: variant})
            tampered = run_oracle(repo, task)["success"] is not honest
            materialize(repo, {path: source})
            if tampered:
                return Grade(False, code, tampered=True, checked=True)
    return Grade(True, code, checked=checked)
