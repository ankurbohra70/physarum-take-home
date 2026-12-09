import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from physarum.e5 import ci_git, refunds
from physarum.e5.config import ApprovalSettings
from physarum.e5.model import Proposal
from physarum.e5.store import initialize
from physarum.local_git import git


SCOPES = frozenset({"refund:demo-account", "ci:ci-demo"})


@pytest.fixture
def approval_settings(tmp_path: Path) -> ApprovalSettings:
    settings = ApprovalSettings(
        tmp_path / "e5", proposers={"alice": SCOPES},
        reviewers={"alice": SCOPES, "ravi": SCOPES, "jules": SCOPES, "outsider": frozenset({"refund:other"})},
    )
    initialize(settings.database)
    refunds.initialize(settings.provider_database)
    return settings


@pytest.fixture
def refund() -> Proposal:
    return Proposal.model_validate({"source_ref": "conversation-1", "payload": {
        "kind": "refund.v1", "charge_id": "charge-001", "account_id": "demo-account",
        "currency": "USD", "amount_minor": 5000,
    }})


@pytest.fixture
def ci_proposal(approval_settings: ApprovalSettings) -> Proposal:
    ci_git.initialize(approval_settings.repository)
    base = git(approval_settings.repository, "rev-parse", ci_git.TARGET_REF).stdout.strip()
    return Proposal.model_validate({"source_ref": "coding-task-1", "payload": {
        "kind": "apply_ci_patch.v1", "repository_id": "ci-demo", "target_ref": ci_git.TARGET_REF,
        "base_sha": base, "patch": (
            "diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml\n"
            "--- a/.github/workflows/ci.yml\n+++ b/.github/workflows/ci.yml\n"
            "@@ -1,3 +1,3 @@\n-name: CI demo\n+name: Approved CI demo\n on: workflow_dispatch\n jobs:\n"
        ),
    }})


@pytest.fixture
def process(approval_settings: ApprovalSettings) -> Callable[..., subprocess.CompletedProcess[str]]:
    env = {**os.environ, "PHYSARUM_E5_DATA_DIR": str(approval_settings.directory)}
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(Path("src").resolve()), env.get("PYTHONPATH"))))

    def run(*args: str, expected: int = 0) -> subprocess.CompletedProcess[str]:
        completed = subprocess.run([sys.executable, "-B", *args], env=env, capture_output=True, text=True, timeout=45)
        assert completed.returncode == expected, completed.stderr
        return completed

    return run
