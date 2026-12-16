"""録音アプリの「訪問の下書き」（2026-12-16 ユーザーの指示）。

録音アプリで「録音」を押した時点では CRM に商談記録を作らず、訪問先・担当者などを署名した下書きを録音ページに渡す。
録音ページで「録音開始」を押したときに、下書きから商談記録を作る（POST /api/app/visits/commit）。
録音開始を押さずに閉じれば、CRM には何も残らない。

形式は録音トークン（app/recording_token.py）と同じ base64url(JSON) + "." + 署名。署名には "visit-draft." を前に付けて、
録音トークンと取り違えられないようにする。URL のフラグメント（#以降）に入れるので、サーバーのログには残らない。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass

from app.recording_token import CLIENT_ID_RE, TokenError
from app.visits import ZOHO_ID_RE, NewVisit

MAX_DRAFT_LENGTH = 4096
DRAFT_TTL_SECONDS = 12 * 3600
_DOMAIN = b"visit-draft."


@dataclass(frozen=True)
class VisitDraft:
    client_id: str
    visit: NewVisit
    nonce: str
    expires_at: int


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64d(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _sign(secret: bytes, body: str) -> str:
    return _b64e(hmac.new(secret, _DOMAIN + body.encode("ascii"), hashlib.sha256).digest())


def issue_draft(secret: bytes, *, client_id: str, visit: NewVisit, now: float | None = None) -> str:
    if not CLIENT_ID_RE.match(client_id):
        raise ValueError("client_id の形式が不正です")
    payload = {
        "v": 1,
        "c": client_id,
        "e": int((time.time() if now is None else now) + DRAFT_TTL_SECONDS),
        "n": secrets.token_urlsafe(12),
        "o": visit.owner_id,
        "a": visit.account_id,
        "an": visit.account_name,
        "nc": visit.new_customer,
        "ct": list(visit.contacts),
        "ci": list(visit.contact_ids),
        "q": visit.quick,
    }
    body = _b64e(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    token = f"{body}.{_sign(secret, body)}"
    if len(token) > MAX_DRAFT_LENGTH:
        raise ValueError("下書きが長すぎます")
    return token


def _str_list(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise TokenError("下書きの内容が不正です")
    return tuple(value)


def verify_draft(secret: bytes, token: str, *, now: float | None = None) -> VisitDraft:
    if not token or len(token) > MAX_DRAFT_LENGTH:
        raise TokenError("下書きの形式が不正です")
    body, sep, signature = token.partition(".")
    if not sep or not body or not signature:
        raise TokenError("下書きの形式が不正です")
    if not hmac.compare_digest(_sign(secret, body), signature):
        raise TokenError("下書きの署名が一致しません")
    try:
        p = json.loads(_b64d(body))
    except (ValueError, UnicodeDecodeError) as exc:
        raise TokenError("下書きの形式が不正です") from exc
    if not isinstance(p, dict) or p.get("v") != 1:
        raise TokenError("下書きの版が不正です")
    client_id, expires_at, nonce, owner = p.get("c"), p.get("e"), p.get("n"), p.get("o")
    if not isinstance(client_id, str) or not CLIENT_ID_RE.match(client_id):
        raise TokenError("下書きの内容が不正です")
    if not isinstance(expires_at, int) or not isinstance(nonce, str) or not nonce:
        raise TokenError("下書きの内容が不正です")
    if not isinstance(owner, str) or not ZOHO_ID_RE.match(owner):
        raise TokenError("下書きの内容が不正です")
    account_id = p.get("a")
    if account_id is not None and (not isinstance(account_id, str) or not ZOHO_ID_RE.match(account_id)):
        raise TokenError("下書きの内容が不正です")
    contact_ids = _str_list(p.get("ci"))
    if any(not ZOHO_ID_RE.match(i) for i in contact_ids):
        raise TokenError("下書きの内容が不正です")
    if (time.time() if now is None else now) >= expires_at:
        raise TokenError("録音の準備から時間がたちすぎました。録音アプリでもう一度「録音」を押してください")
    visit = NewVisit(
        owner_id=owner,
        account_id=account_id,
        account_name=str(p.get("an") or ""),
        new_customer=bool(p.get("nc")),
        contacts=_str_list(p.get("ct")),
        contact_ids=contact_ids,
        quick=bool(p.get("q")),
    )
    return VisitDraft(client_id, visit, nonce, expires_at)
