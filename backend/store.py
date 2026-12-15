"""Where the backend keeps its state: local files, or S3 + DynamoDB on AWS.

Records (small JSON objects, by kind and id): job, brief, upload, user, session, quota, fail.
Blobs (files, by key such as "generations/<job>/model.glb").

    LocalStore  storage/<kind>s.json and storage/<key>; the layout the app always used.
    AwsStore    DynamoDB table TABLE (pk = kind, sk = id, data = JSON, ver, expires) and
                S3 bucket DATA_BUCKET. Chosen when both are set.

Every read-modify-write goes through update(), which is atomic: a lock locally, an optimistic
version check on DynamoDB, so several Lambda instances can work on the same job safely.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Callable

from fastapi.responses import FileResponse, RedirectResponse, Response

import config

STORAGE = Path(os.environ.get("ATELIER_STORAGE") or config.BACKEND_DIR / "storage")  # tests use a scratch folder
FILE_NAMES = {"job": "jobs.json", "brief": "briefs.json", "user": "users.json", "session": "sessions.json",
              "upload": "uploads.json", "quota": "quotas.json", "fail": "login_failures.json"}
PRIVATE_KINDS = {"user", "session", "fail"}  # files written 0600


class LimitReached(Exception):
    pass


class Conflict(Exception):
    pass


class Store:
    # records ------------------------------------------------------------------
    def get(self, kind: str, rid: str) -> dict | None: ...
    def put(self, kind: str, rid: str, data: dict, ttl: float | None = None) -> None: ...
    def delete(self, kind: str, rid: str) -> None: ...
    def scan(self, kind: str) -> dict[str, dict]: ...

    def update(self, kind: str, rid: str, fn: Callable[[dict | None], dict | None], ttl: float | None = None) -> dict | None:
        """Atomically replace a record with fn(old). fn returning None leaves it unchanged."""
        ...

    def incr(self, kind: str, rid: str, by: int = 1, limit: int | None = None, ttl: float | None = None) -> int:
        """Add to a counter; with `limit`, raise LimitReached instead of going above it."""
        ...

    # blobs --------------------------------------------------------------------
    def workdir(self, prefix: str) -> Path:
        """A local folder to build files for `prefix` in; commit() publishes them."""
        ...

    def commit(self, prefix: str, names: list[str], content_types: dict[str, str] | None = None) -> None: ...
    def fetch(self, key: str) -> Path | None:
        """A local path with the blob's bytes, or None."""
        ...

    def exists(self, key: str) -> bool: ...
    def size(self, key: str) -> int | None: ...
    def head_bytes(self, key: str, n: int = 16) -> bytes: ...
    def serve(self, key: str, media_type: str) -> Response: ...
    def upload_target(self, key: str, content_type: str, max_bytes: int, upload_id: str) -> dict:
        """Where the browser sends a new upload: {url, fields} (POST multipart, file last)."""
        ...

    def save_upload(self, key: str, data: bytes) -> None:
        """Local only: the bytes the browser posted to upload_target's URL."""
        raise NotImplementedError


# ----------------------------------------------------------------------------- local


class LocalStore(Store):
    def __init__(self, root: Path = STORAGE):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    def _file(self, kind: str) -> Path:
        return self.root / FILE_NAMES[kind]

    def _load(self, kind: str) -> dict:
        try:
            data = json.loads(self._file(kind).read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return {}
        now = time.time()
        return {k: v for k, v in data.items() if not (isinstance(v, dict) and v.get("_expires", now + 1) <= now)}

    def _save(self, kind: str, data: dict) -> None:
        p = self._file(kind)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        if kind in PRIVATE_KINDS:
            os.chmod(tmp, 0o600)
        tmp.replace(p)

    @staticmethod
    def _strip(rec: dict | None) -> dict | None:
        return {k: v for k, v in rec.items() if k != "_expires"} if rec else rec

    def get(self, kind, rid):
        with self._lock:
            return self._strip(self._load(kind).get(rid))

    def put(self, kind, rid, data, ttl=None):
        with self._lock:
            all_ = self._load(kind)
            all_[rid] = {**data, **({"_expires": time.time() + ttl} if ttl else {})}
            self._save(kind, all_)

    def delete(self, kind, rid):
        with self._lock:
            all_ = self._load(kind)
            if all_.pop(rid, None) is not None:
                self._save(kind, all_)

    def scan(self, kind):
        with self._lock:
            return {k: self._strip(v) for k, v in self._load(kind).items()}

    def update(self, kind, rid, fn, ttl=None):
        with self._lock:
            all_ = self._load(kind)
            old = all_.get(rid)
            expires = old.get("_expires") if old else None
            new = fn(self._strip(old))
            if new is None:
                return self._strip(old)
            all_[rid] = {**new, **({"_expires": time.time() + ttl} if ttl else ({"_expires": expires} if expires else {}))}
            self._save(kind, all_)
            return new

    def incr(self, kind, rid, by=1, limit=None, ttl=None):
        with self._lock:
            all_ = self._load(kind)
            rec = all_.get(rid) or {"n": 0}
            n = rec["n"] + by
            if limit is not None and by > 0 and n > limit:
                raise LimitReached(rid)
            all_[rid] = {"n": max(0, n), "_expires": rec.get("_expires") or (time.time() + ttl if ttl else None)}
            if all_[rid]["_expires"] is None:
                del all_[rid]["_expires"]
            self._save(kind, all_)
            return max(0, n)

    def _path(self, key: str) -> Path:
        p = (self.root / key).resolve()
        if self.root.resolve() not in p.parents:
            raise ValueError(f"bad key {key!r}")
        return p

    def workdir(self, prefix):
        d = self._path(prefix)
        d.mkdir(parents=True, exist_ok=True)
        return d

    def commit(self, prefix, names, content_types=None):
        pass  # the work folder is the storage folder

    def fetch(self, key):
        p = self._path(key)
        return p if p.is_file() else None

    def exists(self, key):
        return self._path(key).is_file()

    def size(self, key):
        p = self._path(key)
        return p.stat().st_size if p.is_file() else None

    def head_bytes(self, key, n=16):
        with open(self._path(key), "rb") as f:
            return f.read(n)

    def serve(self, key, media_type):
        p = self.fetch(key)
        if not p:
            from fastapi import HTTPException

            raise HTTPException(404, "File not available")
        return FileResponse(p, media_type=media_type, headers={"Cache-Control": "private, max-age=3600"})

    def upload_target(self, key, content_type, max_bytes, upload_id):
        return {"url": f"/api/uploads/{upload_id}/content", "fields": {}}

    def save_upload(self, key, data):
        p = self._path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)


# ----------------------------------------------------------------------------- AWS


class AwsStore(Store):
    """DynamoDB + S3. Downloaded blobs are cached under /tmp for the life of the instance."""

    LINK_SECONDS = 600

    def __init__(self, table: str, bucket: str):
        import boto3
        from botocore.config import Config

        self._boto3 = boto3
        cfg = Config(signature_version="s3v4", retries={"mode": "standard", "max_attempts": 5})
        # Signed links must use the regional host (bucket.s3.<region>.amazonaws.com): the global
        # host answers a new bucket outside us-east-1 with redirects, which break browser uploads.
        region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
        if region and not os.environ.get("AWS_ENDPOINT_URL"):   # a custom endpoint is a local fake (tests)
            self.s3 = boto3.client("s3", region_name=region, endpoint_url=f"https://s3.{region}.amazonaws.com",
                                   config=cfg.merge(Config(s3={"addressing_style": "virtual"})))
        else:
            self.s3 = boto3.client("s3", config=cfg)
        self.ddb = boto3.client("dynamodb", config=cfg)
        self.table, self.bucket = table, bucket
        self.cache = Path(os.environ.get("ATELIER_CACHE", "/tmp/atelier"))
        from botocore.exceptions import ClientError

        self._ClientError = ClientError

    # records ------------------------------------------------------------------
    def _key(self, kind, rid):
        return {"pk": {"S": kind}, "sk": {"S": rid}}

    @staticmethod
    def _live(item: dict) -> bool:
        exp = item.get("expires", {}).get("N")
        return not exp or float(exp) > time.time()

    def _item(self, kind, rid) -> dict | None:
        item = self.ddb.get_item(TableName=self.table, Key=self._key(kind, rid), ConsistentRead=True).get("Item")
        return item if item and self._live(item) else None

    def get(self, kind, rid):
        item = self._item(kind, rid)
        if item and "data" in item:
            return json.loads(item["data"]["S"])
        if item and "n" in item:  # a counter written by incr()
            return {"n": int(item["n"]["N"])}
        return None

    def put(self, kind, rid, data, ttl=None):
        item = {**self._key(kind, rid), "data": {"S": json.dumps(data)}, "ver": {"N": "1"}}
        if ttl:
            item["expires"] = {"N": str(int(time.time() + ttl))}
        self.ddb.put_item(TableName=self.table, Item=item)

    def delete(self, kind, rid):
        self.ddb.delete_item(TableName=self.table, Key=self._key(kind, rid))

    def scan(self, kind):
        out, kw = {}, {}
        while True:
            r = self.ddb.query(TableName=self.table, KeyConditionExpression="pk = :k",
                               ExpressionAttributeValues={":k": {"S": kind}}, ConsistentRead=True, **kw)
            for it in r["Items"]:
                if self._live(it) and "data" in it:
                    out[it["sk"]["S"]] = json.loads(it["data"]["S"])
            if "LastEvaluatedKey" not in r:
                return out
            kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]

    def update(self, kind, rid, fn, ttl=None):
        for _ in range(8):
            item = self._item(kind, rid)
            old = json.loads(item["data"]["S"]) if item and "data" in item else None
            new = fn(None if old is None else json.loads(json.dumps(old)))
            if new is None:
                return old
            ver = int(item["ver"]["N"]) if item and "ver" in item else 0
            put = {**self._key(kind, rid), "data": {"S": json.dumps(new)}, "ver": {"N": str(ver + 1)}}
            if ttl:
                put["expires"] = {"N": str(int(time.time() + ttl))}
            elif item and "expires" in item:
                put["expires"] = item["expires"]
            cond = ("ver = :v", {":v": {"N": str(ver)}}) if item and "ver" in item else ("attribute_not_exists(pk) OR attribute_not_exists(ver)", None)
            try:
                kw = {"ConditionExpression": cond[0]}
                if cond[1]:
                    kw["ExpressionAttributeValues"] = cond[1]
                self.ddb.put_item(TableName=self.table, Item=put, **kw)
                return new
            except self._ClientError as e:
                if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                    raise
                time.sleep(0.05)
        raise Conflict(f"{kind}/{rid} kept changing")

    def incr(self, kind, rid, by=1, limit=None, ttl=None):
        names = {"#n": "n"}
        vals = {":by": {"N": str(by)}}
        expr = "ADD #n :by"
        if ttl:
            expr += " SET expires = if_not_exists(expires, :exp)"
            vals[":exp"] = {"N": str(int(time.time() + ttl))}
        kw = {}
        if limit is not None and by > 0:
            kw["ConditionExpression"] = "attribute_not_exists(#n) OR #n <= :max"
            vals[":max"] = {"N": str(limit - by)}
        try:
            r = self.ddb.update_item(TableName=self.table, Key=self._key(kind, rid), UpdateExpression=expr,
                                     ExpressionAttributeNames=names, ExpressionAttributeValues=vals,
                                     ReturnValues="UPDATED_NEW", **kw)
        except self._ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise LimitReached(rid) from None
            raise
        return max(0, int(r["Attributes"]["n"]["N"]))

    # blobs --------------------------------------------------------------------
    def workdir(self, prefix):
        d = self.cache / prefix
        d.mkdir(parents=True, exist_ok=True)
        return d

    def commit(self, prefix, names, content_types=None):
        for name in names:
            p = self.cache / prefix / name
            if p.is_file():
                extra = {"ContentType": (content_types or {}).get(name) or _guess_type(name)}
                self.s3.upload_file(str(p), self.bucket, f"{prefix}/{name}", ExtraArgs=extra)

    def fetch(self, key):
        p = self.cache / key
        if p.is_file():
            return p
        p.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.s3.download_file(self.bucket, key, str(p))
        except self._ClientError:
            p.unlink(missing_ok=True)
            return None
        return p

    def exists(self, key):
        return self.size(key) is not None

    def size(self, key):
        try:
            return self.s3.head_object(Bucket=self.bucket, Key=key)["ContentLength"]
        except self._ClientError:
            return None

    def head_bytes(self, key, n=16):
        r = self.s3.get_object(Bucket=self.bucket, Key=key, Range=f"bytes=0-{n - 1}")
        return r["Body"].read()

    def serve(self, key, media_type):
        """A short-lived link straight to S3: files are larger than a Lambda response may be."""
        url = self.s3.generate_presigned_url(
            "get_object", ExpiresIn=self.LINK_SECONDS,
            Params={"Bucket": self.bucket, "Key": key, "ResponseContentType": media_type,
                    "ResponseCacheControl": "private, max-age=600"})
        return RedirectResponse(url, status_code=302, headers={"Cache-Control": "no-store"})

    def upload_target(self, key, content_type, max_bytes, upload_id):
        post = self.s3.generate_presigned_post(
            self.bucket, key, ExpiresIn=300,
            Fields={"Content-Type": content_type},
            Conditions=[{"Content-Type": content_type}, ["content-length-range", 1, max_bytes]])
        return {"url": post["url"], "fields": post["fields"]}


def _guess_type(name: str) -> str:
    import mimetypes

    if name.endswith(".glb"):
        return "model/gltf-binary"
    if name.endswith(".usdz"):
        return "model/vnd.usdz+zip"
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


_store: Store | None = None


def get_store() -> Store:
    global _store
    if _store is None:
        table, bucket = config.get("TABLE"), config.get("DATA_BUCKET")
        _store = AwsStore(table, bucket) if table and bucket else LocalStore()
    return _store
