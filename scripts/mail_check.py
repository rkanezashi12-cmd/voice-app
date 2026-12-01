"""Gmail（SMTP）にログインできるかを確かめる。scripts/setup_mail.sh から呼ぶ（Cloud Shell）。

    SMTP_FROM=... SMTP_TO=a@x,b@y SMTP_PASSWORD=... python3 scripts/mail_check.py login [--send-test]

465（SMTPS）でつながらなければ 587（STARTTLS）も試す。パスワードは環境変数で受け取り、画面には出さない。
終了コード：0＝465 で通った、4＝587 で通った、1＝ログインできない（パスワードなど）、3＝どちらのポートにもつながらない
"""

from __future__ import annotations

import os
import smtplib
import ssl
import sys
from email.message import EmailMessage

HOST = "smtp.gmail.com"
EXIT_FOR_PORT = {465: 0, 587: 4}


class LoginFailed(Exception):
    pass


def _try(port: int, user: str, password: str, to: list[str], send_test: bool) -> None:
    context = ssl.create_default_context()
    if port == 465:
        server: smtplib.SMTP = smtplib.SMTP_SSL(HOST, port, timeout=30, context=context)
    else:
        server = smtplib.SMTP(HOST, port, timeout=30)
    with server as s:
        if port == 587:
            s.starttls(context=context)
        try:
            s.login(user, password)
        except smtplib.SMTPAuthenticationError as exc:
            raise LoginFailed from exc
        print(f"ログインできました（ポート {port}）。")
        if send_test:
            msg = EmailMessage()
            msg["Subject"] = "【テスト】商談の文字起こし・要約のメール通知"
            msg["From"] = user
            msg["To"] = ", ".join(to)
            msg.set_content(
                "メール通知の設定のテストです。このメールが届けば、送信元と宛先は正しく設定されています。\n"
            )
            s.send_message(msg)
            print(
                f"テストのメールを {len(to)} 件の宛先に送りました。迷惑メールのフォルダも確認してください。"
            )


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] != "login":
        print(__doc__)
        return 2
    user = os.environ["SMTP_FROM"]
    to = [a for a in os.environ.get("SMTP_TO", "").split(",") if a]
    for port, code in EXIT_FOR_PORT.items():
        try:
            _try(port, user, os.environ["SMTP_PASSWORD"], to, "--send-test" in argv[2:])
            return code
        except LoginFailed:
            print(
                "ログインできませんでした（アドレスかアプリパスワードが違う、または 2 段階認証が無効）。",
                file=sys.stderr,
            )
            return 1
        except (smtplib.SMTPException, OSError) as exc:
            print(f"ポート {port} でつながりませんでした（{type(exc).__name__}）。", file=sys.stderr)
    return 3


if __name__ == "__main__":
    sys.exit(main(sys.argv))
