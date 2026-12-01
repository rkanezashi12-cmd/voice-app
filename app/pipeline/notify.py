"""処理が終わったときのメール通知の中身（件名・本文・添付）。docs/mail-notification.md

本文に要約・課題・ニーズ・次のアクションなど、文字起こしの全文は .txt の添付ファイルにする。
"""

from __future__ import annotations

from app.pipeline import formatting as fmt
from app.pipeline.models import MeetingContext, SummaryResult
from app.services.mailer import Attachment, Mail

TEST_PREFIX = "【TEST】"


def transcript_filename(ctx: MeetingContext) -> str:
    return f"文字起こし全文_{ctx.meeting_date.isoformat()}.txt"


def build_mail(
    ctx: MeetingContext,
    summary: SummaryResult,
    full_text: str,
    *,
    status_value: str,
    record_url: str | None,
    test_records: bool,
) -> Mail:
    account = ctx.account_name or "取引先未設定"
    subject = f"【商談記録】{ctx.meeting_date.isoformat()} {account}"
    if test_records:
        subject = TEST_PREFIX + subject

    lines = ["商談の文字起こしと要約が終わりました。", ""]
    lines.append(f"商談日: {ctx.meeting_date.isoformat()}")
    lines.append(f"取引先: {account}")
    if ctx.meeting_type:
        lines.append(f"商談形態: {ctx.meeting_type}")
    if ctx.capture_method:
        lines.append(f"取得方法: {ctx.capture_method}")
    lines.append(f"状態: {status_value}")
    if record_url:
        lines.append(f"CRM の商談記録: {record_url}")

    sections: list[tuple[str, str | None]] = [
        ("要約", summary.summary),
        ("課題", fmt.bullets(summary.issues)),
        ("ニーズ", fmt.bullets(summary.needs)),
        ("次のアクション", fmt.format_next_actions(summary.next_actions)),
        ("分類", summary.category),
        ("競合", fmt.bullets(summary.competitors)),
        ("予算", summary.budget),
        ("決裁者", summary.decision_maker),
    ]
    for title, text in sections:
        if text and text.strip():
            lines += ["", f"■ {title}", text.strip()]

    lines += [
        "",
        f"文字起こしの全文は添付ファイル（{transcript_filename(ctx)}、{len(full_text):,} 文字）をご覧ください。",
        "",
        "※ このメールは商談の文字起こし・要約のシステムから自動で送っています。",
    ]
    # 先頭に BOM を付ける（Windows のメモ帳・Excel で文字化けしないように。CRM の添付と同じ）
    attachment = Attachment(transcript_filename(ctx), ("﻿" + full_text).encode("utf-8"))
    return Mail(subject=subject, body="\n".join(lines) + "\n", attachments=[attachment])


def check_mail() -> Mail:
    """設定の確認用（ops の mail-test）。Cloud Run から送れるかを確かめる。"""
    body = (
        "メール通知の設定のテストです（Cloud Run から送っています）。\n"
        "このメールが届けば、商談の文字起こし・要約が終わったときのメールも届きます。\n"
    )
    return Mail(subject="【テスト】商談の文字起こし・要約のメール通知（Cloud Run）", body=body)
