import argparse
import logging
import sqlite3
from threading import Event, Thread
from time import sleep

from physarum.config import Settings
from physarum.e1.git_runner import GitError, GitRunner, init_demo
from physarum.e1.model import ClaimedAttempt
from physarum.e1.service import TaskService
from physarum.e1.store import initialize


logger = logging.getLogger(__name__)


def _heartbeat(service: TaskService, claim: ClaimedAttempt, stop: Event) -> None:
    while not stop.wait(service.lease_seconds / 3):
        try:
            if not service.renew(claim):
                return
        except sqlite3.OperationalError:
            logger.exception("Could not renew attempt %s", claim.attempt_id)


def run_once(service: TaskService, runner: GitRunner) -> bool:
    service.recover_expired()
    claim = service.claim()
    if claim is None:
        return False
    stop = Event()
    heartbeat = Thread(target=_heartbeat, args=(service, claim, stop), daemon=True)
    heartbeat.start()
    try:
        result = runner.run(claim, lambda: service.renew(claim))
        if not service.complete(claim, result):
            logger.warning("Discarded result for stale attempt %s", claim.attempt_id)
        elif result.error:
            logger.warning("Attempt %s failed: %s", claim.attempt_id, result.error)
    finally:
        stop.set()
        heartbeat.join()
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="Local E1 demo repository and persistent worker")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init-demo", help="Create the local orders Git repository")
    run = commands.add_parser("run", help="Process durable attempts and recover expired claims")
    run.add_argument("--once", action="store_true", help="Process at most one ready attempt, then exit")
    options = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    settings = Settings.from_env()

    if options.command == "init-demo":
        try:
            print(init_demo(settings).resolve())
        except (GitError, OSError) as exc:
            parser.exit(1, f"Could not initialize demo repository: {exc}\n")
        return

    initialize(settings.database)
    service = TaskService(settings.database, settings.lease_seconds)
    runner = GitRunner(settings)
    try:
        while True:
            worked = run_once(service, runner)
            if options.once:
                return
            if not worked:
                sleep(settings.poll_seconds)
    except KeyboardInterrupt:
        return


if __name__ == "__main__":
    main()
