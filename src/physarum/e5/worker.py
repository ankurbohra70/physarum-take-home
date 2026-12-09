import argparse
import logging
import sqlite3
from subprocess import TimeoutExpired
from threading import Event, Thread
from time import sleep

from physarum.config import Settings
from physarum.e5 import ci_git, refunds
from physarum.e5.config import ApprovalSettings
from physarum.e5.model import Claim, DefinitiveFailure, OutcomeUnknown, Refund, ReviewRequired, State
from physarum.e5.service import ApprovalService
from physarum.e5.store import initialize
from physarum.local_git import GitError


logger = logging.getLogger(__name__)


def _heartbeat(service: ApprovalService, claim: Claim, stop: Event) -> None:
    while not stop.wait(service.settings.lease_seconds / 3):
        try:
            if not service.renew(claim):
                return
        except sqlite3.OperationalError:
            logger.warning("Could not renew E5 claim for action %s", claim.action_id)


def run_once(service: ApprovalService, provider: refunds.RefundProvider, repository: ci_git.WorkflowRepository) -> bool:
    claim = service.claim()
    if claim is None:
        return False
    stop = Event()
    heartbeat = Thread(target=_heartbeat, args=(service, claim, stop), daemon=True)
    heartbeat.start()
    try:
        work = service.work(claim)
        if work is None:
            return True
        if isinstance(work.payload, Refund):
            # A worker can lose its lease after loading. The provider deduplicates the logical action.
            service.finish(claim, State.SUCCEEDED, receipt=provider.refund(claim.action_id, work.payload, work.digest))
        else:
            if work.prepared_sha is None:
                sha = repository.prepare(claim, work.payload, work.digest)
                if not service.record_prepared(claim, sha):
                    return True
                work = service.work(claim)
                if work is None:
                    return True
            if isinstance(work.payload, Refund) or work.prepared_sha is None:
                raise ReviewRequired("Persisted CI continuation no longer matches its prepared commit")
            # The published SHA is immutable across claims. Git compares the protected ref at the write.
            receipt = repository.apply(claim.action_id, work.payload, work.prepared_sha, work.digest)
            service.finish(claim, State.SUCCEEDED, receipt=receipt)
    except DefinitiveFailure as exc:
        service.finish(claim, State.FAILED, reason=str(exc))
    except ReviewRequired as exc:
        service.finish(claim, State.REVIEW_REQUIRED, reason=str(exc))
    except OutcomeUnknown as exc:
        service.defer(claim, str(exc))
    except (GitError, OSError, TimeoutExpired, sqlite3.OperationalError):
        logger.exception("Execution or recovery interrupted for action %s", claim.action_id)
        service.defer(claim, "Effect outcome is unconfirmed. The worker will reconcile it again.")
    finally:
        stop.set()
        heartbeat.join()
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="Local E5 demo fixtures and approval worker")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init-demo", help="Seed the simulated payment provider and local CI repository")
    run = commands.add_parser("run", help="Claim approved actions and reconcile interrupted effects")
    run.add_argument("--once", action="store_true", help="Process at most one action, then exit")
    options = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    settings = ApprovalSettings.from_env(Settings.from_env())
    initialize(settings.database)

    if options.command == "init-demo":
        try:
            refunds.initialize(settings.provider_database)
            ci_git.initialize(settings.repository)
        except (GitError, OSError, TimeoutExpired) as exc:
            parser.exit(1, f"Could not initialize E5 demo: {exc}\n")
        print(settings.directory.resolve())
        return

    service = ApprovalService(settings)
    provider = refunds.RefundProvider(settings.provider_database)
    repository = ci_git.WorkflowRepository(settings.repository)
    try:
        while True:
            worked = run_once(service, provider, repository)
            if options.once:
                return
            if not worked:
                sleep(settings.poll_seconds)
    except KeyboardInterrupt:
        return


if __name__ == "__main__":
    main()
