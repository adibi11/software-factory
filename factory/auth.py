"""Select inference credentials on the trusted host, outside product checkouts."""
import asyncio
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import tomllib


_refresh_lock = threading.Lock()


def has_api_key():
    return bool(os.environ.get("OPENAI_API_KEY", "").strip())


def _stored_login(home):
    config_path = home / "config.toml"
    config = tomllib.loads(config_path.read_text()) if config_path.is_file() else {}
    mode = config.get("cli_auth_credentials_store", "file")
    if mode in ("auto", "keyring") and sys.platform == "darwin":
        account = "cli|" + hashlib.sha256(os.fsencode(home)).hexdigest()[:16]
        result = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", "Codex Auth", "-a", account, "-w"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=15, cwd="/",
        )
        if result.returncode == 0:
            return json.loads(result.stdout)
        if result.returncode != 44:  # errSecItemNotFound
            raise ValueError("The service account could not unlock the Codex Keychain entry")
    if mode in ("file", "auto") and (home / "auth.json").is_file():
        return json.loads((home / "auth.json").read_bytes())
    raise ValueError("No accessible Codex login. Check codex login status under the factory account "
                     "and its CODEX_HOME. Supported stores are auth.json and the direct macOS Keychain entry.")


def _expires_soon(token, duration):
    # The exp claim is used only to schedule refresh. The upstream authenticates the token.
    try:
        claims = token.split(".")[1]
        payload = json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))
        return float(payload["exp"]) <= time.time() + duration + 60
    except (IndexError, KeyError, ValueError, TypeError):
        return True


async def _refresh(home):
    # Delegate rotation and persistence to the user's CLI. No product prompt or turn is sent.
    proc = await asyncio.create_subprocess_exec(
        "codex", "app-server", "--listen", "stdio://", cwd=home,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )

    async def rpc(number, method, params):
        msg = {"id": number, "method": method, "params": params}
        proc.stdin.write(json.dumps(msg).encode() + b"\n")
        await proc.stdin.drain()
        while line := await proc.stdout.readline():
            reply = json.loads(line)
            if reply.get("id") == number:
                if "error" in reply:
                    break
                return reply["result"]
        raise ValueError("Codex session refresh failed. Check codex login status.")

    try:
        async with asyncio.timeout(30):
            await rpc(1, "initialize", {"clientInfo": {"name": "software_factory", "version": "1"}})
            proc.stdin.write(b'{"method":"initialized"}\n')
            result = await rpc(2, "account/read", {"refreshToken": True})
            if not result.get("account"):
                raise ValueError("No active Codex session after refresh")
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await proc.wait()


def relay_auth(timeout):
    """Return Docker environment names and values for the trusted relay only."""
    if has_api_key():
        return {"OPENAI_API_KEY": os.environ["OPENAI_API_KEY"]}
    home = Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser().resolve()
    with _refresh_lock:
        login = _stored_login(home)
        if login.get("OPENAI_API_KEY") and login.get("auth_mode") in (None, "apikey", "apiKey"):
            return {"OPENAI_API_KEY": login["OPENAI_API_KEY"]}
        tokens = login.get("tokens") or {}
        if not tokens.get("access_token"):
            raise ValueError("No active ChatGPT login. Run codex login under the factory account.")
        if _expires_soon(tokens["access_token"], timeout):
            asyncio.run(_refresh(home))
            tokens = _stored_login(home).get("tokens") or {}
        if not tokens.get("access_token") or not tokens.get("account_id"):
            raise ValueError("Incomplete Codex session. Check codex login status.")
        return {"FACTORY_CODEX_ACCESS_TOKEN": tokens["access_token"],
                "FACTORY_CODEX_ACCOUNT_ID": tokens["account_id"]}
