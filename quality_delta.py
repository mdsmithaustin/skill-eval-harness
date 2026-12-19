"""Offline Python structural diagnostics for two trees or a captured answer.

Run with BEFORE AFTER, or with FIXTURE_DIRECTORY --run RUN_DIRECTORY.
The latter needs exactly the original flat input files. No model call or
candidate execution. Use a separate trusted behavior replay for correctness.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from artifact_contracts import observe_artifact_set
from json_contracts import strict_json_loads
from skill_inputs import skill_tree_hash
from workspace_contracts import (
    CapturedChanges,
    InPatch,
    WorkspaceBaseline,
    WorkspaceChangesState,
    capture_workspace_changes,
    load_workspace_changes,
    snapshot_workspace,
    workspace_changes_state,
)

CHECKER = "scb-check==0.1.3"
CHECKER_PYTHON = "3.12"
METRICS = ("erosion", "high_cc_mass", "high_cc_functions", "total_mass",
           "cog_erosion", "high_cog_mass", "high_cog_functions", "total_cog_mass",
           "verbosity", "verbosity_flagged_loc", "clone_loc", "trivial_wrappers",
           "total_functions", "total_loc")
RATIOS = {"erosion", "cog_erosion", "verbosity"}
EXCLUDE = {".git", ".worktrees", ".audit", "__pycache__", ".venv"}


class CheckerError(ValueError):
    pass


def checker_env() -> dict[str, str]:
    return {k: os.environ[k] for k in ("PATH", "HOME", "UV_CACHE_DIR", "XDG_CACHE_HOME") if k in os.environ}


def validate_source(tree: Path, files: dict[str, str]) -> None:
    if not files:
        return
    if f"{sys.version_info.major}.{sys.version_info.minor}" == CHECKER_PYTHON:
        for filename in files:
            ast.parse((tree / filename).read_bytes(), filename=filename)
        return
    try:
        process = subprocess.run(
            ["uv", "run", "--offline", "--no-project", "--python", CHECKER_PYTHON, "--",
             "python", "-I", "-c", """
import ast
import json
import sys
from pathlib import Path

try:
    for filename in json.load(sys.stdin):
        ast.parse(Path(filename).read_bytes(), filename=filename)
except (OSError, ValueError, SyntaxError, RecursionError) as exc:
    print(exc, file=sys.stderr)
    sys.exit(65)
"""],
            input=json.dumps(list(files)).encode(), cwd=tree, capture_output=True,
            timeout=120, check=False, env=checker_env())
    except (OSError, subprocess.SubprocessError) as exc:
        raise CheckerError(str(exc)) from exc
    if process.returncode == 65:
        raise SyntaxError(process.stderr.decode(errors="replace").strip())
    if process.returncode:
        raise CheckerError(process.stderr.decode(errors="replace").strip())


def inventory(root: Path, dest: Path, omit: frozenset[str]) -> dict[str, Any]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("expected a real snapshot directory")
    files: dict[str, str] = {}
    tests: dict[str, str] = {}
    excluded: list[str] = []
    if dest.resolve().is_relative_to(root.resolve()):
        raise ValueError("temporary workspace must be outside the measured tree")
    dest.mkdir()

    def failed(error: OSError) -> None:
        raise error

    for directory, dirs, names in os.walk(root, onerror=failed):
        parent = Path(directory)
        for name in list(dirs):
            if name in EXCLUDE or (parent / name).relative_to(root).as_posix() in omit:
                dirs.remove(name)
                excluded.append((parent / name).relative_to(root).as_posix() + "/")
            elif (parent / name).is_symlink():
                raise ValueError("directory link in snapshot")
        for name in names:
            path = parent / name
            rel = path.relative_to(root)
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"non-regular file: {rel}")
            if path.suffix != ".py":
                excluded.append(rel.as_posix())
                continue
            data = path.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            if ("tests" in rel.parts or "test" in rel.parts or name.startswith("test_")
                    or name.endswith("_test.py") or name == "conftest.py"):
                tests[rel.as_posix()] = digest
                continue
            files[rel.as_posix()] = digest
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            (dest / rel).write_bytes(data)
    validate_source(dest, files)
    digest = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
    return {"source_sha256": digest, "source": files, "tests": tests, "excluded": sorted(excluded)}


def score(tree: Path, count: int) -> dict[str, float]:
    try:
        return _score(tree, count)
    except (OSError, subprocess.SubprocessError, ValueError, OverflowError) as exc:
        raise CheckerError(str(exc)) from exc


def _score(tree: Path, count: int) -> dict[str, float]:
    process = subprocess.run(
        ["uvx", "--offline", "--python", CHECKER_PYTHON, CHECKER, "check",
         "--report", "--include-all", str(tree.resolve())],
        cwd=tree.parent, capture_output=True, timeout=120, check=True,
        env=checker_env())
    metrics = strict_json_loads(process.stdout)
    if not isinstance(metrics, dict) or type(metrics.get("files_scanned")) is not int or metrics["files_scanned"] != count:
        raise ValueError("checker did not cover the selected files")
    for key in METRICS:
        value = metrics.get(key)
        if type(value) not in (float, int) or not math.isfinite(value) or value < 0 or (key in RATIOS and value > 1):
            raise ValueError(f"invalid or missing metric: {key}")
    return {k: metrics[k] for k in METRICS}


def compare(before: Path, after: Path, omit: frozenset[str] = frozenset()) -> dict[str, Any]:
    if any(not d or d == "." or Path(d).is_absolute() or ".." in Path(d).parts or Path(d).as_posix() != d for d in omit):
        raise ValueError("excluded directories must be relative paths")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        a, b = inventory(before, root / "before", omit), inventory(after, root / "after", omit)
        report: dict[str, Any] = {"checker": CHECKER, "language": "python",
                                  "before": a, "after": b, "correctness": "not_measured",
                                  "omit_dirs": sorted(omit), "attribution": "not_established"}
        for group in ("source", "tests"):
            report[group + "_changed"] = sorted(k for k in a[group].keys() | b[group].keys()
                                                if a[group].get(k) != b[group].get(k))
        if not b["source"]:
            return dict(report, status="source_removed" if a["source"] else "no_python", delta=None)
        if not a["source"]:
            b["metrics"] = score(root / "after", len(b["source"]))
            return dict(report, status="new_source", delta=None)
        if not report["source_changed"]:
            return dict(report, status="unchanged_source", delta=None)
        left = a["metrics"] = score(root / "before", len(a["source"]))
        right = b["metrics"] = score(root / "after", len(b["source"]))
        return dict(report, status="measured", delta={k: right[k] - left[k] for k in METRICS if k not in RATIOS})


def from_run(fixtures: Path, run: Path, omit: frozenset[str] = frozenset()) -> dict[str, Any]:
    artifact = observe_artifact_set(run, declared_contract_version=1)
    if workspace_changes_state(run, artifact) is not WorkspaceChangesState.CAPTURED:
        raise ValueError("complete committed workspace capture required")
    capture = load_workspace_changes(run)
    meta = strict_json_loads((run / "metadata.json").read_bytes())
    if not isinstance(meta, dict) or not isinstance(capture, CapturedChanges) or meta.get("provider_response_complete") is not True:
        raise ValueError("incomplete attempt")
    if any(not isinstance(c.evidence, InPatch) or c.path.startswith("skills/") for c in capture.changes):
        raise ValueError("only textual product and test changes are supported")
    if fixtures.is_symlink() or not fixtures.is_dir() or any(
            p.is_symlink() or not p.is_file() for p in fixtures.iterdir()):
        raise ValueError("supply only the original flat input files")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        tree = root / "work"
        shutil.copytree(fixtures, tree / "inputs")
        if skill_tree_hash(tree / "inputs") != meta.get("fixture_tree_hash"):
            raise ValueError("fixture tree does not match the recorded run")
        baseline = snapshot_workspace(tree, root / "base")
        if not isinstance(baseline, WorkspaceBaseline):
            raise OSError("cannot capture fixture baseline")
        if capture.patch_sha256:
            patch = (run / "candidate.patch").read_bytes()
            if hashlib.sha256(patch).hexdigest() != capture.patch_sha256:
                raise ValueError("patch changed since capture")
            subprocess.run(["git", "apply", "--no-index", "--whitespace=nowarn", "-"],
                           input=patch, cwd=tree, check=True, capture_output=True,
                           env={"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1",
                                "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CEILING_DIRECTORIES": str(root)}, timeout=15)
        (root / "capture").mkdir()
        actual = capture_workspace_changes(baseline, tree, root / "capture")
        if not isinstance(actual, CapturedChanges) or actual.changes != capture.changes or actual.patch_sha256 != capture.patch_sha256:
            raise ValueError("replayed edits disagree with capture")
        report = compare(baseline.shadow, tree, omit)
        report["attempt"] = {k: meta.get(k) for k in ("case_id", "variant", "run_number", "model",
                                                       "host_cli", "answer_task_sha256", "fixture_tree_hash")}
        return report


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--omit-dir", action="append", default=[], help="relative fixture directory to exclude on both sides")
    parser.add_argument("before")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("after", nargs="?")
    target.add_argument("--run")


def quality_delta(args: argparse.Namespace) -> int:
    omit = frozenset(args.omit_dir)
    try:
        result = from_run(Path(args.before), Path(args.run), omit) if args.run else compare(Path(args.before), Path(args.after), omit)
    except (OSError, ValueError, SyntaxError, RecursionError, subprocess.SubprocessError) as exc:
        status = "checker_unavailable" if isinstance(exc, CheckerError) else "unmeasurable_input"
        print(json.dumps({"status": status, "delta": None, "error": str(exc)}))
        return 2
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return 0 if result["status"] == "measured" else 3
