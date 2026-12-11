"""S3 storage for the Workflow API (spec D3, plan §3.4).

Everything lives under one prefix of the shared bucket, and every write sets SSE-KMS because the bucket
policy rejects any other write (spec NFR-1). Records that must never change are written with a
conditional put (If-None-Match), so a second write fails instead of overwriting (R-LC-2, R-LC-3).
"""

import json
from typing import IO, Any

from botocore.exceptions import ClientError
from pydantic import BaseModel

_SSE = {"ServerSideEncryption": "aws:kms"}


class AlreadyExists(Exception):
    """A write-once record already exists."""


class Store:
    def __init__(self, s3, bucket: str, prefix: str) -> None:
        self._s3 = s3
        self.bucket = bucket
        self.prefix = prefix.strip("/")

    def key(self, *parts: str) -> str:
        return "/".join((self.prefix, *parts))

    def uri(self, key: str) -> str:
        return f"s3://{self.bucket}/{key}"

    def key_of(self, uri: str) -> str:
        head = f"s3://{self.bucket}/"
        if not uri.startswith(head):
            raise ValueError(f"{uri} is not in bucket {self.bucket}")
        return uri[len(head) :]

    def put_json(self, key: str, data: BaseModel | dict[str, Any], *, create_only: bool = False) -> None:
        text = data.model_dump_json(indent=2) if isinstance(data, BaseModel) else json.dumps(data, indent=2, default=str)
        conditional = {"IfNoneMatch": "*"} if create_only else {}
        try:
            self._s3.put_object(
                Bucket=self.bucket, Key=key, Body=text.encode(), ContentType="application/json", **_SSE, **conditional
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] in ("PreconditionFailed", "ConditionalRequestConflict"):
                raise AlreadyExists(key) from exc
            raise

    def get_json(self, key: str) -> Any | None:
        try:
            body = self._s3.get_object(Bucket=self.bucket, Key=key)["Body"].read()
        except ClientError as exc:
            if exc.response["Error"]["Code"] in ("NoSuchKey", "404"):
                return None
            raise
        return json.loads(body)

    def put_bytes(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        self._s3.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=content_type, **_SSE)

    def put_file(self, key: str, fileobj: IO[bytes], content_type: str = "application/octet-stream") -> None:
        """Stream a file of any size to S3 (multipart for large files)."""
        self._s3.upload_fileobj(fileobj, self.bucket, key, ExtraArgs={"ContentType": content_type, **_SSE})

    def download_to(self, key: str, fileobj: IO[bytes]) -> None:
        self._s3.download_fileobj(self.bucket, key, fileobj)

    def list_keys(self, key_prefix: str) -> list[str]:
        """Every key under `key_prefix`, at any depth."""
        keys, token = [], None
        while True:
            page = self._s3.list_objects_v2(
                Bucket=self.bucket, Prefix=key_prefix, **({"ContinuationToken": token} if token else {})
            )
            keys += [o["Key"] for o in page.get("Contents", [])]
            token = page.get("NextContinuationToken")
            if not token:
                return keys

    def list_dirs(self, key_prefix: str) -> list[str]:
        """Names of the immediate sub-folders of `key_prefix`."""
        prefix = key_prefix.rstrip("/") + "/"
        names, token = [], None
        while True:
            page = self._s3.list_objects_v2(
                Bucket=self.bucket, Prefix=prefix, Delimiter="/", **({"ContinuationToken": token} if token else {})
            )
            names += [p["Prefix"][len(prefix) :].rstrip("/") for p in page.get("CommonPrefixes", [])]
            token = page.get("NextContinuationToken")
            if not token:
                return names
