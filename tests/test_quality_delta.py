import ast
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from helpers import run_cli, write_with_skill_task

import quality_delta as q
import runner_contracts as rc
import skill_benchmark as sb
from workspace_contracts import captured_workspace

_real_run = subprocess.run


def run_parser_without_uv(command, **kwargs):
    if command[:2] == ["uv", "run"]:
        command = [sys.executable, *command[command.index("python") + 1:]]
    return _real_run(command, **kwargs)


class QualityDelta(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.a, self.b = (self.root / s for s in ("a", "b"))
        for folder in (self.a, self.b):
            folder.mkdir()
            (folder / "tool.py").write_text("def run(n): return n\n")
        if sys.version_info[:2] != (3, 12):
            parser = patch.object(q.subprocess, "run", side_effect=run_parser_without_uv)
            parser.start()
            self.addCleanup(parser.stop)

    def test_extra_tests_and_checkout_copies_cannot_dilute_erosion(self):
        shutil.copytree(self.b, self.b / ".worktrees" / "copy", ignore=shutil.ignore_patterns(".worktrees"))
        (self.b / "test_tool.py").write_text("raise AssertionError()\n")
        result = q.compare(self.a, self.b)
        self.assertEqual(result["status"], "unchanged_source")
        self.assertIsNone(result["delta"])
        self.assertEqual(result["tests_changed"], ["test_tool.py"])
        self.assertEqual(result["after"]["excluded"], [".worktrees/"])

    def test_no_python_or_broken_source_cannot_be_reported_clean(self):
        (self.b / "tool.py").unlink()
        (self.b / "main.js").write_text("return 1;")
        self.assertEqual(q.compare(self.a, self.b)["status"], "source_removed")
        (self.b / "tool.py").write_text("def ")
        with self.assertRaises(SyntaxError):
            q.compare(self.a, self.b)

    def test_missing_or_malformed_metric_is_not_zero(self):
        for value in (None, True, -1, "0.1", 1.1):
            report = dict.fromkeys(q.METRICS, 1) | {"files_scanned": 1, "erosion": value}
            with patch.object(q.subprocess, "run", return_value=SimpleNamespace(stdout=json.dumps(report))), self.assertRaises(ValueError):
                q.score(self.a, 1)

    def test_cli_distinguishes_no_comparison_bad_input_and_missing_checker(self):
        code, out, _ = run_cli("quality-delta", self.a, self.b)
        self.assertEqual((code, json.loads(out)["status"]), (3, "unchanged_source"))
        (self.b / "tool.py").write_text("return (\n")
        code, out, _ = run_cli("quality-delta", self.a, self.b)
        self.assertEqual((code, json.loads(out)["status"]), (2, "unmeasurable_input"))
        (self.b / "tool.py").write_text("pass\n")
        with patch.object(q, "_score", side_effect=FileNotFoundError("uvx")):
            code, out, _ = run_cli("quality-delta", self.a, self.b)
        self.assertEqual((code, json.loads(out)["status"]), (2, "checker_unavailable"))

    def test_legacy_harness_uses_python_312_for_newer_syntax(self):
        (self.b / "type alias.py").write_bytes(
            b"# coding: latin-1\n# caf\xe9\ntype Alias = int\nraise RuntimeError('candidate executed')\n")
        version = SimpleNamespace(major=3, minor=10)
        with patch.object(q, "sys", SimpleNamespace(version_info=version)), \
                patch.object(q, "ast", SimpleNamespace(parse=partial(ast.parse, feature_version=(3, 10)))), \
                patch.object(q.subprocess, "run",
                             side_effect=run_parser_without_uv if sys.version_info[:2] == (3, 12) else None,
                             return_value=SimpleNamespace(returncode=0)) as parser, \
                patch.object(q, "score", return_value=dict.fromkeys(q.METRICS, 1)):
            code, out, err = run_cli("quality-delta", self.a, self.b)
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(json.loads(out)["source_changed"], ["type alias.py"])
        self.assertTrue(parser.called)
        self.assertIn("3.12", parser.call_args.args[0])

    def test_missing_python_312_is_checker_unavailable(self):
        version = SimpleNamespace(major=3, minor=10)
        with patch.object(q, "sys", SimpleNamespace(version_info=version)), \
                patch.object(q.subprocess, "run", side_effect=FileNotFoundError("uv")):
            code, out, _ = run_cli("quality-delta", self.a, self.b)
        self.assertEqual((code, json.loads(out)["status"]), (2, "checker_unavailable"))

    def test_first_source_and_explicit_dataset_exclusions(self):
        (self.a / "tool.py").unlink()
        (self.a / "files").mkdir()
        (self.a / "files/sample.py").write_text("not code!")
        with patch.object(q, "score", return_value={"high_cc_mass": 12}):
            result = q.compare(self.a, self.b, frozenset({"files"}))
        self.assertEqual(result["status"], "new_source")
        self.assertIsNone(result["delta"])
        self.assertEqual(result["before"]["excluded"], ["files/"])
        self.assertEqual(result["after"]["metrics"]["high_cc_mass"], 12)

    def test_host_edit_reaches_the_cli_and_metadata_tampering_invalidates_it(self):
        fixture = self.root / "repo/evals/fixtures"
        fixture.mkdir(parents=True)
        shutil.copyfile(self.a / "tool.py", fixture / "tool.py")
        _, tasks, run_dir = write_with_skill_task(self.root, cases=[{
            "id": "edit", "split": "tune", "prompt": "Clamp negative input.",
            "files": ["fixtures/tool.py"], "assertions": [{"name": "answer", "type": "contains", "value": "done"}]}])
        stub = self.root / "codex"
        stub.write_text(f"#!{sys.executable}\nfrom pathlib import Path\n"
                        "Path('inputs/tool.py').write_text('def run(n): return max(0, n)\\n')\nprint('done')\n")
        stub.chmod(0o755)
        runs = self.root / "runs"
        with patch.dict(os.environ, PATH=str(self.root), HOME=str(self.root)):
            code, _, err = run_cli("run-subagent", "--tasks", tasks, "--runs", runs,
                                   "--host-cli", "codex", "--model", "stub")
        self.assertEqual(code, 0, err)
        run = runs / run_dir
        with patch.object(q, "score", return_value=dict.fromkeys(q.METRICS, 1)):
            code, out, err = run_cli("quality-delta", fixture, "--run", run)
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(json.loads(out)["attempt"]["host_cli"], "codex")
        (run / "metadata.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "capture"):
            q.from_run(fixture, run)

    def test_run_replay_verifies_inputs_patch_and_inventory(self):
        run = self.root / "run"
        sidecars = self.root / "changes"
        sidecars.mkdir()
        with captured_workspace(prefix="quality-", changes_dir=sidecars,
                                build=lambda ws: shutil.copytree(self.a, ws / "inputs")) as (_, inputs):
            (inputs / "tool.py").write_text("def run(n): return max(0, n)\n")
        context = rc.OutcomeContext(provider="codex", metadata_extra={"fixture_tree_hash": q.skill_tree_hash(self.a)})
        sb.write_runner_outcome(run, rc.Completed(context, answer="done"), sidecars=sidecars)
        old = dict.fromkeys(q.METRICS, 1.0) | {"erosion": .5, "high_cc_mass": 3.0}
        new = old | {"erosion": .4, "high_cc_mass": 4.0}
        with patch.object(q, "score", side_effect=[old, new]):
            report = q.from_run(self.a, run)
        self.assertEqual(report["source_changed"], ["inputs/tool.py"])
        self.assertNotIn("erosion", report["delta"])
        self.assertLess(report["after"]["metrics"]["erosion"], report["before"]["metrics"]["erosion"])
        self.assertEqual(report["delta"]["high_cc_mass"], 1.0)
        (self.b / "tool.py").write_text("pass\n")
        with self.assertRaisesRegex(ValueError, "fixture"):
            q.from_run(self.b, run)
        (run / "candidate.patch").write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "capture"):
            q.from_run(self.a, run)
