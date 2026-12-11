"""Our Workflow API over HTTP. Its errors come back as `BackendError`, with the detail as one sentence their
UI can show as is."""

from typing import Any

import httpx

ROLE_USERS = {"ipst": "demo-ipst", "insights": "demo-insights", "functional": "demo-functional"}


class BackendError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def flatten(detail: Any) -> str:
    """Our `detail` is a string, `{message, missing}` (pre-flight) or Pydantic's list; theirs is a string."""
    if isinstance(detail, str):
        return detail
    if isinstance(detail, dict):
        return str(detail.get("message") or detail)
    if isinstance(detail, list):
        parts = []
        for item in detail:
            if isinstance(item, dict):
                where = ".".join(str(p) for p in item.get("loc", []) if p != "body")
                parts.append(f"{where}: {item.get('msg')}" if where else str(item.get("msg")))
            else:
                parts.append(str(item))
        return "; ".join(parts)
    return "Something went wrong in the Workflow API."


def demo_user(role: str | None) -> str | None:
    """Their `X-Demo-User` is a role; ours is a demo user id. Anything else goes through, and our API says 401."""
    return ROLE_USERS.get(role or "", role)


class Backend:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client

    async def call(self, method: str, path: str, user: str | None, **kwargs) -> Any:
        headers = {"X-Demo-User": user} if user else {}
        try:
            response = await self.client.request(method, path, headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            raise BackendError(502, f"The Workflow API is not reachable: {type(exc).__name__}. Start it on port 8000.") from exc
        try:
            body = response.json()
        except ValueError:
            body = {"detail": response.text}
        if response.status_code >= 400:
            raise BackendError(response.status_code, flatten(body.get("detail") if isinstance(body, dict) else body))
        return body

    async def get(self, path: str, user: str | None) -> Any:
        return await self.call("GET", path, user)

    async def post(self, path: str, user: str | None, **kwargs) -> Any:
        return await self.call("POST", path, user, **kwargs)

    async def put(self, path: str, user: str | None, **kwargs) -> Any:
        return await self.call("PUT", path, user, **kwargs)
