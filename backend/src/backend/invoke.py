"""How the Workflow API reaches the agents (plan §3.5).

P2-P3: plain HTTP to each agent's local BedrockAgentCoreApp (`/invocations`, `/ping`). P4 adds an
`InvokeAgentRuntime` invoker with the same `invoke` signature, so callers do not change.
"""

import os
from typing import Any, Protocol

import httpx

DEFAULT_URLS = {
    "behavior_gap": os.environ.get("BG_AGENT_URL", "http://127.0.0.1:8081"),
    "five_whys": os.environ.get("FW_AGENT_URL", "http://127.0.0.1:8082"),
    # spec v0.7 §6A: the Red Team (critic) agent.
    "red_team": os.environ.get("RT_AGENT_URL", "http://127.0.0.1:8083"),
}
# A Behavior Gap run targets 60 s and a 5 Whys run 5 min (NFR-5); allow headroom over both.
TIMEOUT_SECONDS = 15 * 60


class AgentInvoker(Protocol):
    async def invoke(self, agent: str, payload: dict[str, Any], session_id: str) -> dict[str, Any]: ...

    async def ping(self, agent: str) -> bool: ...


class LocalAgentInvoker:
    def __init__(self, urls: dict[str, str] | None = None) -> None:
        self.urls = urls or DEFAULT_URLS

    async def invoke(self, agent: str, payload: dict[str, Any], session_id: str) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS, trust_env=False) as client:
            response = await client.post(
                f"{self.urls[agent]}/invocations",
                json=payload,
                # The header AgentCore Runtime uses for session affinity; harmless locally.
                headers={"X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": session_id},
            )
            response.raise_for_status()
            return response.json()

    async def ping(self, agent: str) -> bool:
        try:
            async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
                return (await client.get(f"{self.urls[agent]}/ping")).status_code == 200
        except httpx.HTTPError:
            return False
