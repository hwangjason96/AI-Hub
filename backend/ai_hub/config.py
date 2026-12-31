"""Settings, read from the environment. No secrets belong here."""

import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

MODELS = ("claude", "gpt", "gemini")
REPO = Path(__file__).resolve().parents[2]


def find_bwrap(home: Path) -> str:
    """Prefer the system bubblewrap, else the copy that ships with codex."""
    bundled = home / ".codex/packages/standalone/current/codex-resources/bwrap"
    return shutil.which("bwrap") or str(bundled)


@dataclass
class Config:
    host: str | None = None  # exact .ts.net name, served over HTTPS
    port: int = 8787
    allow_localhost: bool = False  # tests only
    home: Path = field(default_factory=Path.home)
    data: Path | None = None
    public: Path = REPO / "frontend/public"
    timeout: float = 300  # seconds per answer, including the one retry
    retry_delay: float = 2
    bwrap: str = ""
    binaries: dict[str, str] = field(default_factory=dict)
    models: dict[str, str] = field(default_factory=dict)

    def __post_init__(self):
        if self.host is not None:
            self.host = self.host.lower()
            if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)*\.ts\.net", self.host):
                raise ValueError("AI_HUB_HOST must be a .ts.net host name")
        if not self.host and not self.allow_localhost:
            raise ValueError("Set AI_HUB_HOST, or AI_HUB_ALLOW_LOCALHOST=1 for tests")
        self.data = self.data or self.home / ".local/share/ai-hub"
        self.bwrap = self.bwrap or find_bwrap(self.home)
        bin_dir = self.home / ".local/bin"
        for model, name in zip(MODELS, ("claude", "codex", "agy")):
            self.binaries.setdefault(model, str(bin_dir / name))

    @classmethod
    def from_env(cls) -> "Config":
        env = os.environ.get
        return cls(
            host=env("AI_HUB_HOST") or None,
            port=int(env("AI_HUB_PORT", "8787")),
            allow_localhost=env("AI_HUB_ALLOW_LOCALHOST") == "1",
            data=Path(env("AI_HUB_DATA")) if env("AI_HUB_DATA") else None,
            timeout=float(env("AI_HUB_TIMEOUT", "300")),
            models={m: v for m in MODELS if (v := env(f"AI_HUB_{m.upper()}_MODEL"))},
        )
