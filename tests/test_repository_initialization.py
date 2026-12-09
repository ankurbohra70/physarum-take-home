from collections.abc import Callable
from errno import EACCES
from pathlib import Path

import pytest

from physarum import local_git
from physarum.config import Settings
from physarum.e1.git_runner import init_demo
from physarum.e5.ci_git import initialize


@pytest.fixture(params=["orders", "ci"])
def seed_repository(tmp_path: Path, request: pytest.FixtureRequest) -> tuple[Path, Callable[[], object]]:
    if request.param == "orders":
        settings = Settings(data_dir=tmp_path)
        return settings.repository, lambda: init_demo(settings)
    repository = tmp_path / "ci.git"
    return repository, lambda: initialize(repository)


def test_seeded_repository_retries_a_transient_windows_rename_lock(
    seed_repository: tuple[Path, Callable[[], object]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository, seed = seed_repository
    rename = Path.rename
    attempted_shas = []
    delays = []

    def locked_once(source: Path, target: Path) -> Path:
        if Path(target) != repository:
            return rename(source, target)
        assert not repository.exists()
        staged = local_git.git(source, "--git-dir=.", "rev-parse", "--verify", "refs/heads/main^{commit}")
        attempted_shas.append(staged.stdout.strip())
        if len(attempted_shas) == 1:
            error = PermissionError(EACCES, "simulated transient rename failure", str(source))
            error.winerror = 5
            raise error
        return rename(source, target)

    monkeypatch.setattr(Path, "rename", locked_once)
    monkeypatch.setattr(local_git, "sleep", delays.append)
    seed()

    published = local_git.git(repository, "--git-dir=.", "rev-parse", "--verify", "refs/heads/main^{commit}")
    assert attempted_shas == [published.stdout.strip()] * 2
    assert delays == [0.05]


@pytest.mark.parametrize("winerror, expected_delays", [(5, [0.05, 0.1, 0.2, 0.4, 0.8]), (None, [])])
def test_permanent_rename_permissions_surface(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, winerror: int | None, expected_delays: list[float],
) -> None:
    staged = tmp_path / "staging" / "origin.git"
    staged.mkdir(parents=True)
    repository = tmp_path / "orders.git"
    error = PermissionError(EACCES, "simulated permanent permission error", str(staged))
    if winerror is not None:
        error.winerror = winerror
    attempted = []
    delays = []

    def denied(source: Path, target: Path) -> Path:
        attempted.append((source, target))
        raise error

    monkeypatch.setattr(Path, "rename", denied)
    monkeypatch.setattr(local_git, "sleep", delays.append)
    with pytest.raises(PermissionError) as raised:
        local_git.publish_seeded_repository(staged, repository, "refs/heads/main")

    assert raised.value is error
    assert attempted == [(staged, repository)] * (len(expected_delays) + 1)
    assert delays == expected_delays
    assert staged.is_dir() and not repository.exists()


def test_existing_unseeded_directory_is_not_accepted(seed_repository: tuple[Path, Callable[[], object]]) -> None:
    repository, seed = seed_repository
    repository.mkdir()
    marker = repository / "untouched.txt"
    marker.write_text("existing data", encoding="utf-8")

    with pytest.raises(local_git.GitError):
        seed()

    assert marker.read_text(encoding="utf-8") == "existing data"
