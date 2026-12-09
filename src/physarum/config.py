import json
import os
from dataclasses import dataclass, field
from math import isfinite
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    data_dir: Path = Path(".local/e1")
    owner_tokens: dict[str, str] = field(default_factory=dict, repr=False)
    lease_seconds: float = 30.0
    poll_seconds: float = 0.5

    def __post_init__(self) -> None:
        if any(not isfinite(value) or value <= 0 for value in (self.lease_seconds, self.poll_seconds)):
            raise ValueError("Worker lease and polling intervals must be positive and finite")
        if not isinstance(self.owner_tokens, dict) or any(
            not isinstance(owner, str) or not owner.strip()
            or not isinstance(token, str) or not token.isascii() or not token.isprintable()
            or not token or any(character.isspace() for character in token)
            for owner, token in self.owner_tokens.items()
        ):
            raise ValueError("PHYSARUM_OWNER_TOKENS must map owner IDs to nonempty ASCII bearer tokens")
        if len(set(self.owner_tokens.values())) != len(self.owner_tokens):
            raise ValueError("Use a distinct bearer token for each owner")

    @classmethod
    def from_env(cls) -> "Settings":
        try:
            tokens = json.loads(os.environ.get("PHYSARUM_OWNER_TOKENS", "{}"))
        except json.JSONDecodeError:
            raise ValueError("PHYSARUM_OWNER_TOKENS must contain a JSON object") from None
        return cls(
            data_dir=Path(os.environ.get("PHYSARUM_DATA_DIR", ".local/e1")),
            owner_tokens=tokens,
            lease_seconds=float(os.environ.get("PHYSARUM_LEASE_SECONDS", "30")),
            poll_seconds=float(os.environ.get("PHYSARUM_POLL_SECONDS", "0.5")),
        )

    @property
    def database(self) -> Path:
        return self.data_dir / "tasks.sqlite3"

    @property
    def repository(self) -> Path:
        return self.data_dir / "orders.git"

    @property
    def workspaces(self) -> Path:
        return self.data_dir / "workspaces"
