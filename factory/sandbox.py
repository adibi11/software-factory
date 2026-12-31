import hashlib
import json
import os
from pathlib import Path
import time

from .auth import relay_auth


class Sandbox:
    def __init__(self, root, config, repo, runner):
        self.tag = "sf-" + hashlib.sha256(str(root).encode()).hexdigest()[:24]
        self.cfg = config
        self.repo = repo
        self.run = runner.run

    def docker(self, *args, **kw):
        return self.run(["docker", *args], **kw)

    def clean(self):
        # Also works after a crash. Only remove resources with this task's label.
        for kind, types in (("container", ["-a"]), ("network", [])):
            ids = self.docker(kind, "ls", *types, "-q", "--filter", "label=factory.task=" + self.tag,
                              cleanup=True).split()
            if ids:
                self.docker(kind, "rm", *(["-f", "-v"] if kind == "container" else []), *ids, cleanup=True)

    @property
    def label(self):
        return ["--label", "factory.task=" + self.tag]

    def network(self, suffix, *, internal=True):
        name = self.tag + suffix
        options = ["--internal", "-o", "com.docker.network.bridge.gateway_mode_ipv4=isolated"] if internal else []
        self.docker("network", "create", *options, *self.label, name)
        return name

    def agent(self, tree, prompt):
        credentials = relay_auth(self.cfg.timeout)
        auth_flags = [arg for name in credentials for arg in ("-e", name)]
        net = self.network("-agent")
        relay = self.tag + "-relay"
        try:
            outbound = self.network("-uplink", internal=False)
            self.docker("run", "-d", "--name", relay, *self.label, "--network", net, "--network-alias",
                        "inference", "--read-only",
                        "--cap-drop=ALL", "--security-opt=no-new-privileges", *auth_flags,
                        "-v", f"{Path(__file__).with_name('relay.py')}:/relay.py:ro",
                        "python:3.13-alpine", "python", "-B", "/relay.py", env={**os.environ, **credentials})
            self.docker("network", "connect", outbound, relay)
            output = self.job(tree, net, self.cfg.agent_image, [
                "codex", "exec", "--json", "--skip-git-repo-check", "--ephemeral", "--sandbox", "danger-full-access",
                "--model", self.cfg.model, "-c", f'model_reasoning_effort="{self.cfg.effort}"',
                "-c", 'model_provider="factory"', "-c", 'model_providers.factory.name="Factory"',
                "-c", 'model_providers.factory.base_url="http://inference:8080/v1"',
                "-c", 'model_providers.factory.wire_api="responses"', "-",
            ], data=prompt, protect_git=True)
            report = ""
            for line in output.splitlines():
                event = json.loads(line)
                item = event.get("item", {})
                if event.get("type") == "item.completed" and item.get("type") == "agent_message":
                    report = item["text"]
            return report[:3000]
        finally:
            self.clean()

    def job(self, tree, network, image, cmd, *, data=None, variables=(), protect_git=False):
        args = ["run", "--rm", "-i", *self.label, "--network", network, "--read-only",
                "--user", f"{os.getuid()}:{os.getgid()}", "--cap-drop=ALL",
                "--security-opt=no-new-privileges", "--pids-limit", "256", "--memory", "4g",
                "--cpus", "2", "--tmpfs", "/tmp:rw,exec,nosuid,size=1g,mode=1777",
                "-e", "HOME=/tmp", "-e", "CODEX_HOME=/tmp/.codex", "-v", f"{tree}:/work:rw",
                "-w", "/work", *variables]
        if protect_git:
            metadata = tree.parent / "repo.git"
            args += ["-v", f"{tree / '.git'}:/work/.git:ro", "-v", f"{metadata}:{metadata}:ro"]
        return self.docker(*args, "--entrypoint", cmd[0], image, *cmd[1:], data=data,
                           cwd=tree, timeout=self.cfg.timeout)

    def validate(self, tree):
        net = "none"
        variables = []
        try:
            if self.repo.postgres:
                db = self.tag + "-pg"
                self.docker("run", "-d", *self.label, "--name", db, "--network", "none",
                            "--tmpfs", "/var/lib/postgresql/data", "-e", "POSTGRES_PASSWORD=test",
                            "-e", "POSTGRES_DB=factory_test", self.repo.postgres)
                for _ in range(60):
                    try:
                        self.docker("exec", db, "pg_isready", "-h", "127.0.0.1", "-U", "postgres")
                        break
                    except RuntimeError:
                        time.sleep(.5)
                else:
                    raise RuntimeError("isolated PostgreSQL did not become ready")
                net = "container:" + db
                variables = ["-e", "DATABASE_URL=postgresql://postgres:test@127.0.0.1/factory_test"]
            for label, command in self.repo.checks.items():
                try:
                    self.job(tree, net, self.repo.image, command, variables=variables)
                except RuntimeError as exc:
                    raise RuntimeError(f"{label}: {exc}") from exc
        finally:
            self.clean()
