"""Cloud Tasks からだけ呼ばれる内部エンドポイント（OIDC トークンを検証する）。

- POST /internal/recall-event … Webhook の中身を処理（状態の書き込み、共通処理を積む）
- POST /internal/process      … 共通処理（入口非依存）
- POST /internal/needs-analyze … ニーズ分析（app/needs/analysis.py）
- POST /internal/video-batch   … 置いてある動画ごとに解析を積む（app/videos/analysis.py）
- POST /internal/video-analyze … 動画1本の解析
- POST /internal/mail-test     … メール通知のテストを1通送る（ops の mail-test。docs/mail-notification.md）

503 を返すと Cloud Tasks が再試行する。再試行しても直らない失敗は 200 を返して CRM に「失敗」を記録済み。
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.deps import RuntimeDep, TasksOidcDep
from app.errors import AppError
from app.logs import log_event
from app.needs.analysis import NeedsAnalysisTask, run_needs_analysis
from app.pipeline import notify
from app.pipeline.process import ProcessRequest, run_process
from app.pipeline.recall_flow import handle_recall_event
from app.videos.analysis import VideoBatchTask, VideoTask, enqueue_videos, run_video_analysis

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/internal", tags=["internal"], dependencies=[TasksOidcDep])


class RecallEventTask(BaseModel):
    client_id: str
    webhook_id: str | None = None
    payload: dict[str, Any]


def _retry_count(request: Request) -> int:
    try:
        return int(request.headers.get("X-CloudTasks-TaskRetryCount", "0"))
    except ValueError:
        return 0


@router.post("/recall-event")
async def recall_event(body: RecallEventTask, request: Request, rt: RuntimeDep) -> JSONResponse:
    try:
        result = await handle_recall_event(rt, body.client_id, body.payload)
    except AppError as exc:
        final = _retry_count(request) + 1 >= rt.settings.tasks_max_attempts
        log_event(
            logger,
            "recall_event.failed",
            logging.ERROR if final or not exc.retryable else logging.WARNING,
            client_id=body.client_id,
            error_code=exc.code,
            error=exc.message,
        )
        if exc.retryable and not final:
            return JSONResponse({"status": "retry"}, status_code=503)
        return JSONResponse({"status": "failed", "message": exc.message})
    return JSONResponse({"status": result})


@router.post("/process")
async def process(body: ProcessRequest, request: Request, rt: RuntimeDep) -> JSONResponse:
    final = _retry_count(request) + 1 >= rt.settings.tasks_max_attempts
    outcome = await run_process(rt, body, final_attempt=final)
    code = 503 if outcome.status == "retry" else 200
    return JSONResponse({"status": outcome.status, "record_id": outcome.record_id}, status_code=code)


@router.post("/needs-analyze")
async def needs_analyze(body: NeedsAnalysisTask, request: Request, rt: RuntimeDep) -> JSONResponse:
    final = _retry_count(request) + 1 >= rt.settings.tasks_max_attempts
    try:
        result = await run_needs_analysis(rt, body, final_attempt=final)
    except AppError as exc:
        # 分析の中の失敗は、最後の試行なら「ニーズ分析」に記録済み。ここに来るのは、まだ再試行するものか、記録を書けなかったもの
        retry = exc.retryable and not final
        log_event(
            logger,
            "needs.retry" if retry else "needs.aborted",
            logging.WARNING if retry else logging.ERROR,
            client_id=body.client_id,
            record_id=body.record_id,
            error_code=exc.code,
            error=exc.message,
        )
        if retry:
            return JSONResponse({"status": "retry"}, status_code=503)
        return JSONResponse({"status": "failed", "message": exc.message})
    return JSONResponse({"status": result, "record_id": body.record_id})


@router.post("/video-batch")
async def video_batch(body: VideoBatchTask, request: Request, rt: RuntimeDep) -> JSONResponse:
    final = _retry_count(request) + 1 >= rt.settings.tasks_max_attempts
    try:
        count = await enqueue_videos(rt, body)
    except AppError as exc:
        retry = exc.retryable and not final
        log_event(
            logger,
            "video.batch_retry" if retry else "video.batch_failed",
            logging.WARNING if retry else logging.ERROR,
            client_id=body.client_id,
            error_code=exc.code,
            error=exc.message,
        )
        if retry:
            return JSONResponse({"status": "retry"}, status_code=503)
        return JSONResponse({"status": "failed", "message": exc.message})
    return JSONResponse({"status": "enqueued", "videos": count})


@router.post("/video-analyze")
async def video_analyze(body: VideoTask, request: Request, rt: RuntimeDep) -> JSONResponse:
    final = _retry_count(request) + 1 >= rt.settings.tasks_max_attempts
    try:
        result = await run_video_analysis(rt, body, final_attempt=final)
    except AppError as exc:
        # ここに来るのは、まだ再試行する失敗だけ（最後の試行の失敗は商談記録に「失敗」を書いてある）
        log_event(
            logger,
            "video.retry",
            logging.WARNING,
            client_id=body.client_id,
            error_code=exc.code,
            error=exc.message,
        )
        return JSONResponse({"status": "retry"}, status_code=503)
    return JSONResponse({"status": result})


class MailTestTask(BaseModel):
    client_id: str


@router.post("/mail-test")
async def mail_test(body: MailTestTask, rt: RuntimeDep) -> JSONResponse:
    """Cloud Run からメール通知のテストを1通送る。結果はログ（mail.test_*）に出す。再試行はしない（何通も届かないように）。"""
    try:
        cs = rt.client_services(body.client_id)
        mailer = await cs.mailer()
        mail_cfg = cs.config.mail
        if mailer is None or mail_cfg is None:
            log_event(logger, "mail.test_not_configured", logging.WARNING, client_id=body.client_id)
            return JSONResponse({"status": "not_configured"})
        sent = await mailer.send(notify.check_mail(), mail_cfg.to, client_id=body.client_id)
    except AppError as exc:
        log_event(
            logger,
            "mail.test_failed",
            logging.ERROR,
            client_id=body.client_id,
            error_code=exc.code,
            error=exc.message,
        )
        return JSONResponse({"status": "failed", "message": exc.message})
    log_event(logger, "mail.test_sent" if sent else "mail.test_dry_run", client_id=body.client_id)
    return JSONResponse({"status": "sent" if sent else "dry_run"})
