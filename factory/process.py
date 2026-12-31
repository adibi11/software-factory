import os
import signal
import subprocess
import tempfile
import time
from pathlib import Path


class Runner:
    def __init__(self, stop, log=None):
        self.stop = stop
        self.log = log

    def run(self, args, *, cwd=None, data=None, timeout=120, env=None, cleanup=False,
            limit=8_000_000, log_stdout=True):
        env = dict(os.environ if env is None else env)
        env.update(GIT_TERMINAL_PROMPT="0", GH_PROMPT_DISABLED="1", GIT_PAGER="cat")
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err, tempfile.TemporaryFile() as inp:
            if data is not None:
                inp.write(data.encode())
                inp.seek(0)
            if self.stop.is_set() and not cleanup:
                raise InterruptedError("factory stopping")
            proc = subprocess.Popen(args, cwd=cwd, env=env, stdin=inp, stdout=out, stderr=err,
                                    start_new_session=True)
            deadline = time.monotonic() + timeout
            try:
                while proc.poll() is None:
                    if (self.stop.is_set() and not cleanup) or time.monotonic() >= deadline:
                        raise InterruptedError(f"{args[0]} cancelled or timed out")
                    if max(out.tell(), err.tell()) > limit:
                        raise RuntimeError(f"{args[0]} output limit exceeded")
                    time.sleep(.05)
            finally:
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
                if self.log:
                    with Path(self.log).open("ab") as stream:
                        stream.write(f"\n[{args[0]} exit={proc.returncode}]\n".encode())
                        for src in ((out, err) if log_stdout else (err,)):
                            src.seek(0)
                            stream.write(src.read(limit))
            if max(os.fstat(out.fileno()).st_size, os.fstat(err.fileno()).st_size) > limit:
                raise RuntimeError(f"{args[0]} output limit exceeded")
            err.seek(0)
            out.seek(0)
            result = out.read().decode("utf-8", "surrogateescape")
            if proc.returncode:
                diagnostic = (result + err.read().decode(errors="replace"))[-8000:]
                raise RuntimeError(f"{args[0]} exited {proc.returncode}\n{diagnostic}")
            return result
