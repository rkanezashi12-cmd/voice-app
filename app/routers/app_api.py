"""録音アプリ（/app/）の API。Zoho でログインした営業だけが使える（Cookie。app/deps.py の AppUserDep）。

- GET  /api/app/me                               … ログイン中の人と、GPS の候補を使えるか
- POST /api/app/accounts/search                  … 会社名・住所・担当者名で顧客企業を探す（検索語は本文で受け、URL に残さない）
- POST /api/app/accounts/nearby                  … 現在地（緯度・経度）から近くの顧客企業の候補（位置は本文で受ける）
- GET  /api/app/accounts/{account_id}/contacts   … 顧客企業の担当者（連絡先）
- POST /api/app/visits                           … 商談記録を作り、録音ページの URL を返す。defer=true なら記録は作らず、
                                                   訪問の下書き（app/visit_draft.py）を付けた録音ページの URL を返す
- POST /api/app/visits/commit                    … 録音ページの「録音開始」で、下書きから商談記録を作る（Cookie ではなく下書きの署名で確かめる）
- GET  /api/app/visits                           … 今日の自分の商談記録
- GET  /api/app/visits/{record_id}               … 日報（処理の状態と要約・構造化項目）。自分の記録だけ
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field, field_validator

from app import visits
from app.client_services import ClientServices
from app.deps import AppUserDep, RuntimeDep
from app.errors import ConfigError, ExternalServiceError
from app.logs import log_event
from app.pipeline.records import lookup_id
from app.recording_token import RECORD_ID_RE, TokenError, compute_expiry, issue
from app.runtime import Runtime
from app.visit_draft import issue_draft, verify_draft

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/app", tags=["app"])

MAX_CONTACTS = 20


@router.get("/me")
async def me(user: AppUserDep, rt: RuntimeDep) -> dict[str, Any]:
    cs = rt.client_services(user.client_id)
    config = cs.config
    return {
        "client_id": user.client_id,
        "client_name": config.display_name,
        "user": {"id": user.user_id, "name": user.name, "email": user.email},
        "gps_available": bool(config.app and config.app.maps_api_key),
        "dry_run": cs.dry_run,
        # 動画の解析（/app/videos.html）を使えるか
        "video_analysis": config.features.video_analysis,
    }


class SearchRequest(BaseModel):
    q: Annotated[str, Field(min_length=1, max_length=100)]


@router.post("/accounts/search")
async def search(body: SearchRequest, user: AppUserDep, rt: RuntimeDep) -> dict[str, Any]:
    cs = rt.client_services(user.client_id)
    hits = await visits.search_accounts(await cs.crm(), cs.field_map, body.q)
    log_event(logger, "app.searched", client_id=user.client_id, query_chars=len(body.q), results=len(hits))
    return {"accounts": [h.as_dict() for h in hits]}


class NearbyRequest(BaseModel):
    lat: Annotated[float, Field(ge=-90, le=90)]
    lng: Annotated[float, Field(ge=-180, le=180)]


@router.post("/accounts/nearby")
async def nearby(body: NearbyRequest, user: AppUserDep, rt: RuntimeDep) -> dict[str, Any]:
    cs = rt.client_services(user.client_id)
    geocoder = await cs.geocoder()
    if geocoder is None:
        raise HTTPException(
            status.HTTP_501_NOT_IMPLEMENTED, "GPS の候補は設定されていません（地図のキーが未設定）"
        )
    place = await geocoder.reverse(body.lat, body.lng)
    hits = await visits.nearby_accounts(await cs.crm(), cs.field_map, place) if place.city else []
    log_event(logger, "app.nearby", client_id=user.client_id, found_place=bool(place.city), results=len(hits))
    return {"place": place.label, "accounts": [h.as_dict() for h in hits]}


@router.get("/accounts/{account_id}/contacts")
async def contacts(account_id: str, user: AppUserDep, rt: RuntimeDep) -> dict[str, Any]:
    if not visits.ZOHO_ID_RE.match(account_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "顧客企業が見つかりません")
    cs = rt.client_services(user.client_id)
    found = await visits.account_contacts(await cs.crm(), cs.field_map, account_id)
    return {"contacts": found}


class VisitRequest(BaseModel):
    # 既存の顧客企業を選んだときの ID。新規顧客なら空
    account_id: str | None = None
    # 新規顧客の会社名（既存の顧客企業を選んだときは CRM の名前を使う）
    account_name: Annotated[str, Field(max_length=100)] = ""
    new_customer: bool = False
    # 何も入力せずに録音（訪問先・担当者なし）。処理が終わると状態は「取引先未設定」になり、訪問先はあとで CRM で入れる
    quick: bool = False
    # 選んだ担当者の名前（CRM の連絡先の名前と、手で足した名前）
    contacts: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=60)]], Field(max_length=MAX_CONTACTS)
    ] = []
    # 選んだ担当者のうち CRM の連絡先の ID（先方担当者（連絡先）に紐づける）
    contact_ids: Annotated[list[str], Field(max_length=MAX_CONTACTS)] = []
    # true なら、ここでは商談記録を作らない。録音ページで「録音開始」を押したときに作る（2026-12-16 ユーザーの指示）
    defer: bool = False
    # 画面が記録しようとしている会社（URL の ?c=）。ログインの会社と違えば作らない（2026-12-24。マルサン木型とデモを取り違えない）
    client: Annotated[str, Field(max_length=32)] = ""

    @field_validator("account_id")
    @classmethod
    def check_account_id(cls, value: str | None) -> str | None:
        if value is not None and not visits.ZOHO_ID_RE.match(value):
            raise ValueError("account_id の形式が不正です")
        return value

    @field_validator("contact_ids")
    @classmethod
    def check_contact_ids(cls, value: list[str]) -> list[str]:
        if any(not visits.ZOHO_ID_RE.match(v) for v in value):
            raise ValueError("contact_ids の形式が不正です")
        return value


@router.post("/visits")
async def create_visit(body: VisitRequest, user: AppUserDep, rt: RuntimeDep) -> dict[str, Any]:
    if body.client and body.client != user.client_id:
        log_event(
            logger, "app.client_mismatch", logging.WARNING, client_id=user.client_id, page_client=body.client
        )
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "別の会社の CRM にログインしています。この会社の CRM のアカウントでログインし直してください",
        )
    cs = rt.client_services(user.client_id)
    visit = await _prepare_visit(body, user.user_id, cs)
    if body.defer:
        # 記録はまだ作らない。録音ページの「録音開始」で POST /visits/commit を呼ぶ
        draft = issue_draft(await rt.recording_secret(), client_id=user.client_id, visit=visit)
        crm = await cs.crm()
        log_event(
            logger,
            "app.visit_drafted",
            client_id=user.client_id,
            user_id=user.user_id,
            new_customer=visit.new_customer,
            quick=visit.quick,
            contacts=len(visit.contacts),
        )
        return {"draft": True, "recording_url": f"/recorder/#v={draft}&app=1", "test": crm.dry_run}
    return await _create_visit_record(rt, cs, visit, deferred=False)


class CommitRequest(BaseModel):
    draft: Annotated[str, Field(min_length=1, max_length=4096)]


@router.post("/visits/commit")
async def commit_visit(body: CommitRequest, rt: RuntimeDep) -> dict[str, Any]:
    """録音ページの「録音開始」で、下書きから商談記録を作る。

    録音ページは Cookie を使わず、録音アプリが渡した下書きの署名で確かめる（下書きはログインした営業にだけ渡している）。
    """
    try:
        draft = verify_draft(await rt.recording_secret(), body.draft)
    except TokenError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc)) from exc
    cs = rt.client_services(draft.client_id)
    return await _create_visit_record(rt, cs, draft.visit, deferred=True)


async def _prepare_visit(body: VisitRequest, user_id: str, cs: ClientServices) -> visits.NewVisit:
    """入力を確かめて、作る商談記録の中身を決める（CRM にはまだ書かない）。"""
    fm = cs.field_map
    crm = await cs.crm()
    account_name = body.account_name.strip()
    names: tuple[str, ...] = tuple(dict.fromkeys(n.strip() for n in body.contacts if n.strip()))
    if body.quick:
        account_id, account_name, names = None, "", ()
    elif body.new_customer:
        if not account_name:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "新規顧客の会社名を入れてください")
        account_id = None
    else:
        if not body.account_id:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "訪問先を選んでください")
        account = await crm.get_record(fm.standard.accounts_module, body.account_id)
        if account is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "顧客企業が見つかりません")
        account_id = body.account_id
        account_name = str(account.get(fm.standard.account_name) or account_name)
    # 紐づけるのは、その顧客企業の連絡先だと確かめられた人だけ
    contact_ids: tuple[str, ...] = ()
    if account_id and body.contact_ids:
        allowed = {c["id"] for c in await visits.account_contacts(crm, fm, account_id)}
        contact_ids = tuple(i for i in dict.fromkeys(body.contact_ids) if i in allowed)
    return visits.NewVisit(
        owner_id=user_id,
        account_id=account_id,
        account_name=account_name,
        new_customer=body.new_customer and not body.quick,
        contacts=names,
        contact_ids=contact_ids,
        quick=body.quick,
    )


async def _create_visit_record(
    rt: Runtime, cs: ClientServices, visit: visits.NewVisit, *, deferred: bool
) -> dict[str, Any]:
    """商談記録を作り、録音ページのトークンを出す。"""
    fm = cs.field_map
    crm = await cs.crm()
    contact_ids = visit.contact_ids
    link_field = await cs.contacts_link_field() if contact_ids else None
    now = datetime.now(ZoneInfo(cs.config.timezone))
    module = fm.meeting_record.module
    linked = len(contact_ids) if link_field else 0
    try:
        record_id = await crm.create_record(
            module, visits.visit_record(visit, fm, now, link_field=link_field)
        )
    except ExternalServiceError as exc:
        # 先方担当者（連絡先）の書き方・権限が合わずに断られても、録音は止めない（名前は「先方担当者」に残る）。
        # 紐づけを外して1度だけ作り直す（docs/unverified-apis.md の A8）
        if not linked or exc.status is None or not 400 <= exc.status < 500 or exc.status == 429:
            raise
        log_event(
            logger,
            "app.contacts_link_failed",
            logging.WARNING,
            client_id=cs.client_id,
            status=exc.status,
            error_code=exc.code,
        )
        linked = 0
        record_id = await crm.create_record(module, visits.visit_record(visit, fm, now))
    if not RECORD_ID_RE.match(record_id):
        raise ConfigError("商談記録の ID を受け取れませんでした")
    expires_at = compute_expiry(now=time.time(), start_at=None, ttl_hours=rt.settings.recording_url_ttl_hours)
    # DRY_RUN では CRM に記録を作らないので、録音ページはテスト（処理しない）で開く
    token = issue(
        await rt.recording_secret(),
        client_id=cs.client_id,
        record_id=record_id,
        expires_at=expires_at,
        test=crm.dry_run,
    )
    log_event(
        logger,
        "app.visit_created",
        client_id=cs.client_id,
        user_id=visit.owner_id,
        record_id=record_id,
        new_customer=visit.new_customer,
        quick=visit.quick,
        contacts=len(visit.contacts),
        linked_contacts=linked,
        dry_run=crm.dry_run,
        deferred=deferred,
    )
    return {
        "record_id": record_id,
        "token": token,
        "recording_url": f"/recorder/#t={token}&app=1",
        "test": crm.dry_run,
    }


@router.get("/visits")
async def todays_visits(user: AppUserDep, rt: RuntimeDep) -> dict[str, Any]:
    cs = rt.client_services(user.client_id)
    now = datetime.now(ZoneInfo(cs.config.timezone))
    found = await visits.list_visits(await cs.crm(), cs.field_map, user.user_id, now)
    return {"date": now.date().isoformat(), "visits": found}


@router.get("/visits/{record_id}")
async def visit_detail(record_id: str, user: AppUserDep, rt: RuntimeDep) -> dict[str, Any]:
    if not visits.ZOHO_ID_RE.match(record_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "商談記録が見つかりません")
    cs = rt.client_services(user.client_id)
    fm = cs.field_map
    record = await (await cs.crm()).get_record(fm.meeting_record.module, record_id)
    # 自分の記録だけ見せる（ほかの人の記録は「無い」と同じ応答にする）
    if record is None or lookup_id(record.get(fm.meeting_record.owner)) != user.user_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "商談記録が見つかりません")
    return visits.visit_detail(record, fm)
