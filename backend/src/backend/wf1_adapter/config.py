

"""Settings, from the environment (docs/wf1-frontend-adapter.md §1)."""

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    api_url: str = "http://127.0.0.1:8000"
    # Our vendored copy of their frontend (frontend/vendor/wf1_ui/SOURCE.md); WF1_UI_ROOT may point at a clone instead.
    ui_root: Path = Path(__file__).resolve().parents[4] / "frontend" / "vendor" / "wf1_ui"
    # Their UI has one workspace; unset means the newest space the caller can see.
    space_id: str | None = None
    # How long the newest space is trusted before it is looked up again.
    space_refresh_seconds: float = 15
    # Their turns are synchronous: a turn waits this long for the agent (nginx and the ALB stop at 300 s).
    turn_wait_seconds: float = 280
    poll_seconds: float = 1.0
    # Tags for files attached in the 5 Whys conversation. Unset means such uploads are refused.
    pmr_evidence_type: str | None = None
    pmr_study_id: str | None = None

    @property
    def web_dir(self) -> Path:
        return self.ui_root / "app" / "web"

    @property
    def state_template(self) -> Path:
        return self.ui_root / "docs" / "frontend" / "examples" / "state-empty.json"

    @classmethod
    def from_env(cls) -> "Settings":
        env = os.environ.get
        return cls(
            api_url=env("WF1_API_URL", cls.api_url).rstrip("/"),
            ui_root=Path(env("WF1_UI_ROOT", str(cls.ui_root))),
            space_id=env("WF1_SPACE_ID") or None,
            space_refresh_seconds=float(env("WF1_SPACE_REFRESH_SECONDS", cls.space_refresh_seconds)),
            turn_wait_seconds=float(env("WF1_TURN_WAIT_SECONDS", cls.turn_wait_seconds)),
            pmr_evidence_type=env("WF1_PMR_EVIDENCE_TYPE") or None,
            pmr_study_id=env("WF1_PMR_STUDY_ID") or None,
        )
