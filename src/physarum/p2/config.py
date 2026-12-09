import os
from dataclasses import dataclass, field
from math import isfinite
from pathlib import Path
from urllib.parse import urlsplit

from physarum.config import Settings


@dataclass(frozen=True)
class TraceSettings:
    directory: Path
    gateway_token: str = field(default="", repr=False)
    gateway_url: str = "http://127.0.0.1:8001"
    timeout_seconds: float = 3

    def __post_init__(self) -> None:
        origin = urlsplit(self.gateway_url)
        if (origin.scheme != "http" or origin.hostname != "127.0.0.1" or origin.port is None
                or origin.username is not None or origin.path not in ("", "/") or origin.query or origin.fragment):
            raise ValueError("The P2 gateway must be a local HTTP origin at 127.0.0.1 with an explicit port")
        if self.gateway_token and (not self.gateway_token.isascii() or not self.gateway_token.isprintable()
                                   or any(char.isspace() for char in self.gateway_token)):
            raise ValueError("The P2 gateway token must be printable ASCII without whitespace")
        if not isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("The P2 gateway timeout must be positive and finite")

    @classmethod
    def from_env(cls, settings: Settings) -> "TraceSettings":
        return cls(
            Path(os.environ.get("PHYSARUM_P2_DATA_DIR", str(settings.data_dir / "p2"))),
            gateway_token=os.environ.get("PHYSARUM_P2_GATEWAY_TOKEN", ""),
            gateway_url=os.environ.get("PHYSARUM_P2_GATEWAY_URL", "http://127.0.0.1:8001"),
            timeout_seconds=float(os.environ.get("PHYSARUM_P2_TIMEOUT_SECONDS", "3")),
        )

    @property
    def database(self) -> Path:
        return self.directory / "investigation.sqlite3"
