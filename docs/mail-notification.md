# 処理が終わったときのメール通知（クライアントの features.mail_notification）

文字起こし・要約が終わって CRM の商談記録に日報を書いたあと、決めた宛先にメールで知らせる。
2026-12-01 ユーザーの依頼で、**ものづくりSFAデモ2（`monodemo`）だけ**で使う。マルサン木型（`default`）には付けない
（`setup_mail.sh` と `client_mode.sh --mail-on` は `default` を断る）。

## メールの中身

| 部分 | 中身 |
|---|---|
| 件名 | `【商談記録】<商談日> <取引先>`（件名に「日報」は入れない。2026-12-01 ユーザーの指示。【TEST】を付ける設定のときは先頭に `【TEST】`。monodemo は 2026-12-01 から付けない） |
| 本文 | 商談日・取引先・商談形態・取得方法・状態・CRM の商談記録への URL、要約・課題・ニーズ・次のアクション・分類・競合・予算・決裁者（空の項目は出さない） |
| 添付 | 文字起こしの全文 `文字起こし全文_<商談日>.txt`（UTF-8、BOM 付き。CRM の添付ファイルと同じ形） |

- 送るのは、ボット・対面録音・録音アプリ・デスクトップのどれでも、共通処理（`app/pipeline/process.py`）が日報を書き終えたとき。
  ニーズ分析・動画の解析では送らない
- **dry_run（CRM に書き込まない）の間は送らない**（ログ `mail.dry_run` だけ出す）。CRM の書き込みと同じく、外への送信だから
- 送れなくても処理は「完了」のまま（日報は CRM に書けているため。ログ `mail.failed`）。一時的な失敗は3回まで再試行する
- ログには宛先・件名・本文を出さない（宛先の数・添付の大きさだけ）

## 送り方

GCP（Cloud Run）にはメールを送る機能が無いので、**Gmail の SMTP（smtp.gmail.com:465）とアプリパスワード**で送る
（2026-12-01 ユーザーの判断）。GCP は 25 番ポートの送信を止めているので、465（SMTPS）を使う
（Cloud Run から 465 で送れること・Gmail の送信の上限は未確認。docs/unverified-apis.md の MAIL1〜MAIL3）。

- 送信元：Gmail のアカウント（2 段階認証を有効にし、アプリパスワードを作る）
- 宛先：`setup_mail.sh` で入れる（リポジトリは公開なので、アドレスはリポジトリに書かない）
- パスワード：Secret Manager の `<クライアント>-mail-smtp-password`（`monodemo-mail-smtp-password`）

会社のメール（funaisoken.co.jp）で迷惑メールに入る場合は、受け取る側で送信元のアドレスを「迷惑メールではない」にする。

## 設定する（Cloud Shell。アプリパスワードを入れるので Claude ではなくユーザーが実行する）

1. 送信元の Gmail で 2 段階認証を有効にし、https://myaccount.google.com/apppasswords でアプリパスワードを作る（名前は「商談音声日報」など）
2. Cloud Shell で、1行ずつ実行する

   ```bash
   cd ~/voice-app && git pull && bash scripts/marusan_snapshot.sh save
   APP_CLIENT=monodemo bash scripts/setup_mail.sh
   bash scripts/marusan_snapshot.sh check
   ```

   聞かれる順：送信元の Gmail アドレス → 宛先（複数はカンマ区切り）→ アプリパスワード（表示されない。空白は入っていてもよい）
   → テストのメールを送るか → 保存してよいか。Gmail にログインできなければ何も保存しない。

3. `monodemo` が dry_run の間は送られない。書き込みに切り替えるのはユーザーの指示があるとき（`client_mode.sh --write`）

## Cloud Run から送れるか確かめる（ops の mail-test）

Claude が ops の `mail-test`（client=monodemo）を起動する。Cloud Run から宛先にテストのメールを1通送り、結果を Actions のログに出す
（`mail.test_sent`＝送れた／`mail.test_failed` と理由／`mail.test_not_configured`＝setup_mail.sh がまだ）。宛先・本文はログに出さない。

Cloud Shell から Gmail につながらないこともある（2026-12-01：`SMTPServerDisconnected`。Cloud Shell の通信の制限の可能性。未確認）。
`setup_mail.sh` は 465 でつながらなければ 587 も試し、どちらもだめなら「確かめずに保存するか」を聞く。その場合は保存のあとに mail-test で確かめる。

## 止める・再開する

Claude が ops で行える（パスワードは変えない）：ops の `client-mode`、client=monodemo、option=`--mail-off` / `--mail-on`。
送信元・宛先・パスワードを変えるときは、もう一度 `setup_mail.sh`（保存済みのパスワードは Enter で使える）。
