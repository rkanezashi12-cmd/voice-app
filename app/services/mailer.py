"""SMTP でメールを送る（処理が終わったときの通知。docs/mail-notification.md）。

- GCP にはメール送信の機能が無いので、SMTP で送る（既定は Gmail の smtp.gmail.com:465 とアプリパスワード）
- 送信は smtplib（同期）をスレッドで動かす
- 一時的な失敗（4xx の応答・切断・通信エラー）は指数バックオフで最大3回。認証の失敗・5xx の応答は再試行しない
- dry_run のときは送らずにログだけ出す
- ログには宛先・件名・本文を出さない（宛先の数・添付の数・大きさだけ）
"""

from __future__ import annotations

import asyncio
import logging
import smtplib
import ssl
from collections.abc import Callable
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from app.errors import ExternalServiceError
from app.logs import log_event

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 30
MAX_ATTEMPTS = 4  # 最初の1回 + 再試行3回


@dataclass(frozen=True)
class Attachment:
    filename: str
    content: bytes
    maintype: str = "text"
    subtype: str = "plain"


@dataclass(frozen=True)
class Mail:
    subject: str
    body: str
    attachments: list[Attachment] = field(default_factory=list)


class Mailer:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        from_address: str,
        dry_run: bool,
        smtp_factory: Callable[..., smtplib.SMTP] | None = None,
        base_delay: float = 1.0,
    ) -> None:
        self._host = host
        self._port = port
        self._username = username
        self._password = password
        self._from = from_address
        self.dry_run = dry_run
        self._factory = smtp_factory
        self._base_delay = base_delay

    def build(self, mail: Mail, to: tuple[str, ...]) -> EmailMessage:
        msg = EmailMessage()
        msg["Subject"] = mail.subject
        msg["From"] = self._from
        msg["To"] = ", ".join(to)
        msg["Date"] = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid(domain=self._from.rsplit("@", 1)[-1])
        msg.set_content(mail.body, charset="utf-8")
        for a in mail.attachments:
            # 日本語のファイル名は RFC 2231 の形（filename*=utf-8''...）で付く。テキストは charset を付けないと
            # 受け取った側で US-ASCII として読まれ、文字化けする
            params = {"charset": "utf-8"} if a.maintype == "text" else None
            msg.add_attachment(
                a.content, maintype=a.maintype, subtype=a.subtype, filename=a.filename, params=params
            )
        return msg

    async def send(self, mail: Mail, to: tuple[str, ...], **log_fields: object) -> bool:
        """送れたら True。dry_run なら送らずに False。失敗は ExternalServiceError。"""
        size = sum(len(a.content) for a in mail.attachments)
        if self.dry_run:
            log_event(
                logger,
                "mail.dry_run",
                recipients=len(to),
                attachments=len(mail.attachments),
                attachment_bytes=size,
                **log_fields,
            )
            return False
        msg = self.build(mail, to)
        for attempt in range(MAX_ATTEMPTS):
            try:
                await asyncio.to_thread(self._send_sync, msg)
                log_event(
                    logger,
                    "mail.sent",
                    recipients=len(to),
                    attachments=len(mail.attachments),
                    attachment_bytes=size,
                    attempts=attempt + 1,
                    **log_fields,
                )
                return True
            except smtplib.SMTPAuthenticationError as exc:
                raise ExternalServiceError(
                    "smtp", "SMTP のログインに失敗しました（アプリパスワードを確認）", status=exc.smtp_code
                ) from exc
            except smtplib.SMTPResponseException as exc:
                temporary = 400 <= exc.smtp_code < 500
                if not temporary or attempt == MAX_ATTEMPTS - 1:
                    raise ExternalServiceError(
                        "smtp", "メールを送れませんでした", status=exc.smtp_code, retryable=temporary
                    ) from exc
            except smtplib.SMTPRecipientsRefused as exc:
                raise ExternalServiceError("smtp", "宛先を受け付けてもらえませんでした") from exc
            except (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, OSError) as exc:
                if attempt == MAX_ATTEMPTS - 1:
                    raise ExternalServiceError(
                        "smtp", f"SMTP サーバーにつながりません（{type(exc).__name__}）", retryable=True
                    ) from exc
            log_event(logger, "mail.retry", logging.WARNING, attempt=attempt + 1, **log_fields)
            await asyncio.sleep(self._base_delay * 2**attempt)
        raise ExternalServiceError("smtp", "メールを送れませんでした", retryable=True)  # pragma: no cover

    def _send_sync(self, msg: EmailMessage) -> None:
        context = ssl.create_default_context()
        if self._factory is not None:
            server = self._factory(self._host, self._port, timeout=TIMEOUT_SECONDS)
        elif self._port == 465:
            server = smtplib.SMTP_SSL(self._host, self._port, timeout=TIMEOUT_SECONDS, context=context)
        else:
            server = smtplib.SMTP(self._host, self._port, timeout=TIMEOUT_SECONDS)
        with server:
            if self._port == 587:
                server.starttls(context=context)
            server.login(self._username, self._password)
            server.send_message(msg)
