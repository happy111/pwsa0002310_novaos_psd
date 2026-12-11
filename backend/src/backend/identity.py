"""Identity placeholder (spec D13, D17, NFR-2).

The PoC has no SSO. For the demo, three fixed demo users stand in for the three roles of the strategy
flow (strategy flow spec §2). The browser names the demo user it acts as in the `X-Demo-User` header;
the server looks the user up here and assigns the role, so a role never comes from the client, the URL
or a model. This is not authentication: anyone who can open the Studio space can act as any demo user,
and the UI says so.

Every `/api` route except the public ones below answers 401 without a known demo user (deny by
default, enforced by the middleware in `backend/src/backend/app.py`). Entra ID (inbound JWT) and AgentCore
Identity (outbound) replace this module later; routes take the principal from `current_principal`, so
only this module changes.
"""

from dataclasses import dataclass
from enum import StrEnum

from fastapi import HTTPException, Request

DEMO_USER_HEADER = "X-Demo-User"


class Role(StrEnum):
    """Strategy flow spec §2."""

    IPST = "ipst"
    INSIGHTS = "insights"
    FUNCTIONAL = "functional"


ROLE_LABELS: dict[Role, str] = {
    Role.IPST: "Strategy owner",
    Role.INSIGHTS: "Insights lead",
    Role.FUNCTIONAL: "Functional strategy owner",
}


@dataclass(frozen=True)
class Principal:
    id: str
    display_name: str
    role: Role | None = None
    initials: str = ""


# Named by role only: personas are roles, never people (strategy flow spec §10 rule 5).
DEMO_USERS: tuple[Principal, ...] = (
    Principal(id="demo-ipst", display_name="Strategy owner (demo)", role=Role.IPST, initials="SO"),
    Principal(id="demo-insights", display_name="Insights lead (demo)", role=Role.INSIGHTS, initials="IL"),
    Principal(id="demo-functional", display_name="Functional owner (demo)", role=Role.FUNCTIONAL, initials="FO"),
)
DEMO_USERS_BY_ID: dict[str, Principal] = {user.id: user for user in DEMO_USERS}

# Routes that answer without a demo user: the health check, and the list the sign-in screen shows.
PUBLIC_PATHS = frozenset({"/api/health", "/api/demo-users"})


def principal_for(request: Request) -> Principal | None:
    """The demo user a request acts as, or None when it names none or an unknown one."""
    return DEMO_USERS_BY_ID.get(request.headers.get(DEMO_USER_HEADER, "").strip())


def current_principal(request: Request) -> Principal:
    principal = getattr(request.state, "principal", None) or principal_for(request)
    if principal is None:
        raise HTTPException(401, "No identity: sign in as a demo user first")
    return principal


def describe(principal: Principal) -> dict:
    return {
        "id": principal.id,
        "name": principal.display_name,
        "initials": principal.initials,
        "role": principal.role,
        "role_label": ROLE_LABELS[principal.role] if principal.role else None,
    }
