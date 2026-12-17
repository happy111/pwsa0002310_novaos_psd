from pydantic import BaseModel


class UserView(BaseModel):
    id: str
    name: str
    initials: str
    role: str
    role_label: str


class HealthResponse(BaseModel):
    ok: bool
