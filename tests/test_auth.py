import base64
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from factory.auth import relay_auth
from factory.relay import upstream_route
from factory.sandbox import Sandbox


class Authentication(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = patch.dict(os.environ, CODEX_HOME=tmp.name, OPENAI_API_KEY="")
        env.start()
        self.addCleanup(env.stop)

    def save_session(self, remaining=3600):
        payload = json.dumps({"exp": time.time() + remaining}).encode()
        token = "test." + base64.urlsafe_b64encode(payload).decode().rstrip("=") + ".test"
        session = {"access_token": token, "account_id": "example", "refresh_token": "host-only"}
        (self.home / "auth.json").write_text(json.dumps({"tokens": session}))
        return token

    def test_key_wins_without_reading_login(self):
        with patch.dict(os.environ, OPENAI_API_KEY="existing"), patch("factory.auth._stored_login",
                                                                       side_effect=AssertionError):
            self.assertEqual(relay_auth(60), {"OPENAI_API_KEY": "existing"})

    def test_session_only_reaches_trusted_relay(self):
        token = self.save_session()
        cfg = Mock(timeout=60, model="test", effort="low", agent_image="test-agent")
        runner = Mock()
        runner.run.return_value = ""
        Sandbox(self.home, cfg, None, runner).agent(self.home, "issue")
        relay = next(call for call in runner.run.call_args_list if "/relay.py" in call.args[0])
        self.assertEqual(relay.kwargs["env"]["FACTORY_CODEX_ACCESS_TOKEN"], token)
        self.assertNotIn("host-only", repr(runner.run.call_args_list))
        for call in runner.run.call_args_list:
            self.assertNotIn(token, call.args[0])
            if call != relay:
                self.assertNotIn(token, repr(call))
        with patch.dict(os.environ, relay.kwargs["env"], clear=True):
            host, path, headers = upstream_route()
        self.assertEqual((host, path), ("chatgpt.com", "/backend-api/codex/responses"))
        self.assertEqual(headers["ChatGPT-Account-ID"], "example")

    def test_native_refresh_and_reload(self):
        self.save_session(-1)
        fresh = ""

        async def refresh(home):
            nonlocal fresh
            self.assertEqual(home, self.home)
            fresh = self.save_session()

        with patch("factory.auth._refresh", side_effect=refresh) as call:
            result = relay_auth(60)
        call.assert_awaited_once()
        self.assertEqual(result["FACTORY_CODEX_ACCESS_TOKEN"], fresh)

    def test_missing_login(self):
        with self.assertRaisesRegex(ValueError, "codex login status"):
            relay_auth(60)

    def test_direct_macos_keychain(self):
        self.save_session()
        data = (self.home / "auth.json").read_bytes()
        (self.home / "auth.json").unlink()
        (self.home / "config.toml").write_text('cli_auth_credentials_store = "keyring"')
        with patch("factory.auth.sys.platform", "darwin"), patch("factory.auth.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, data)) as lookup:
            self.assertEqual(relay_auth(60)["FACTORY_CODEX_ACCOUNT_ID"], "example")
        self.assertIn("Codex Auth", lookup.call_args.args[0])
        self.assertTrue(lookup.call_args.args[0][-2].startswith("cli|"))
