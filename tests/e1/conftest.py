import os
from pathlib import Path
import subprocess
import sys
from collections.abc import Callable

import pytest

from physarum.config import Settings
from physarum.e1.service import TaskService
from physarum.e1.store import initialize


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(tmp_path / "e1", owner_tokens={"alice": "alice-test-only", "bob": "bob-test-only"})


@pytest.fixture
def service(settings: Settings) -> TaskService:
    initialize(settings.database)
    return TaskService(settings.database, settings.lease_seconds)


@pytest.fixture
def worker_env(settings: Settings) -> dict[str, str]:
    env = {**os.environ, "PHYSARUM_DATA_DIR": str(settings.data_dir)}
    paths = [str(Path("src").resolve()), *env.get("PYTHONPATH", "").split(os.pathsep)]
    env["PYTHONPATH"] = os.pathsep.join(path for path in paths if path)
    return env


@pytest.fixture
def worker_cli(worker_env: dict[str, str]) -> Callable[..., subprocess.CompletedProcess[str]]:
    def call(*args: str) -> subprocess.CompletedProcess[str]:
        completed = subprocess.run([sys.executable, "-B", "-m", "physarum.e1.worker", *args],
                                   env=worker_env, capture_output=True, text=True, timeout=40)
        assert completed.returncode == 0, completed.stderr
        return completed

    return call
