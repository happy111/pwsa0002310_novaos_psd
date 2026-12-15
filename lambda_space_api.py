"""Second Lambda module: Space CRUD and workspace state.

This module depends on the identity contract in lambda_identity_api:
- Production: Entra JWT claims provide oid, name and roles.
- Local: X-Demo-User provides the demo principal.
"""

import os
import uuid
from datetime import UTC, datetime

import boto3
from fastapi import FastAPI, HTTPException, Request, status
from mangum import Mangum
from pydantic import BaseModel, ConfigDict, Field


REGION = os.getenv("AWS_REGION", "us-east-1")
BACKEND_TABLE = os.getenv("PSD_BACKEND_TABLE", "backend-state")
DEMO_AUTH = os.getenv("PSD_AUTH_MODE", "demo") == "demo"

DEMO_USERS = {
    "demo-ipst": {"id": "demo-ipst", "name": "Strategy owner (demo)", "role": "ipst"},
    "demo-insights": {"id": "demo-insights", "name": "Insights lead (demo)", "role": "insights"},
    "demo-functional": {"id": "demo-functional", "name": "Functional owner (demo)", "role": "functional"},
}


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


class Principal:
    def __init__(self, user_id: str, name: str, role: str) -> None:
        self.id = user_id
        self.name = name
        self.role = role


class CreateSpaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    brand: str = Field(min_length=1, max_length=200)


class UpdateSpaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=200)
    brand: str | None = Field(default=None, min_length=1, max_length=200)


def get_principal(request: Request) -> Principal:
    event = getattr(request.scope, "get", lambda *_: None)("aws.event")

    if event:
        claims = event.get("requestContext", {}).get("authorizer", {}).get("jwt", {}).get("claims", {})
        if claims:
            user_id = claims.get("oid") or claims.get("sub")
            name = claims.get("name") or claims.get("preferred_username") or "User"
            raw_roles = claims.get("roles", [])
            if isinstance(raw_roles, str):
                raw_roles = raw_roles.replace("[", "").replace("]", "").split()

            role = next((value for value in ("ipst", "insights", "functional") if value in raw_roles), None)
            if user_id and role:
                return Principal(str(user_id), str(name), role)
            if user_id:
                raise HTTPException(status.HTTP_403_FORBIDDEN, "The user has no pilot role")

    if DEMO_AUTH:
        demo_id = request.headers.get("X-Demo-User", "").strip()
        demo = DEMO_USERS.get(demo_id)
        if demo:
            return Principal(demo["id"], demo["name"], demo["role"])

    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Authentication is required")


class DynamoDBSpaceRepository:
    def __init__(self) -> None:
        dynamodb = boto3.resource("dynamodb", region_name=REGION)
        self.table = dynamodb.Table(BACKEND_TABLE)

    @staticmethod
    def key(space_id: str) -> dict:
        return {"PK": f"SPACE#{space_id}", "SK": "META"}

    @staticmethod
    def to_public(item: dict) -> dict:
        return {
            "space_id": item["space_id"],
            "name": item["name"],
            "brand": item["brand"],
            "created_at": item["created_at"],
            "created_by": item["created_by"],
            "members": item.get("members", []),
        }

    def create(self, space: dict) -> dict:
        item = {"PK": f"SPACE#{space['space_id']}", "SK": "META", **space}
        self.table.put_item(
            Item=item,
            ConditionExpression="attribute_not_exists(PK) AND attribute_not_exists(SK)",
        )
        return space

    def get(self, space_id: str) -> dict | None:
        response = self.table.get_item(Key=self.key(space_id), ConsistentRead=True)
        item = response.get("Item")
        return self.to_public(item) if item else None

    def list(self) -> list[dict]:
        response = self.table.scan(ConsistentRead=True)
        items = [item for item in response.get("Items", []) if item.get("SK") == "META"]

        while "LastEvaluatedKey" in response:
            response = self.table.scan(
                ExclusiveStartKey=response["LastEvaluatedKey"],
                ConsistentRead=True,
            )
            items.extend(item for item in response.get("Items", []) if item.get("SK") == "META")

        spaces = [self.to_public(item) for item in items]
        return sorted(spaces, key=lambda space: space["created_at"], reverse=True)

    def update(self, space_id: str, fields: dict) -> dict:
        expression_names = {}
        expression_values = {}
        set_parts = []

        for index, (field_name, value) in enumerate(fields.items(), start=1):
            if value is not None:
                name_token = f"#field{index}"
                value_token = f":value{index}"
                expression_names[name_token] = field_name
                expression_values[value_token] = value
                set_parts.append(f"{name_token} = {value_token}")

        if not set_parts:
            raise ValueError("At least one field must be provided")

        response = self.table.update_item(
            Key=self.key(space_id),
            UpdateExpression="SET " + ", ".join(set_parts),
            ConditionExpression="attribute_exists(PK) AND attribute_exists(SK)",
            ExpressionAttributeNames=expression_names,
            ExpressionAttributeValues=expression_values,
            ReturnValues="ALL_NEW",
        )
        return self.to_public(response["Attributes"])

    def delete(self, space_id: str) -> bool:
        existing = self.get(space_id)
        if existing is None:
            return False

        self.table.delete_item(
            Key=self.key(space_id),
            ConditionExpression="attribute_exists(PK) AND attribute_exists(SK)",
        )
        return True


repository = DynamoDBSpaceRepository()
app = FastAPI(title="PSD Lambda Space API", version="1.0")


@app.get("/api/spaces")
def list_spaces(request: Request) -> dict:
    principal = get_principal(request)
    spaces = repository.list()

    visible = [
        space for space in spaces
        if principal.role == "ipst" or principal.id in space["members"]
    ]
    return {"spaces": visible}


@app.post("/api/spaces", status_code=status.HTTP_201_CREATED)
def create_space(body: CreateSpaceRequest, request: Request) -> dict:
    principal = get_principal(request)

    if principal.role != "ipst":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the Strategy owner can create a space")

    space = {
        "space_id": str(uuid.uuid4()),
        "name": body.name.strip(),
        "brand": body.brand.strip(),
        "created_at": utc_now(),
        "created_by": principal.id,
        "members": [principal.id],
    }

    try:
        return repository.create(space)
    except Exception as exc:
        if getattr(exc, "response", {}).get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            raise HTTPException(status.HTTP_409_CONFLICT, "Space already exists") from exc
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"Could not create space: {exc}") from exc


@app.get("/api/spaces/{space_id}")
def get_space(space_id: str, request: Request) -> dict:
    principal = get_principal(request)
    space = repository.get(space_id)

    if space is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No space {space_id}")
    if principal.id not in space["members"]:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You are not a member of this space")

    return space


@app.put("/api/spaces/{space_id}")
def update_space(space_id: str, body: UpdateSpaceRequest, request: Request) -> dict:
    principal = get_principal(request)

    if principal.role != "ipst":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the Strategy owner can update a space")

    space = repository.get(space_id)
    if space is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No space {space_id}")
    if principal.id not in space["members"]:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You are not a member of this space")

    if body.name is None and body.brand is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Provide name or brand")

    try:
        return repository.update(space_id, {"name": body.name, "brand": body.brand})
    except Exception as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"Could not update space: {exc}") from exc


@app.delete("/api/spaces/{space_id}")
def delete_space(space_id: str, request: Request) -> dict:
    principal = get_principal(request)

    if principal.role != "ipst":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the Strategy owner can delete a space")

    space = repository.get(space_id)
    if space is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No space {space_id}")
    if principal.id not in space["members"]:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You are not a member of this space")

    if repository.delete(space_id):
        return {"deleted": True, "space_id": space_id}
    raise HTTPException(status.HTTP_404_NOT_FOUND, f"No space {space_id}")


@app.get("/api/spaces/{space_id}/state")
def workspace_state(space_id: str, request: Request) -> dict:
    """First Lambda-compatible workspace state. Detailed step statuses can be added later."""
    principal = get_principal(request)
    space = repository.get(space_id)

    if space is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No space {space_id}")
    if principal.id not in space["members"]:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You are not a member of this space")

    return {
        "space": space,
        "me": {
            "id": principal.id,
            "name": principal.name,
            "role": principal.role,
        },
        "progress": {"released": 0, "total": 11},
        "components": [],
        "steps": [],
        "tasks": [],
        "biases": [],
    }


handler = Mangum(app, lifespan="off")
