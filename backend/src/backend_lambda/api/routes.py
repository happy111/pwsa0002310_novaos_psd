from fastapi import APIRouter, Header, HTTPException

from backend_lambda.api.models import HealthResponse, UserView


DEMO_USERS = {
    "demo-ipst": {
        "id": "demo-ipst",
        "name": "Strategy owner",
        "initials": "SO",
        "role": "ipst",
        "role_label": "Strategy owner",
    },
    "demo-insights": {
        "id": "demo-insights",
        "name": "Insights lead",
        "initials": "IL",
        "role": "insights",
        "role_label": "Insights lead",
    },
    "demo-functional": {
        "id": "demo-functional",
        "name": "Functional owner",
        "initials": "FO",
        "role": "functional",
        "role_label": "Functional strategy owner",
    },
}


router = APIRouter(prefix="/api")


@router.get("/health", response_model=HealthResponse)
def health():
    return {"ok": True}


@router.get("/me", response_model=UserView)
def me(x_demo_user: str | None = Header(default=None)):
    if x_demo_user not in DEMO_USERS:
        raise HTTPException(
            status_code=401,
            detail="No identity: sign in as a demo user first",
        )

    return DEMO_USERS[x_demo_user]


import os
import uuid
from datetime import UTC, datetime
from botocore.exceptions import ClientError
from fastapi import status

from backend_lambda.api.space_models import CreateSpaceRequest, Space
from backend_lambda.repositories import DynamoDBSpaceRepository


DEMO_ROLE_BY_HEADER = {
    "demo-ipst": "ipst",
    "demo-insights": "insights",
    "demo-functional": "functional",
}

repository = DynamoDBSpaceRepository()


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


@router.get("/spaces", response_model=dict)
def list_spaces(x_demo_user: str | None = Header(default=None)):
    if x_demo_user not in DEMO_USERS:
        raise HTTPException(status_code=401, detail="Authentication is required")

    role = DEMO_ROLE_BY_HEADER[x_demo_user]
    user_id = x_demo_user
    spaces = repository.list()

    visible = [
        space
        for space in spaces
        if role == "ipst" or user_id in space["members"]
    ]

    return {"spaces": visible}


@router.post(
    "/spaces",
    status_code=status.HTTP_201_CREATED,
    response_model=Space,
)
def create_space(
    body: CreateSpaceRequest,
    x_demo_user: str | None = Header(default=None),
):
    if x_demo_user not in DEMO_USERS:
        raise HTTPException(status_code=401, detail="Authentication is required")

    if DEMO_ROLE_BY_HEADER[x_demo_user] != "ipst":
        raise HTTPException(
            status_code=403,
            detail="Only the Strategy owner can create a space",
        )

    space = {
        "space_id": str(uuid.uuid4()),
        "name": body.name.strip(),
        "brand": body.brand.strip(),
        "created_at": utc_now(),
        "created_by": x_demo_user,
        "members": [x_demo_user],
    }

    try:
        return repository.create(space)
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            raise HTTPException(status_code=409, detail="Space already exists") from exc

        raise HTTPException(
            status_code=503,
            detail="Could not create space",
        ) from exc


@router.get("/spaces/{space_id}", response_model=Space)
def get_space(
    space_id: str,
    x_demo_user: str | None = Header(default=None),
):
    if x_demo_user not in DEMO_USERS:
        raise HTTPException(status_code=401, detail="Authentication is required")

    space = repository.get(space_id)

    if space is None:
        raise HTTPException(status_code=404, detail=f"No space {space_id}")

    if x_demo_user not in space["members"]:
        raise HTTPException(
            status_code=403,
            detail="You are not a member of this space",
        )

    return space