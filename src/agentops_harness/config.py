"""Settings. Everything that decides a run is recorded so the run can be replayed."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

def _project_root() -> Path:
    """Where the task files and worlds live, in a checkout or in an installed copy.

    In this repository the package sits at <repo>/src/agentops_harness, so <repo> is two
    levels up and it is the directory that holds fixtures/. In site-packages there is no
    repository around it: two levels up is Lib/, which is nobody's data directory. The
    honest default there is the working directory, because the person running the command
    is the only one who knows where their own world is. AGENTOPS_HOME settles it either
    way, which is what a deployment needs.
    """
    override = os.environ.get("AGENTOPS_HOME")
    if override:
        return Path(override).expanduser().resolve()
    source = Path(__file__).resolve().parents[2]
    if (source / "fixtures").is_dir():
        return source
    return Path.cwd()


PROJECT_ROOT = _project_root()


def _load_dotenv(path: Path | None = None) -> None:
    path = path or (PROJECT_ROOT / ".env")
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


@dataclass
class ModelConfig:
    provider: str = "openai-compatible"
    model: str = "deepseek-chat"
    base_url: str | None = None
    api_key_env: str = "AGENTOPS_API_KEY"
    temperature: float = 0.0
    max_output_tokens: int = 1200

    @property
    def api_key(self) -> str | None:
        return os.environ.get(self.api_key_env) or None

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def describe(self) -> dict:
        return {
            "provider": self.provider,
            "model": self.model,
            "base_url": self.base_url,
            "temperature": self.temperature,
            "max_output_tokens": self.max_output_tokens,
            "api_key_present": self.configured,
        }


@dataclass
class Budget:
    """A ceiling per run. A budget should fail loudly, never silently."""
    max_steps: int = 16
    max_tool_calls: int = 12
    max_wall_seconds: float = 180.0
    max_tokens: int = 120_000

    def describe(self) -> dict:
        return {
            "max_steps": self.max_steps,
            "max_tool_calls": self.max_tool_calls,
            "max_wall_seconds": self.max_wall_seconds,
            "max_tokens": self.max_tokens,
        }

    @classmethod
    def from_dict(cls, data: dict | None) -> "Budget":
        """The budget a run was started with, not the one this process would default to.

        A resumed run is the same run. If the first process started it under a 1,000-token
        ceiling, the second process has to hold it to 1,000 tokens too -- otherwise the
        ceiling was decoration, and the two halves of one run were two experiments.
        """
        saved = data or {}
        base = cls()
        return cls(
            max_steps=int(saved.get("max_steps", base.max_steps)),
            max_tool_calls=int(saved.get("max_tool_calls", base.max_tool_calls)),
            max_wall_seconds=float(saved.get("max_wall_seconds", base.max_wall_seconds)),
            max_tokens=int(saved.get("max_tokens", base.max_tokens)),
        )


@dataclass
class Settings:
    model: ModelConfig = field(default_factory=ModelConfig)
    budget: Budget = field(default_factory=Budget)
    database_path: Path = field(default_factory=lambda: PROJECT_ROOT / "runs" / "desk.sqlite")
    fixtures_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "fixtures")

    def describe(self) -> dict:
        return {
            "model": self.model.describe(),
            "budget": self.budget.describe(),
            "database_path": str(self.database_path),
            "fixtures_dir": str(self.fixtures_dir),
        }


def load_settings() -> Settings:
    _load_dotenv()
    model = ModelConfig(
        provider=os.environ.get("AGENTOPS_PROVIDER", "openai-compatible"),
        model=os.environ.get("AGENTOPS_MODEL", "deepseek-chat"),
        base_url=os.environ.get("AGENTOPS_BASE_URL") or None,
        api_key_env=os.environ.get("AGENTOPS_API_KEY_ENV", "AGENTOPS_API_KEY"),
        temperature=float(os.environ.get("AGENTOPS_TEMPERATURE", "0")),
        max_output_tokens=int(os.environ.get("AGENTOPS_MAX_OUTPUT_TOKENS", "1200")),
    )
    budget = Budget(
        max_steps=int(os.environ.get("AGENTOPS_MAX_STEPS", "16")),
        max_tool_calls=int(os.environ.get("AGENTOPS_MAX_TOOL_CALLS", "12")),
        max_wall_seconds=float(os.environ.get("AGENTOPS_MAX_WALL_SECONDS", "180")),
        max_tokens=int(os.environ.get("AGENTOPS_MAX_TOKENS", "120000")),
    )
    db = os.environ.get("AGENTOPS_DB") or str(PROJECT_ROOT / "runs" / "desk.sqlite")
    return Settings(model=model, budget=budget, database_path=Path(db))
