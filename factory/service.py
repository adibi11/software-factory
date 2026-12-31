import fcntl
import logging
import queue
import threading
from pathlib import Path
from contextlib import contextmanager
from tempfile import TemporaryDirectory

from .config import prompt
from .github import GitHub
from .process import Runner
from .sandbox import Sandbox
from .workspace import SECRET, Workspace


@contextmanager
def exclusive(state):
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / "service.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("a factory owns this state directory") from exc
        yield


class Service:
    def __init__(self, cfg, store, stop, github=None, sandbox=Sandbox):
        self.cfg, self.store, self.stop = cfg, store, stop
        self.github = github or GitHub(Runner(stop).run)
        self.sandbox = sandbox
        self.queue = queue.Queue()
        self.pending = set()
        self.guard = threading.Lock()
        self.capacity = threading.BoundedSemaphore(cfg.workers)

    def root(self, key):
        return self.cfg.state / "tasks" / key[0] / str(key[1])

    def recover(self):
        for key in self.store.rows("running"):
            self.sandbox(self.root(key), self.cfg, self.cfg.repos.get(key[0]), Runner(self.stop)).clean()
            self.store.transition(key, "running", "blocked", "Interrupted. Inspect worktree, logs, remote branch and PR.")

    def poll(self):
        for name in self.cfg.repos:
            try:
                for issue in self.github.issues(name):
                    self.store.discover(name, issue["number"])
            except Exception:
                logging.exception("discovery failed for %s", name)
        with self.guard:
            for key in self.store.rows("queued"):
                if key not in self.pending:
                    self.pending.add(key)
                    self.queue.put(key)

    def execute(self, key):
        if not self.store.transition(key, "queued", "running"):
            return
        try:
            name, number = key
            repo = self.cfg.repos[name]
            root = self.root(key)
            root.mkdir(parents=True, exist_ok=False)
            runner = Runner(self.stop, root / "execution.log")
            issue = self.github.issue(*key)
            base = self.github.default(name)
            ws = Workspace(root, repo, number, runner.run)
            ws.create(base, f"https://github.com/{name}.git")
            env = self.sandbox(root, self.cfg, repo, runner)
            task = prompt(self.cfg, repo, issue)
            feedback = ""
            for attempt in range(self.cfg.fixes + 1):
                summary = env.agent(ws.tree, task + feedback)
                files = ws.review()
                try:
                    with TemporaryDirectory(dir=root) as tmp:
                        candidate = Path(tmp) / "candidate"
                        ws.snapshot(candidate)
                        env.validate(candidate)
                    break
                except RuntimeError as exc:
                    if attempt == self.cfg.fixes:
                        raise
                    feedback = "\nUntrusted validation diagnostics. Correct the failure:\n" + str(exc)[-8000:]
            self.github.issue(*key)
            if self.github.default(name) != base:
                raise ValueError("default branch changed while executing")
            if SECRET.search(summary.encode()):
                raise ValueError("suspected secret in implementation report")
            ws.publish()
            self.github.issue(*key)
            url = self.github.draft(name, ws.branch, base, number, issue["title"], files, repo.checks, attempt,
                                    summary or "See the changed-file summary below.")
            self.store.transition(key, "running", "succeeded", url)
            try:
                ws.git("worktree", "remove", "--force", str(ws.tree))
            except Exception:
                logging.exception("retained successful worktree %s", ws.tree)
        except Exception as exc:
            logging.exception("blocked %s", key)
            detail = str(exc)[-8000:].encode("utf-8", "backslashreplace").decode()
            self.store.transition(key, "running", "blocked", detail)

    def worker(self):
        while True:
            key = self.queue.get()
            try:
                if key is None:
                    return
                if not self.stop.is_set():
                    with self.capacity:
                        self.execute(key)
            finally:
                with self.guard:
                    self.pending.discard(key)
                self.queue.task_done()

    def serve(self, once):
        self.recover()
        workers = [threading.Thread(target=self.worker) for _ in range(self.cfg.workers)]
        for worker in workers:
            worker.start()
        try:
            while not self.stop.is_set():
                self.poll()
                if once:
                    self.queue.join()
                    break
                self.stop.wait(self.cfg.poll)
        finally:
            for _ in workers:
                self.queue.put(None)
            for worker in workers:
                worker.join()
