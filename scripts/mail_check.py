"""Gmail（SMTP）にログインできるかを確かめる。scripts/setup_mail.sh から呼ぶ（Cloud Shell）。

    SMTP_FROM=... SMTP_TO=a@x,b@y SMTP_PASSWORD=... python3 scripts/mail_check.py login [--send-test]

パスワードは環境変数で受け取り、画面には出さない。--send-test のときだけテストのメールを1通送る。
"""

from __future__ import annotations

import os
import smtplib
import ssl
import sys
from email.message import EmailMessage

HOST = "smtp.gmail.com"
PORT = 465


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] != "login":
        print(__doc__)
        return 2
    user = os.environ["SMTP_FROM"]
    to = [a for a in os.environ.get("SMTP_TO", "").split(",") if a]
    try:
        with smtplib.SMTP_SSL(HOST, PORT, timeout=30, context=ssl.create_default_context()) as s:
            s.login(user, os.environ["SMTP_PASSWORD"])
            print("ログインできました。")
            if "--send-test" in argv[2:]:
                msg = EmailMessage()
                msg["Subject"] = "【テスト】商談音声日報のメール通知"
                msg["From"] = user
                msg["To"] = ", ".join(to)
                msg.set_content(
                    "メール通知の設定のテストです。このメールが届けば、送信元と宛先は正しく設定されています。\n"
                )
                s.send_message(msg)
                print(
                    f"テストのメールを {len(to)} 件の宛先に送りました。迷惑メールのフォルダも確認してください。"
                )
    except smtplib.SMTPAuthenticationError:
        print(
            "ログインできませんでした（アドレスかアプリパスワードが違う、または 2 段階認証が無効）。",
            file=sys.stderr,
        )
        return 1
    except (smtplib.SMTPException, OSError) as exc:
        print(f"Gmail につながりませんでした（{type(exc).__name__}）。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
