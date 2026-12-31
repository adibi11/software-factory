from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from factory.cli import main
from factory.config import Config, ROOT
from factory.github import GitHub
from factory.process import Runner
from factory.sandbox import Sandbox
from factory.service import Service, exclusive
from factory.state import Store
from factory.workspace import Workspace


def git(path, *args):
    return subprocess.check_output(["git", "-c", "user.name=Tester", "-c", "user.email=test@local",
                                    "-C", str(path), *args], text=True).strip()


class Workflow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.origin = self.root / "remote.git"
        self.primary = self.root / "primary"
        git(self.root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        git(self.root, "init", "-q", "-b", "main", str(self.primary))
        (self.primary / "AGENTS.md").write_text("product context")
        git(self.primary, "add", ".")
        git(self.primary, "commit", "-qm", "first")
        git(self.primary, "remote", "add", "origin", str(self.origin))
        git(self.primary, "push", "-q", "origin", "main")
        (self.primary / "latest").write_text("latest revision")
        git(self.primary, "add", ".")
        git(self.primary, "commit", "-qm", "update")
        git(self.primary, "push", "-q", "origin", "main")
        (self.primary / "latest").write_text("private local edit")
        self.cfg = Config(ROOT / "config/config.example.yaml")
        self.cfg.state = self.root
        self.cfg.fixes = 1
        self.cfg.workers = 3
        self.repo = next(iter(self.cfg.repos))
        self.key = (self.repo, 7)
        self.store = Store(self.root / "tasks.sqlite")
        self.stop = threading.Event()
        self.prs, self.prompts = [], []
        self.item = dict(number=7, state="open", labels=[{"name": "agent-ready"}], title="Add feature",
                         body="Acceptance criteria: return OK. See #3.", html_url="local-issue")
        self.gh = GitHub(self.fake_gh)
        self.mock = self.root / "codex"
        self.mock.write_text("#!/usr/bin/env python3\n" + """
import sys
from pathlib import Path
p = sys.stdin.read()
assert Path('AGENTS.md').read_text() == 'product context'
assert Path('latest').read_text() == 'latest revision'
Path('src').mkdir(exist_ok=True)
Path('src/result').write_text('ok' if 'needs correction' in p else 'pending')
print('{"type":"item.completed","item":{"type":"agent_message","text":"Implemented the issue result."}}')
""")
        self.mock.chmod(0o755)
        original = Workspace.create
        replacer = patch.object(Workspace, "create", lambda ws, base, url: original(ws, base, str(self.origin)))
        replacer.start()
        self.addCleanup(replacer.stop)
        case = self

        class LocalMock(Sandbox):
            def clean(self):
                pass

            def docker(self, *args, **kw):
                if args[0] == "run" and "--entrypoint" in args:
                    index = args.index("--entrypoint")
                    if args[index + 1] == "codex":
                        case.prompts.append(kw["data"])
                        return self.run([str(case.mock), *args[index + 3:]], **kw)
                return ""

            def validate(self, tree):
                self.run([sys.executable, "-c",
                          "from pathlib import Path; assert Path('src/result').read_text() == 'ok', 'needs correction'"],
                         cwd=tree)

        self.svc = Service(self.cfg, self.store, self.stop, self.gh, LocalMock)
        key = patch.dict(os.environ, OPENAI_API_KEY="dummy")
        key.start()
        self.addCleanup(key.stop)

    def fake_gh(self, args, data=None):
        route = args[4]
        if "/issues?" in route:
            return json.dumps([self.item, self.item, dict(self.item, pull_request={})])
        if route.endswith("/issues/7"):
            return json.dumps(self.item)
        if route.endswith("/pulls"):
            self.prs.append(json.loads(data))
            return '{"html_url":"draft-url"}'
        return '{"default_branch":"main"}'

    def test_complete_flow(self):
        self.svc.serve(once=True)
        self.svc.serve(once=True)
        self.assertEqual(self.store.rows("succeeded"), [self.key])
        self.assertEqual(len(self.prs), 1)
        pr = self.prs[0]
        self.assertTrue(pr["draft"])
        self.assertEqual((pr["head"], pr["base"]), ("factory/issue-7", "main"))
        self.assertIn("Closes #7", pr["body"])
        self.assertIn("Correction attempts: 1", pr["body"])
        self.assertIn("Implemented the issue result.", pr["body"])
        self.assertEqual(len(self.prompts), 2)
        for path in self.cfg.instructions.glob("*.md"):
            self.assertIn(path.read_text(), self.prompts[0])
        self.assertIn(self.item["body"], self.prompts[0])
        self.assertEqual(git(self.origin, "show", "factory/issue-7:src/result"), "ok")
        self.assertEqual(git(self.origin, "rev-parse", "factory/issue-7^"), git(self.origin, "rev-parse", "main"))
        self.assertEqual((self.primary / "latest").read_text(), "private local edit")

    def test_failure_preserves_worktree(self):
        self.cfg.fixes = 0
        with self.assertLogs(level="ERROR"):
            self.svc.serve(True)
        self.assertEqual(self.store.rows("blocked"), [self.key])
        self.assertEqual(len(self.prompts), 1)
        self.assertTrue((self.svc.root(self.key) / "worktree/src/result").exists())
        self.assertFalse(self.prs)
        self.assertEqual(git(self.origin, "branch", "--list", "factory/*"), "")

    def test_sensitive_change_blocked(self):
        with self.mock.open("a") as stream:
            stream.write("Path('src/token').write_text('ghp_' + 'x'*32)\n")
        with self.assertLogs(level="ERROR"):
            self.svc.serve(True)
        self.assertEqual(self.store.rows("blocked"), [self.key])
        self.assertEqual(len(self.prompts), 1)
        self.assertFalse(self.prs)
        self.assertEqual(git(self.origin, "branch", "--list", "factory/*"), "")

    def test_withdrawn_approval(self):
        self.svc.poll()
        self.item["labels"] = []
        with self.assertLogs(level="ERROR"):
            self.svc.execute(self.key)
        self.assertEqual(self.store.rows("blocked"), [self.key])
        self.assertFalse(self.prompts)

    def test_atomic_claim_and_recovery(self):
        self.svc.poll()
        with ThreadPoolExecutor(8) as pool:
            wins = list(pool.map(lambda _: self.store.transition(self.key, "queued", "running"), range(20)))
        self.assertEqual(sum(wins), 1)
        self.store.discover(self.repo, 8)
        self.svc.store = Store(self.store.path)
        self.svc.recover()
        self.assertEqual(self.store.rows("queued"), [(self.repo, 8)])
        self.assertEqual(self.store.rows("blocked"), [self.key])
        with exclusive(self.root), self.assertRaises(RuntimeError), exclusive(self.root):
            pass

    def test_default_is_offline(self):
        with patch.object(sys, "argv", ["factory", "--config", str(ROOT / "config/config.example.yaml")]), redirect_stdout(io.StringIO()), patch("subprocess.Popen", side_effect=AssertionError):
            main()

    def test_timeout(self):
        with self.assertRaises(InterruptedError):
            Runner(self.stop).run([sys.executable, "-c", "import time;time.sleep(10)"], timeout=.1)

    def test_existing_remote_branch_is_preserved(self):
        git(self.origin, "branch", "factory/issue-7", "main")
        with self.assertLogs(level="ERROR"):
            self.svc.serve(True)
        self.assertEqual(self.store.rows("blocked"), [self.key])
        self.assertEqual(git(self.origin, "rev-parse", "factory/issue-7"), git(self.origin, "rev-parse", "main"))
        self.assertFalse(self.prs)

    def test_uncertain_pr_response_is_never_replayed(self):
        with patch.object(self.gh, "draft", side_effect=RuntimeError("lost PR response")) as request:
            with self.assertLogs(level="ERROR"):
                self.svc.serve(True)
            self.svc.serve(True)
        request.assert_called_once()
        self.assertEqual(self.store.rows("blocked"), [self.key])
        self.assertEqual(git(self.origin, "show", "factory/issue-7:src/result"), "ok")

    def test_database_commands_only_share_disposable_loopback(self):
        from dataclasses import replace
        from unittest.mock import Mock
        repo = replace(self.cfg.repos[self.repo], postgres="postgres:16-alpine")
        runner = Mock()
        runner.run.return_value = ""
        box = Sandbox(self.root, self.cfg, repo, runner)
        box.validate(self.root)
        commands = [call.args[0] for call in runner.run.call_args_list]
        jobs = [cmd for cmd in commands if "--entrypoint" in cmd]
        self.assertEqual([cmd[cmd.index("--entrypoint") + 1] for cmd in jobs],
                         [argv[0] for argv in repo.checks.values()])
        for cmd in jobs:
            self.assertEqual(cmd[cmd.index("--network") + 1], "container:" + box.tag + "-pg")
            self.assertIn("DATABASE_URL=postgresql://postgres:test@127.0.0.1/factory_test", cmd)
            self.assertNotIn("OPENAI_API_KEY", cmd)
        self.assertIn("none", commands[0])
