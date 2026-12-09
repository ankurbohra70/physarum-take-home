import re
from pathlib import Path
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory

from physarum.e5.model import Claim, DefinitiveFailure, OutcomeUnknown, ReviewRequired, WorkflowPatch
from physarum.local_git import git, publish_seeded_repository, retain_commit, verify_seeded_repository


WORKFLOW_PATH = ".github/workflows/ci.yml"
TARGET_REF = "refs/heads/main"
WORKFLOW = """\
name: CI demo
on: workflow_dispatch
jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - run: echo Demo fixture
"""


def initialize(repository: Path) -> None:
    repository = repository.resolve()
    repository.parent.mkdir(parents=True, exist_ok=True)
    if repository.exists():
        verify_seeded_repository(repository, TARGET_REF)
        return
    with TemporaryDirectory(dir=repository.parent, prefix="ci-seed-") as temporary:
        root = Path(temporary)
        origin, checkout = root / "origin.git", root / "checkout"
        git(root, "init", "--template=", "--object-format=sha1", "--initial-branch=main", "--bare", str(origin))
        git(root, "init", "--template=", "--object-format=sha1", "--initial-branch=main", str(checkout))
        workflow = checkout / WORKFLOW_PATH
        workflow.parent.mkdir(parents=True)
        workflow.write_bytes(WORKFLOW.encode("utf-8"))
        git(checkout, "add", "--", WORKFLOW_PATH)
        git(checkout, "commit", "-m", "Seed the local CI demo")
        retain_commit(checkout, origin, git(checkout, "rev-parse", "HEAD").stdout.strip(), TARGET_REF)
        publish_seeded_repository(origin, repository, TARGET_REF)


class WorkflowRepository:
    def __init__(self, repository: Path) -> None:
        self.repository = repository.resolve()

    def _contains(self, ancestor: str, tip: str) -> bool:
        result = git(self.repository, "merge-base", "--is-ancestor", ancestor, tip, check=False)
        if result.returncode not in (0, 1):
            raise OutcomeUnknown("Git could not determine the branch ancestry")
        return result.returncode == 0

    def _tip(self, ref: str) -> str:
        symbolic = git(self.repository, "symbolic-ref", "-q", ref, check=False)
        if symbolic.returncode == 0:
            raise ReviewRequired("CI target was replaced with a symbolic ref")
        return git(self.repository, "rev-parse", "--verify", ref).stdout.strip()

    def prepare(self, claim: Claim, payload: WorkflowPatch, digest: str) -> str:
        if self._tip(payload.target_ref) != payload.base_sha:
            raise DefinitiveFailure("CI base changed before preparation. Request a new approval.")
        with TemporaryDirectory(dir=self.repository.parent, prefix=f"prepare-{claim.action_id}-") as temporary:
            root = Path(temporary)
            workspace = root / "edit"
            git(root, "init", "--template=", "--object-format=sha1", str(workspace))
            (workspace / ".git/objects/info/alternates").write_bytes(
                ((self.repository / "objects").as_posix() + "\n").encode("utf-8"),
            )
            # Use only the index. The reviewed patch never runs or writes files into a shared checkout.
            git(workspace, "read-tree", payload.base_sha)
            if not git(workspace, "ls-files", "--stage", "--", WORKFLOW_PATH).stdout.startswith("100644 "):
                raise DefinitiveFailure("The reviewed base must contain the regular demo workflow file")
            patch = root / "reviewed.patch"
            patch.write_bytes(payload.patch.encode("utf-8"))
            applied = git(workspace, "apply", "--cached", "--whitespace=nowarn", "--", str(patch), check=False)
            if applied.returncode:
                raise DefinitiveFailure("Reviewed patch could not be applied to the expected base")
            changed = git(workspace, "diff", "--cached", "--no-renames", "--name-only", "-z", payload.base_sha).stdout
            mode = git(workspace, "ls-files", "--stage", "--", WORKFLOW_PATH).stdout
            if changed != WORKFLOW_PATH + "\0" or not mode.startswith("100644 "):
                raise DefinitiveFailure("Patch must modify only the regular demo workflow file")
            tree = git(workspace, "write-tree").stdout.strip()
            sha = git(workspace, "commit-tree", tree, "-p", payload.base_sha,
                      "-m", f"Approved CI action {claim.action_id}", "-m", f"Review digest: {digest}").stdout.strip()
            git(workspace, "update-ref", "HEAD", sha)
            staged_ref = f"refs/physarum/e5/prepared/{claim.action_id}/{claim.token}"
            retain_commit(workspace, self.repository, sha, staged_ref)
            return sha

    def apply(self, action_id: str, payload: WorkflowPatch, sha: str, digest: str) -> dict[str, str | int]:
        if re.fullmatch(r"[0-9a-f]{40}", sha) is None:
            raise ReviewRequired("Stored prepared SHA is invalid")
        commit = git(self.repository, "show", "-s", "--format=%P%x00%B", sha, check=False)
        expected = f"{payload.base_sha}\0Approved CI action {action_id}\n\nReview digest: {digest}"
        if commit.returncode or commit.stdout.strip() != expected:
            raise ReviewRequired("Prepared commit is unavailable or does not match this approved action")

        receipt = {"commit_sha": sha, "target_ref": payload.target_ref, "repository_id": payload.repository_id}
        head = self._tip(payload.target_ref)
        if self._contains(sha, head):
            return receipt
        self._check_base(payload, head)
        try:
            updated = git(self.repository, "update-ref", "--no-deref", payload.target_ref, sha, payload.base_sha,
                          check=False)
            if updated.returncode == 0:
                return receipt
        except (TimeoutExpired, OSError):
            # The ref update may have taken effect before the reply was lost.
            pass
        head = self._tip(payload.target_ref)
        if self._contains(sha, head):
            return receipt
        self._check_base(payload, head)
        raise OutcomeUnknown("Git update outcome is unresolved. The worker will reconcile it again.")

    def _check_base(self, payload: WorkflowPatch, head: str) -> None:
        if head == payload.base_sha:
            return
        if self._contains(payload.base_sha, head):
            raise DefinitiveFailure("CI base advanced without the approved commit. Request a new approval.")
        raise ReviewRequired("CI branch history diverged from the reviewed base")
