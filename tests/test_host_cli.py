import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import run_cli, write_with_skill_task


class HostCliTests(unittest.TestCase):
    def test_host_process_and_captured_edit(self):
        for host, command in (("claude-code", "claude"), ("codex", "codex"), ("grok", "grok"),
                              ("fx", "fx"), ("hermes", "hermes"), ("pi", "pi")):
            with self.subTest(host=host), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                manifest, tasks, run_dir = write_with_skill_task(root, references={"references/adapter.txt": "fixture"})
                code, _, err = run_cli("prepare", manifest, "--out", tasks)
                self.assertEqual(code, 0, err)
                self.assertIn('"without_skill"', tasks.read_text())
                provider = ("--host-provider", "local-test") if host in ("fx", "pi", "hermes") else ()
                stub = root / command
                stub.write_text(f"""#!{sys.executable}
import os, sys
from pathlib import Path
assert os.environ['HOME'] == {td!r}
assert os.environ['CODEX_HOME'] == {str(root / 'profile')!r}
assert 'Task prompt:' in sys.argv[-1]
assert sys.argv[sys.argv.index('--model') + 1] == 'test-model'
assert list(Path('skills').rglob('references/adapter.txt'))
if {bool(provider)}:
    assert sys.argv[sys.argv.index('--provider') + 1] == 'local-test'
else:
    assert '--provider' not in sys.argv
Path('receipt').write_text('done')
print('verified')
""")
                stub.chmod(0o755)
                with patch.dict(os.environ, PATH=td, HOME=td, CODEX_HOME=str(root / 'profile')):
                    code, _, err = run_cli("run-subagent", "--tasks", tasks, "--runs", root / "runs",
                                           "--model", "test-model", "--host-cli", host, *provider)
                self.assertEqual(code, 0, err)
                run = root / "runs" / run_dir
                self.assertEqual((run / "output.md").read_text().strip(), "verified")
                self.assertFalse(list((root / "runs").rglob("without_skill")))
                meta = json.loads((run / "metadata.json").read_text())
                self.assertEqual(meta["host_cli"], host)
                self.assertEqual(meta.get("host_provider"), "local-test" if provider else None)
                self.assertIn("receipt", (run / "workspace-changes.json").read_text())
                self.assertFalse((root / "profile").exists())

    def test_explicit_off_overrides_strict_replay_environment(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, tasks, run_dir = write_with_skill_task(root)
            stub = root / "codex"
            stub.write_text("#!/bin/sh\necho verified\n")
            stub.chmod(0o755)
            with patch.dict(os.environ, PATH=td, SKILL_BENCHMARK_TOOL_REPLAY="strict"):
                code, _, err = run_cli("run-subagent", "--tasks", tasks, "--runs", root / "runs",
                                       "--host-cli", "codex", "--model", "test-model", "--tool-replay", "off")
            self.assertEqual(code, 0, err)
            run = root / "runs" / run_dir
            self.assertEqual((run / "output.md").read_text().strip(), "verified")
            self.assertEqual(json.loads((run / "metadata.json").read_text())["tool_replay_mode"], "off")
            self.assertFalse((run / "tool-replay.json").exists())

    def test_failed_login_never_becomes_an_answer(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, tasks, run_dir = write_with_skill_task(root)
            stub = root / "codex"
            stub.write_text("#!/bin/sh\necho plausible-reply\necho private-error >&2\nexit 9\n")
            stub.chmod(0o755)
            with patch.dict(os.environ, PATH=td):
                run_cli("run-subagent", "--tasks", tasks, "--runs", root / "runs", "--host-cli", "codex", "--model", "test-model")
            run = root / "runs" / run_dir
            self.assertFalse(json.loads((run / "metadata.json").read_text())["provider_response_complete"])
            for file in run.rglob("*"):
                if file.is_file():
                    for value in (b"plausible-reply", b"private-error"):
                        self.assertNotIn(value, file.read_bytes())
