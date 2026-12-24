"""GCS（対面録音の一時保存）。

- 録音ページからは署名付き URL（V4 / PUT）で直接アップロードさせる。
  Cloud Run には鍵ファイルが無いので、IAM の signBlob で署名する（実行 SA に自分自身の
  roles/iam.serviceAccountTokenCreator が必要。README 参照）。
- 削除は DRY_RUN のとき行わない（ログのみ）。バケットのライフサイクル（1日で削除）も併用する。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from app.logs import log_event

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StoredObject:
    name: str
    size: int
    content_type: str | None


class StorageService:
    def __init__(self, bucket: str, *, dry_run: bool, signing_service_account: str | None = None) -> None:
        self.bucket_name = bucket
        self.dry_run = dry_run
        self._signing_sa = signing_service_account
        self._client: Any = None
        self._credentials: Any = None

    def _bucket(self) -> Any:
        from google.cloud import storage

        if self._client is None:
            self._client = storage.Client()
        return self._client.bucket(self.bucket_name)

    def _signing_credentials(self) -> tuple[str, str]:
        import google.auth
        from google.auth.transport.requests import Request

        if self._credentials is None:
            self._credentials, _ = google.auth.default(
                scopes=["https://www.googleapis.com/auth/cloud-platform"]
            )
        creds = self._credentials
        if not creds.valid:
            creds.refresh(Request())
        email = self._signing_sa or getattr(creds, "service_account_email", None)
        if not email or email == "default":
            creds.refresh(Request())
            email = self._signing_sa or creds.service_account_email
        return email, creds.token

    def _sign_put(self, object_name: str, content_type: str, ttl_seconds: int) -> str:
        email, token = self._signing_credentials()
        blob = self._bucket().blob(object_name)
        return blob.generate_signed_url(
            version="v4",
            expiration=timedelta(seconds=ttl_seconds),
            method="PUT",
            content_type=content_type,
            service_account_email=email,
            access_token=token,
        )

    async def upload_url(self, object_name: str, content_type: str, ttl_seconds: int) -> str:
        return await asyncio.to_thread(self._sign_put, object_name, content_type, ttl_seconds)

    def _sign_get(self, object_name: str, ttl_seconds: int) -> str:
        email, token = self._signing_credentials()
        return (
            self._bucket()
            .blob(object_name)
            .generate_signed_url(
                version="v4",
                expiration=timedelta(seconds=ttl_seconds),
                method="GET",
                service_account_email=email,
                access_token=token,
            )
        )

    async def download_url(self, object_name: str, ttl_seconds: int) -> str:
        """読み取り用の署名付き URL（動画の長さを ffprobe で調べるのに使う。ログに出さない）。"""
        return await asyncio.to_thread(self._sign_get, object_name, ttl_seconds)

    def gs_uri(self, object_name: str) -> str:
        return f"gs://{self.bucket_name}/{object_name}"

    def _list(self, prefix: str) -> list[StoredObject]:
        blobs = self._bucket().client.list_blobs(self.bucket_name, prefix=prefix)
        return [StoredObject(b.name, int(b.size or 0), b.content_type) for b in blobs]

    async def list(self, prefix: str) -> list[StoredObject]:
        return await asyncio.to_thread(self._list, prefix)

    async def download(self, object_name: str, dest: Path) -> None:
        await asyncio.to_thread(self._bucket().blob(object_name).download_to_filename, str(dest))

    def _delete_objects(self, names: list[str]) -> int:
        for name in names:
            self._bucket().blob(name).delete()
        return len(names)

    async def delete_objects(self, names: list[str], *, dry_run: bool | None = None) -> int:
        """名前を指定して消す（処理していない音声を巻き込まないため、prefix ではなく読んだものだけを渡す）。"""
        if self.dry_run if dry_run is None else dry_run:
            log_event(logger, "dry_run.skip", operation="gcs.delete_objects", objects=len(names))
            return 0
        count = await asyncio.to_thread(self._delete_objects, names)
        log_event(logger, "gcs.deleted", objects=count)
        return count

    def _restore_deleted(self, prefix: str, want: Callable[[str], bool]) -> int:
        live = {o.name for o in self._list(prefix)}
        latest: dict[str, int] = {}
        for b in self._bucket().client.list_blobs(self.bucket_name, prefix=prefix, soft_deleted=True):
            if b.name not in live and want(b.name):
                latest[b.name] = max(latest.get(b.name, 0), int(b.generation))
        for name, generation in latest.items():
            self._bucket().restore_blob(name, generation=generation)
        return len(latest)

    async def restore_deleted(self, prefix: str, want: Callable[[str], bool]) -> int:
        """消した音声を、バケットの「削除（復元可能）」から戻す。戻せなければ 0（残っている音声の処理は続ける）。"""
        from google.api_core.exceptions import GoogleAPIError

        try:
            count = await asyncio.to_thread(self._restore_deleted, prefix, want)
        except GoogleAPIError as exc:
            log_event(logger, "gcs.restore_failed", logging.WARNING, error_code=type(exc).__name__)
            return 0
        log_event(logger, "gcs.restored", objects=count)
        return count

    def _delete_prefix(self, prefix: str) -> int:
        count = 0
        for obj in self._list(prefix):
            self._bucket().blob(obj.name).delete()
            count += 1
        return count

    async def delete_prefix(self, prefix: str, *, dry_run: bool | None = None) -> int:
        """prefix の下を消す。dry_run を渡せば（クライアントごとの設定）それに従い、無ければサービス全体の設定。"""
        if self.dry_run if dry_run is None else dry_run:
            log_event(logger, "dry_run.skip", operation="gcs.delete_prefix", prefix=prefix)
            return 0
        count = await asyncio.to_thread(self._delete_prefix, prefix)
        log_event(logger, "gcs.deleted", prefix=prefix, objects=count)
        return count
