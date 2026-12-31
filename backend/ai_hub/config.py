"""Settings, read from the environment. No secrets belong here."""

import os
import platform
import re
from dataclasses import dataclass, field
from pathlib import Path

MODELS = ("claude", "gpt", "gemini")
REPO = Path(__file__).resolve().parents[2]
BWRAP = "/usr/bin/bwrap"


@dataclass
class Config:
    host: str | None = None  # exact .ts.net name, served over HTTPS
    port: int = 8787
    allow_localhost: bool = False  # tests only
    home: Path = field(default_factory=Path.home)
    data: Path | None = None
    networks: Path | None = None  # one Git repo per project
    public: Path = REPO / "frontend/public"
    timeout: float = 300  # seconds per answer, including the one retry
    task_timeout: float = 1200  # seconds per model call in the Barrack
    test_timeout: float = 120  # seconds for all tests of a project
    train_timeout: float = 90 * 60  # seconds for one training
    score_timeout: float = 15 * 60  # seconds for one scoring
    check_timeout: float = 5 * 60  # seconds until training must report its first loss
    test_venv: Path | None = None  # what project tests can import
    gpu_venv: Path | None = None  # the same for training on the graphics card
    gpu_python: str = "/usr/bin/python3"  # runs the helper that reads the card
    python: str = platform.python_version()
    retry_delay: float = 2
    quick: float = 15  # an error slower than this is not retried
    bwrap: str = BWRAP
    git: str = "/usr/bin/git"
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
        self.networks = self.networks or self.home / "networks"
        self.test_venv = self.test_venv or self.data / "test-venv"
        self.gpu_venv = self.gpu_venv or self.data / "gpu-venv"
        if not Path(self.bwrap).is_file():
            raise ValueError(f"{self.bwrap} is missing. Run: sudo apt install bubblewrap")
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
            networks=Path(env("AI_HUB_NETWORKS")) if env("AI_HUB_NETWORKS") else None,
            test_venv=Path(env("AI_HUB_TEST_VENV")) if env("AI_HUB_TEST_VENV") else None,
            gpu_venv=Path(env("AI_HUB_GPU_VENV")) if env("AI_HUB_GPU_VENV") else None,
            timeout=float(env("AI_HUB_TIMEOUT", "300")),
            models={m: v for m in MODELS if (v := env(f"AI_HUB_{m.upper()}_MODEL"))},
        )
