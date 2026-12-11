"""Workflow API settings: environment variables, with the PoC values verified in plan §1 as defaults."""

import os
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]


@dataclass(frozen=True)
class Settings:
    region: str = "us-east-1"
    bucket: str = "novos-agents"
    prefix: str = "psd-engine"
    registry_name: str = "agenticlayer_fde"
    extraction_record: str = "document-processing-tools"
    extraction_gateway_id: str = "novos-data-extraction-gateway-0v4rku6knj"
    extraction_target: str = "novos-document-processing"
    # `gateway`: the real component through the DRA 66 hub. `stub`: agent/src/agent/tools/doc_extraction_stub.py,
    # for running without that access. Never `stub` against the real prefix.
    extraction_mode: str = "gateway"
    # FDE's choice (spec Q1); callable from this account since 2026-10-14.
    bg_model_id: str = "us.anthropic.claude-sonnet-5-5"
    fw_model_id: str = "us.anthropic.claude-sonnet-5-5"
    rt_model_id: str = "us.anthropic.claude-sonnet-5-5"  # Red Team agent (spec v0.7 §6A)
    web_dist: Path = REPO_ROOT / "frontend" / "dist"

    @classmethod
    def from_env(cls) -> "Settings":
        env = os.environ.get
        defaults = cls()
        return cls(
            region=env("AWS_REGION", defaults.region),
            bucket=env("PSD_BUCKET", defaults.bucket),
            prefix=env("PSD_PREFIX", defaults.prefix),
            registry_name=env("PSD_REGISTRY_NAME", defaults.registry_name),
            extraction_record=env("DOC_EXTRACTION_RECORD", defaults.extraction_record),
            extraction_gateway_id=env("DOC_EXTRACTION_GATEWAY_ID", defaults.extraction_gateway_id),
            extraction_target=env("DOC_EXTRACTION_TARGET", defaults.extraction_target),
            extraction_mode=env("PSD_EXTRACTION_MODE", defaults.extraction_mode),
            bg_model_id=env("BG_MODEL_ID", defaults.bg_model_id),
            fw_model_id=env("FW_MODEL_ID", defaults.fw_model_id),
            rt_model_id=env("RT_MODEL_ID", defaults.rt_model_id),
            web_dist=Path(env("PSD_WEB_DIST", str(defaults.web_dist))),
        )
