import os
import boto3


TABLE_NAME = os.getenv("PSD_BACKEND_TABLE", "backend-state")
REGION = os.getenv("AWS_REGION", "us-east-1")


class DynamoDBSpaceRepository:
    def __init__(self):
        dynamodb = boto3.resource("dynamodb", region_name=REGION)
        self.table = dynamodb.Table(TABLE_NAME)

    def create(self, space: dict) -> dict:
        item = {
            "PK": f"SPACE#{space['space_id']}",
            "SK": "META",
            **space,
        }

        self.table.put_item(
            Item=item,
            ConditionExpression="attribute_not_exists(PK) AND attribute_not_exists(SK)",
        )
        return space

    def get(self, space_id: str) -> dict | None:
        response = self.table.get_item(
            Key={
                "PK": f"SPACE#{space_id}",
                "SK": "META",
            },
            ConsistentRead=True,
        )

        item = response.get("Item")
        if item is None:
            return None

        return {
            "space_id": item["space_id"],
            "name": item["name"],
            "brand": item["brand"],
            "created_at": item["created_at"],
            "created_by": item["created_by"],
            "members": item.get("members", []),
        }

    def list(self) -> list[dict]:
        response = self.table.scan(ConsistentRead=True)
        items = response.get("Items", [])

        while "LastEvaluatedKey" in response:
            response = self.table.scan(
                ConsistentRead=True,
                ExclusiveStartKey=response["LastEvaluatedKey"],
            )
            items.extend(response.get("Items", []))

        spaces = []

        for item in items:
            if item.get("SK") != "META":
                continue

            spaces.append({
                "space_id": item["space_id"],
                "name": item["name"],
                "brand": item["brand"],
                "created_at": item["created_at"],
                "created_by": item["created_by"],
                "members": item.get("members", []),
            })

        return sorted(
            spaces,
            key=lambda space: space["created_at"],
            reverse=True,
        )