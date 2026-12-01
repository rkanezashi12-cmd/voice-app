"""処理が終わったときのメール通知（features.mail_notification。docs/mail-notification.md）。"""

from __future__ import annotations

import logging
import smtplib
from datetime import date
from email import message_from_bytes
from email.policy import default as default_policy
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.clients import ClientConfig, MailConfig
from app.errors import ExternalServiceError
from app.pipeline import notify
from app.pipeline.models import MeetingContext, NextAction, SummaryResult
from app.pipeline.process import run_process
from app.runtime import Runtime
from app.services.mailer import Mail, Mailer
from tests.conftest import F, FakeCrm, FakeRecall
from tests.test_pipeline import RECALL_TRANSCRIPT, bot_request, meeting_record

MAIL_CFG = {
    "to": ["notify@example.com"],
    "from_address": "sender@example.com",
    "password": "env:TEST_SMTP_PASSWORD",
}
CTX = MeetingContext(
    client_id="monodemo",
    record_id="5001",
    meeting_date=date(2026, 12, 1),
    account_name="カスタマー株式会社",
    meeting_type="オンライン",
    capture_method="ボット",
)
SUMMARY = SummaryResult(
    summary="新製品の見積もりについて話した。",
    issues=["納期が長い"],
    needs=["短納期"],
    next_actions=[NextAction(action="見積書を送る", due="2026-12-05")],
)


# ---- 設定 ----


def test_mail_config_requires_secret_ref_and_addresses() -> None:
    cfg = MailConfig.model_validate(MAIL_CFG)
    assert cfg.smtp_host == "smtp.gmail.com" and cfg.smtp_port == 465
    with pytest.raises(ValidationError):
        MailConfig.model_validate({**MAIL_CFG, "password": "生のパスワード"})
    with pytest.raises(ValidationError):
        MailConfig.model_validate({**MAIL_CFG, "to": ["not-an-address"]})
    with pytest.raises(ValidationError):
        MailConfig.model_validate({**MAIL_CFG, "to": []})
    with pytest.raises(ValidationError):
        MailConfig.model_validate({**MAIL_CFG, "smtp_port": 25})


def test_mail_is_off_by_default() -> None:
    cfg = ClientConfig.model_validate({"client_id": "x"})
    assert cfg.mail is None and cfg.features.mail_notification is False


# ---- 中身 ----


def test_build_mail_puts_summary_in_body_and_full_text_in_attachment() -> None:
    mail = notify.build_mail(
        CTX,
        SUMMARY,
        "山田: こんにちは",
        status_value="完了",
        record_url="https://crm.example/x",
        test_records=True,
    )
    assert mail.subject == "【TEST】【商談記録】2026-12-01 カスタマー株式会社"
    for text in (
        "■ 要約",
        "新製品の見積もり",
        "■ 課題",
        "・納期が長い",
        "■ 次のアクション",
        "期限: 2026-12-05",
        "https://crm.example/x",
        "状態: 完了",
    ):
        assert text in mail.body
    assert "■ 予算" not in mail.body, "空の項目は出さない"
    [att] = mail.attachments
    assert att.filename == "文字起こし全文_2026-12-01.txt"
    assert att.content.decode("utf-8") == "﻿山田: こんにちは"


def test_subject_without_test_prefix_and_account() -> None:
    ctx = MeetingContext(client_id="monodemo", record_id=None, meeting_date=date(2026, 12, 1))
    mail = notify.build_mail(
        ctx, SummaryResult(), "x", status_value="取引先未設定", record_url=None, test_records=False
    )
    assert mail.subject == "【商談記録】2026-12-01 取引先未設定"
    assert "CRM の商談記録" not in mail.body


def test_message_headers_and_japanese_attachment_name() -> None:
    mailer = Mailer(
        host="h", port=465, username="u", password="p", from_address="sender@example.com", dry_run=False
    )
    mail = notify.build_mail(CTX, SUMMARY, "全文", status_value="完了", record_url=None, test_records=False)
    raw = mailer.build(mail, ("a@example.com", "b@example.com")).as_bytes()
    parsed = message_from_bytes(raw, policy=default_policy)
    assert parsed["To"] == "a@example.com, b@example.com"
    assert parsed["Subject"] == mail.subject
    assert "新製品の見積もり" in parsed.get_body(("plain",)).get_content()
    [att] = list(parsed.iter_attachments())
    assert att.get_filename() == "文字起こし全文_2026-12-01.txt"
    assert att.get_content().lstrip("﻿") == "全文"
    assert att.get_content_charset() == "utf-8", "charset が無いと受け取った側で文字化けする"


# ---- 送信 ----


class FakeSmtp:
    """smtplib.SMTP の代わり。failures の例外を順に投げてから成功する。"""

    def __init__(self, failures: list[Exception]) -> None:
        self.failures = failures
        self.sent: list[Any] = []
        self.logins: list[tuple[str, str]] = []
        self.connects = 0

    def factory(self, host: str, port: int, timeout: float) -> FakeSmtp:
        self.connects += 1
        return self

    def __enter__(self) -> FakeSmtp:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def login(self, user: str, password: str) -> None:
        self.logins.append((user, password))

    def send_message(self, msg: Any) -> None:
        if self.failures:
            raise self.failures.pop(0)
        self.sent.append(msg)


def make_mailer(smtp: FakeSmtp, *, dry_run: bool = False) -> Mailer:
    return Mailer(
        host="smtp.example.com",
        port=465,
        username="u@example.com",
        password="app-pass",
        from_address="sender@example.com",
        dry_run=dry_run,
        smtp_factory=smtp.factory,
        base_delay=0,
    )


MAIL = Mail(subject="s", body="b")
TO = ("notify@example.com",)


async def test_send_logs_in_and_sends() -> None:
    smtp = FakeSmtp([])
    assert await make_mailer(smtp).send(MAIL, TO) is True
    assert smtp.logins == [("u@example.com", "app-pass")]
    assert len(smtp.sent) == 1


async def test_dry_run_does_not_connect() -> None:
    smtp = FakeSmtp([])
    assert await make_mailer(smtp, dry_run=True).send(MAIL, TO) is False
    assert smtp.connects == 0


async def test_temporary_errors_are_retried() -> None:
    smtp = FakeSmtp([smtplib.SMTPServerDisconnected("x"), smtplib.SMTPResponseException(421, b"busy")])
    assert await make_mailer(smtp).send(MAIL, TO) is True
    assert smtp.connects == 3


async def test_auth_and_permanent_errors_are_not_retried() -> None:
    smtp = FakeSmtp([smtplib.SMTPAuthenticationError(535, b"bad credentials")])
    with pytest.raises(ExternalServiceError) as exc:
        await make_mailer(smtp).send(MAIL, TO)
    assert exc.value.retryable is False and smtp.connects == 1
    smtp = FakeSmtp([smtplib.SMTPResponseException(550, b"rejected")])
    with pytest.raises(ExternalServiceError):
        await make_mailer(smtp).send(MAIL, TO)
    assert smtp.connects == 1


async def test_gives_up_after_three_retries() -> None:
    smtp = FakeSmtp([OSError("down")] * 5)
    with pytest.raises(ExternalServiceError) as exc:
        await make_mailer(smtp).send(MAIL, TO)
    assert exc.value.retryable is True and smtp.connects == 4


# ---- 共通処理から ----


class RecordingMailer:
    def __init__(self, error: Exception | None = None) -> None:
        self.sent: list[tuple[Mail, tuple[str, ...]]] = []
        self.error = error

    async def send(self, mail: Mail, to: tuple[str, ...], **_: Any) -> bool:
        if self.error:
            raise self.error
        self.sent.append((mail, to))
        return True


def enable_mail(runtime: Runtime, mailer: RecordingMailer) -> None:
    cs = runtime.client_services("default")
    features = cs.config.features.model_copy(update={"mail_notification": True})
    cs.config = cs.config.model_copy(
        update={"features": features, "mail": MailConfig.model_validate(MAIL_CFG)}
    )
    cs.mail = mailer


async def test_pipeline_sends_mail_after_saving_the_report(
    runtime: Runtime, crm: FakeCrm, recall: FakeRecall
) -> None:
    mailer = RecordingMailer()
    enable_mail(runtime, mailer)
    crm.modules = [{"api_name": F.module, "module_name": "CustomModule13"}]
    crm.add(F.module, "5001", meeting_record())
    recall.add_bot("bot-1", "5001", transcript=RECALL_TRANSCRIPT)
    outcome = await run_process(runtime, bot_request(), final_attempt=False)
    assert outcome.status == "done"
    [(mail, to)] = mailer.sent
    assert to == ("notify@example.com",)
    assert "【商談記録】" in mail.subject and "日報" not in mail.subject
    assert "https://crm.zoho.com/crm/demo2/tab/CustomModule13/5001" in mail.body
    [att] = mail.attachments
    assert att.filename.endswith(".txt") and len(att.content) > 10


async def test_pipeline_does_not_send_when_feature_is_off(
    runtime: Runtime, crm: FakeCrm, recall: FakeRecall
) -> None:
    mailer = RecordingMailer()
    runtime.client_services("default").mail = mailer
    crm.add(F.module, "5001", meeting_record())
    recall.add_bot("bot-1", "5001", transcript=RECALL_TRANSCRIPT)
    assert (await run_process(runtime, bot_request(), final_attempt=False)).status == "done"
    assert mailer.sent == []


async def test_mail_failure_does_not_fail_the_process(
    runtime: Runtime, crm: FakeCrm, recall: FakeRecall, caplog: pytest.LogCaptureFixture
) -> None:
    enable_mail(runtime, RecordingMailer(ExternalServiceError("smtp", "down", retryable=True)))
    crm.add(F.module, "5001", meeting_record())
    recall.add_bot("bot-1", "5001", transcript=RECALL_TRANSCRIPT)
    with caplog.at_level(logging.WARNING):
        outcome = await run_process(runtime, bot_request(), final_attempt=False)
    assert outcome.status == "done", "日報は書けているので、メールが送れなくても完了"
    assert any("mail.failed" in r.getMessage() for r in caplog.records)


# ---- Cloud Run からのテストの1通（ops の mail-test → /internal/mail-test） ----


def test_internal_mail_test_sends_one_check_mail(client: TestClient, runtime: Runtime) -> None:
    mailer = RecordingMailer()
    enable_mail(runtime, mailer)
    res = client.post("/internal/mail-test", json={"client_id": "default"})
    assert res.json() == {"status": "sent"}
    [(mail, to)] = mailer.sent
    assert to == ("notify@example.com",) and "テスト" in mail.subject and mail.attachments == []


def test_internal_mail_test_reports_not_configured(client: TestClient) -> None:
    assert client.post("/internal/mail-test", json={"client_id": "default"}).json() == {
        "status": "not_configured"
    }


def test_internal_mail_test_failure_is_not_retried(client: TestClient, runtime: Runtime) -> None:
    enable_mail(runtime, RecordingMailer(ExternalServiceError("smtp", "down", retryable=True)))
    res = client.post("/internal/mail-test", json={"client_id": "default"})
    assert res.status_code == 200, "503 にすると Cloud Tasks が再試行して何通も届く"
    assert res.json()["status"] == "failed"
