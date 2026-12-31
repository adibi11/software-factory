import argparse
import logging
import os
import signal
import threading

from .config import Config, prompt
from .auth import relay_auth
from .service import Service, exclusive
from .state import Store


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config/config.yaml")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    #Create the prompt and inject it to the configuration
    cfg = Config(args.config)
    for repo in cfg.repos.values():
        prompt(cfg, repo, {})
    if not args.live:
        for repo in cfg.repos.values():
            print(f"Dry run: {repo.name} | validation: {', '.join(repo.checks)}")
        return
    if not cfg.enabled:
        parser.error("--live requires live_enabled: true in trusted configuration")
    try:
        relay_auth(cfg.timeout)
    except (ValueError, OSError, TimeoutError) as exc:
        parser.error(str(exc))
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    with exclusive(cfg.state):
        Service(cfg, Store(cfg.state / "tasks.sqlite"), stop).serve(args.once)


if __name__ == "__main__":
    main()
