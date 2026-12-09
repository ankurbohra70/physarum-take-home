import errno
import logging
import os
import subprocess
from pathlib import Path
from time import sleep


logger = logging.getLogger(__name__)


class GitError(RuntimeError):
    pass


def git(
    workspace: Path, *arguments: str, input_text: str | None = None, check: bool = True,
) -> subprocess.CompletedProcess[str]:
    environment = {
        name: value for name, value in os.environ.items() if not name.upper().startswith(("GIT_", "PHYSARUM_"))
    }
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    command = [
        "git", "-c", "protocol.allow=never", "-c", "protocol.file.allow=always",
        "-c", "core.hooksPath=.git/no-hooks", "-c", "user.name=Physarum demo",
        "-c", "user.email=demo@example.invalid", "-C", str(workspace), *arguments,
    ]
    completed = subprocess.run(command, env=environment, input=input_text, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=30)
    if check and completed.returncode:
        logger.warning("git %s failed: %s", arguments[0], completed.stderr.strip())
        raise GitError(f"Git {arguments[0]} failed")
    return completed


def retain_commit(workspace: Path, repository: Path, sha: str, *refs: str) -> None:
    bundle = str(workspace.parent / "publish.bundle")
    git(workspace, "bundle", "create", bundle, "HEAD")
    git(repository, "bundle", "unbundle", bundle)
    # Require each destination to be absent before writing any of the refs.
    commands = "".join(f"create {ref}\0{sha}\0" for ref in refs)
    git(repository, "update-ref", "--stdin", "-z", input_text=commands)


def verify_seeded_repository(repository: Path, ref: str) -> None:
    result = git(repository, "--git-dir=.", "rev-parse", "--is-bare-repository", "--verify", f"{ref}^{{commit}}")
    if not result.stdout.startswith("true\n"):
        raise GitError("Expected a seeded bare repository")


def publish_seeded_repository(staged: Path, repository: Path, ref: str) -> None:
    """Publish a fully seeded bare repository with a same-filesystem rename."""
    staged = staged.resolve()
    repository = repository.parent.resolve() / repository.name
    if not staged.is_relative_to(repository.parent) or staged == repository:
        raise ValueError("Stage the repository under the destination directory's parent")

    for delay in (0.05, 0.1, 0.2, 0.4, 0.8, None):
        try:
            staged.rename(repository)
            return
        except OSError as exc:
            retryable = getattr(exc, "winerror", None) in (5, 32, 33)
            collision = isinstance(exc, FileExistsError) or exc.errno == errno.ENOTEMPTY
            if not (retryable or collision):
                raise
            if repository.is_dir():
                verify_seeded_repository(repository, ref)
                return
            # Access denied can be a transient Windows handle or a permanent ACL error.
            if not retryable or delay is None:
                raise
            sleep(delay)
