import fnmatch
import os
from pathlib import Path
import re
import stat


SECRET = re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----|(?:gh[pousr]_|github_pat_|sk-(?:proj-)?)[A-Za-z0-9_-]{20,}|AKIA[A-Z0-9]{16}")
RESERVED = {".git", ".github", ".gitmodules", ".gitattributes", ".codex", ".factory",
            ".aws", ".ssh", ".npmrc", ".pypirc", "auth.json", "credentials.json"}


class Workspace:
    def __init__(self, root, repo, number, run):
        self.root = root
        self.repo = repo
        self.branch = f"factory/issue-{number}"
        self.tree = root / "worktree"
        self.db = root / "repo.git"
        self.run = run

    def git(self, *args, checkout=False, log_stdout=True):
        # Ignore host filters, templates, hooks, external diff drivers and repo-local overrides.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1",
                   GIT_AUTHOR_NAME="Software Factory", GIT_COMMITTER_NAME="Software Factory",
                   GIT_AUTHOR_EMAIL="factory@localhost", GIT_COMMITTER_EMAIL="factory@localhost")
        prefix = ["git", "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=!gh auth git-credential",
                  "-c", "core.autocrlf=false", "-c", "core.fsmonitor=false"]
        if checkout:
            prefix += ["--git-dir", str(self.metadata), "--work-tree", str(self.tree)]
        else:
            prefix += ["--git-dir", str(self.db)]
        return self.run([*prefix, *args], env=env, cwd=self.tree if checkout else self.root,
                        log_stdout=log_stdout)

    def create(self, base, url):
        self.git("check-ref-format", "--branch", base)
        self.git("init", "--bare", "--template=", str(self.db))
        self.git("remote", "add", "origin", url)
        remote = "refs/remotes/origin/" + base
        self.git("fetch", "--no-tags", "origin", f"refs/heads/{base}:{remote}")
        self.git("worktree", "add", "-b", self.branch, str(self.tree), remote)
        self.metadata = self.db / "worktrees" / self.tree.name
        self.base = self.git("rev-parse", remote).strip()

    def review(self):
        # Check special files before git reads a candidate blob.
        for folder, dirs, files in os.walk(self.tree):
            for name in files + dirs:
                if name.casefold() == ".git" and Path(folder) != self.tree:
                    raise ValueError("nested Git metadata in worktree")
                mode = (Path(folder) / name).lstat().st_mode
                if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode)):
                    raise ValueError("special file in worktree")
        self.git("add", "-A", "--", ".", checkout=True)
        names = self.git("diff", "--cached", "--no-renames", "--name-only", "-z", self.base, checkout=True)
        paths = names.rstrip("\0").split("\0") if names else []
        if not paths:
            raise ValueError("no changes to publish")
        for name in paths:
            parts = [p.lower() for p in Path(name).parts]
            if (not name.isascii() or any(ord(c) < 32 or ord(c) == 127 for c in name)
                    or any(p in RESERVED or p.startswith(".env") or p.endswith((".pem", ".key")) for p in parts)
                    or not any(fnmatch.fnmatchcase(name, p) for p in self.repo.allowed)):
                raise ValueError(f"unexpected or sensitive path {name!r}")
            entry = self.git("--literal-pathspecs", "ls-files", "-s", "--", name, checkout=True)
            if entry:
                mode, oid, _ = entry.split(maxsplit=2)
                if mode not in ("100644", "100755"):
                    raise ValueError(f"unsupported change type in {name}")
                blob = self.git("cat-file", "blob", oid, log_stdout=False).encode("utf-8", "surrogateescape")
                if b"\0" in blob or SECRET.search(blob):
                    raise ValueError(f"binary or suspected secret in {name}")
        self.git("diff", "--cached", "--check", self.base, checkout=True)
        return self.git("diff", "--cached", "--stat", self.base, checkout=True).strip()

    def snapshot(self, destination):
        destination.mkdir()
        self.git("checkout-index", "--all", f"--prefix={destination}/", checkout=True)

    def publish(self):
        self.git("commit", "-m", f"Implement {self.repo.name} issue {self.branch.split('-')[-1]}", checkout=True)
        ref = "refs/heads/" + self.branch
        # Empty expected OID atomically requires a new remote branch.
        self.git("push", f"--force-with-lease={ref}:", "origin", f"{ref}:{ref}")
