import json
import os
from dataclasses import dataclass, field
from math import isfinite
from pathlib import Path

from physarum.config import Settings


def _scopes(variable: str) -> dict[str, frozenset[str]]:
    value = json.loads(os.environ.get(variable, "{}"))
    if not isinstance(value, dict) or any(
        not isinstance(scopes, list) or any(not isinstance(scope, str) or not scope for scope in scopes)
        for scopes in value.values()
    ):
        raise ValueError(f"{variable} must map principals to lists of resource scopes")
    return {owner: frozenset(scopes) for owner, scopes in value.items()}


@dataclass(frozen=True)
class ApprovalSettings:
    directory: Path
    proposers: dict[str, frozenset[str]] = field(default_factory=dict)
    reviewers: dict[str, frozenset[str]] = field(default_factory=dict)
    approval_seconds: float = 900
    lease_seconds: float = 30
    poll_seconds: float = 0.5

    def __post_init__(self) -> None:
        if any(not isfinite(value) or value <= 0 for value in (
            self.approval_seconds, self.lease_seconds, self.poll_seconds,
        )):
            raise ValueError("E5 approval, lease and polling intervals must be finite and positive")

    @classmethod
    def from_env(cls, settings: Settings) -> "ApprovalSettings":
        return cls(
            Path(os.environ.get("PHYSARUM_E5_DATA_DIR", str(settings.data_dir / "e5"))),
            proposers=_scopes("PHYSARUM_E5_PROPOSERS"), reviewers=_scopes("PHYSARUM_E5_REVIEWERS"),
            approval_seconds=float(os.environ.get("PHYSARUM_E5_APPROVAL_SECONDS", "900")),
            lease_seconds=settings.lease_seconds, poll_seconds=settings.poll_seconds,
        )

    @property
    def database(self) -> Path:
        return self.directory / "approvals.sqlite3"

    @property
    def provider_database(self) -> Path:
        return self.directory / "provider.sqlite3"

    @property
    def repository(self) -> Path:
        return self.directory / "ci.git"
