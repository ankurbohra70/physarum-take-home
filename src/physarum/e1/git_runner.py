import logging
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory

from physarum.config import Settings
from physarum.e1 import demo
from physarum.e1.model import ClaimedAttempt, PublishedCommit, Recipe, RunResult
from physarum.e1.verify_orders import PASS_RECEIPT
from physarum.local_git import GitError, git, publish_seeded_repository, retain_commit, verify_seeded_repository


logger = logging.getLogger(__name__)
MAIN_REF = "refs/heads/main"
ORDERS_CHECKS = Path(__file__).with_name("verify_orders.py").resolve()


def init_demo(settings: Settings) -> Path:
    """Create a local bare origin with a seeded main branch, without resetting an existing one."""
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    if settings.repository.exists():
        verify_seeded_repository(settings.repository, MAIN_REF)
        return settings.repository
    with TemporaryDirectory(dir=settings.data_dir, prefix="seed-") as temporary:
        staging = Path(temporary)
        origin, checkout = staging / "origin.git", staging / "checkout"
        git(staging, "init", "--bare", "--template=", "--initial-branch=main", str(origin.resolve()))
        git(staging, "init", "--template=", "--initial-branch=main", str(checkout.resolve()))
        demo.seed(checkout)
        git(checkout, "add", "--all")
        git(checkout, "commit", "-m", "Seed the orders demo")
        sha = git(checkout, "rev-parse", "HEAD").stdout.strip()
        retain_commit(checkout.resolve(), origin, sha, MAIN_REF)
        publish_seeded_repository(origin, settings.repository, MAIN_REF)
    return settings.repository


class GitRunner:
    def __init__(self, settings: Settings) -> None:
        self.repository = settings.repository.resolve()
        self.workspaces = settings.workspaces.resolve()

    def _checkout(self, workspace: Path, claim: ClaimedAttempt) -> str:
        git(workspace, "init", "--template=")
        objects = self.repository / "objects"
        if not objects.is_dir():
            raise GitError("Demo repository is missing. Run init-demo first.")
        # Borrow immutable objects while keeping refs, index and new objects private to this attempt.
        (workspace / ".git/objects/info/alternates").write_bytes((objects.as_posix() + "\n").encode())
        sha = claim.base_sha or git(self.repository, "rev-parse", "--verify", MAIN_REF).stdout.strip()
        checkout = git(workspace, "checkout", "--detach", sha, check=False)
        if checkout.returncode:
            logger.warning("Could not check out %s: %s", sha, checkout.stderr.strip())
            raise GitError("Verified prerequisite commit is unavailable" if claim.base_sha else "Demo main checkout failed")
        return git(workspace, "rev-parse", "HEAD").stdout.strip()

    def run(self, claim: ClaimedAttempt, before_publish: Callable[[], bool]) -> RunResult:
        started_sha = None
        checked_sha = None
        checks_passed = None
        try:
            self.workspaces.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=self.workspaces, prefix=f"{claim.attempt_id}-") as temporary:
                root = Path(temporary)
                workspace = root / "edit"
                workspace.mkdir()
                started_sha = self._checkout(workspace, claim)
                demo.apply_recipe(workspace, claim.recipe)
                git(workspace, "add", "--all")
                git(workspace, "commit", "-m", f"{claim.recipe} ({claim.attempt_id})")
                sha = git(workspace, "rev-parse", "HEAD").stdout.strip()

                verification = root / "verify"
                git(workspace, "worktree", "add", "--detach", str(verification), sha)
                checked_sha = git(verification, "rev-parse", "HEAD").stdout.strip()
                arguments = [sys.executable, "-B", str(ORDERS_CHECKS)]
                if claim.recipe == Recipe.ADD_ENDPOINT:
                    arguments.append("--endpoint")
                environment = {
                    name: value for name, value in os.environ.items() if not name.upper().startswith("PHYSARUM_")
                }
                checked = subprocess.run(
                    arguments, cwd=verification, env=environment,
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                )
                checks_passed = checked.returncode == 0 and checked.stdout.splitlines()[-1:] == [PASS_RECEIPT]
                if not checks_passed:
                    logger.warning("Verification failed for attempt %s:\n%s", claim.attempt_id, checked.stderr)
                    return RunResult(started_sha, checked_sha=checked_sha, checks_passed=False,
                                     error="Configured checks failed")
                if not before_publish():
                    return RunResult(started_sha, checked_sha=checked_sha, checks_passed=True,
                                     error="Worker no longer owns the claim")

                # Refs belong to this attempt only and an existing ref cannot be replaced.
                published = PublishedCommit.for_attempt(claim.attempt_id, sha)
                retain_commit(workspace, self.repository, sha, published.branch_ref, published.retained_ref)
                return RunResult(started_sha, published, checked_sha, True)
        except GitError as exc:
            reason = str(exc)
        except subprocess.TimeoutExpired:
            reason = "Git or verification command timed out"
        except OSError:
            logger.exception("Workspace or subprocess error for attempt %s", claim.attempt_id)
            reason = "Could not use the local workspace or execute a command"
        return RunResult(started_sha, checked_sha=checked_sha, checks_passed=checks_passed, error=reason)
