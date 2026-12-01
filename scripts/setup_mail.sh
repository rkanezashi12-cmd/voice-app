#!/usr/bin/env bash
# 文字起こし・要約が終わったときのメール通知をつなぐ（Cloud Shell で実行する想定。手順は docs/mail-notification.md）。
#
#   cd ~/voice-app && git pull && bash scripts/marusan_snapshot.sh save
#   APP_CLIENT=monodemo bash scripts/setup_mail.sh
#   bash scripts/marusan_snapshot.sh check
#
# 行うこと（何度実行しても壊れない。CRM には書き込まない。DRY_RUN は変えない）:
#   1. 送信元の Gmail アドレス・宛先・Gmail のアプリパスワードを聞く（パスワードは画面に出さない）
#   2. Gmail にログインできるかを確かめる（メールは送らない。希望すればテストのメールを1通送る）
#   3. Secret Manager に <APP_CLIENT>-mail-smtp-password として保存し、Cloud Run のクライアント設定に
#      mail と features.mail_notification=true を足す（そのクライアントのほかの設定・ほかのクライアントは変えない）
# default（マルサン木型）には使えない（2026-12-01 の依頼は monodemo だけ）。
# 止めるときは APP_CLIENT=<クライアント> bash scripts/client_mode.sh --mail-off
set -euo pipefail
cd "$(dirname "$0")/.."
# Ctrl+Z（一時停止）を効かなくする。「元に戻す」のつもりで押すと、スクリプトが止まったままになって分かりにくいため
trap '' TSTP

# 接続先の GCP（PROJECT・REGION・SERVICE・RUN_SA・TASKS_SA）は deploy/ops.env から読む
# shellcheck source=scripts/lib/env.sh
source scripts/lib/env.sh
APP_CLIENT="${APP_CLIENT:-}"
PASTE_START=$'\e[200~'
PASTE_END=$'\e[201~'
EMAIL_RE='^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$'

step() { printf '\n==== %s\n' "$*"; }
fail() {
  printf 'エラー: %s\n' "$*" >&2
  exit 1
}
on_interrupt() {
  stty echo 2>/dev/null || true
  echo >&2
  echo "中止しました（Cloud Shell の Ctrl+C は、コピーではなく中止です）。やり直すときは ↑ キー → Enter。" >&2
  echo "このあとにアプリパスワードを貼らないでください（ふつうのコマンドとして実行され、画面と履歴に残ります）。" >&2
  exit 130
}
trap on_interrupt INT
yes_no() {
  local answer=""
  while true; do
    read -rp "$1" answer || fail "入力が終わりました（中止します）"
    case "$answer" in
      yes) return 0 ;;
      no) return 1 ;;
    esac
  done
}
clean() {
  local v="$1"
  v="${v#"$PASTE_START"}"
  v="${v%"$PASTE_END"}"
  printf '%s' "$v"
}

[ -n "$APP_CLIENT" ] || fail "使い方: APP_CLIENT=<クライアント> bash scripts/setup_mail.sh"
[[ "$APP_CLIENT" =~ ^[a-z0-9][a-z0-9-]{0,31}$ ]] || fail "APP_CLIENT は英小文字・数字・ハイフン（32文字まで）にしてください"
[ "$APP_CLIENT" != default ] || fail "default（マルサン木型）には使えません（メール通知は monodemo などほかのクライアントだけ）"
SECRET_NAME="${APP_CLIENT}-mail-smtp-password"

step "0. 事前確認"
gcloud config set project "$PROJECT" >/dev/null
if gcloud secrets describe recording-token-secret >/dev/null 2>&1; then
  LOC_FLAG=()
  REF_PREFIX="projects/${PROJECT}/secrets"
elif gcloud secrets describe recording-token-secret --location="$REGION" >/dev/null 2>&1; then
  LOC_FLAG=(--location="$REGION")
  REF_PREFIX="projects/${PROJECT}/locations/${REGION}/secrets"
else
  fail "シークレット recording-token-secret が見つかりません"
fi
SVC_JSON="$(gcloud run services describe "$SERVICE" --region="$REGION" --format=json 2>/dev/null)" ||
  fail "Cloud Run のサービス ${SERVICE} が見つかりません"
# 今の mail の設定（送信元・宛先）を出す。無ければ空
mapfile -t CURRENT < <(SVC_JSON="$SVC_JSON" python3 -c '
import json, os, sys
svc = json.loads(os.environ["SVC_JSON"])
env = {e.get("name"): e.get("value") for e in svc["spec"]["template"]["spec"]["containers"][0].get("env", [])}
clients = json.loads(env.get("CLIENTS_CONFIG_JSON") or "{}").get("clients", {})
if sys.argv[1] not in clients:
    sys.exit(3)
mail = clients[sys.argv[1]].get("mail") or {}
print(mail.get("from_address") or "")
print(",".join(mail.get("to") or []))
' "$APP_CLIENT") || fail "クライアント ${APP_CLIENT} がクライアント設定にありません"
CUR_FROM="${CURRENT[0]:-}"
CUR_TO="${CURRENT[1]:-}"
echo "プロジェクト: ${PROJECT} / クライアント: ${APP_CLIENT}"

step "1. 送信元・宛先・アプリパスワード"
echo "送信元は Gmail のアドレスです。先にそのアカウントで 2 段階認証を有効にし、"
echo "https://myaccount.google.com/apppasswords でアプリパスワード（16文字）を作っておいてください。"
while true; do
  read -rp "送信元の Gmail アドレス${CUR_FROM:+（Enter で ${CUR_FROM}）}: " FROM
  FROM="$(clean "${FROM:-$CUR_FROM}")"
  [[ "$FROM" =~ $EMAIL_RE ]] && break
  echo "メールアドレスの形ではありません。"
done
while true; do
  read -rp "宛先（複数はカンマ区切り）${CUR_TO:+（Enter で ${CUR_TO}）}: " TO
  TO="$(clean "${TO:-$CUR_TO}")"
  TO="${TO// /}"
  ok=1
  IFS=',' read -ra TO_LIST <<<"$TO"
  [ "${#TO_LIST[@]}" -ge 1 ] && [ "${#TO_LIST[@]}" -le 10 ] || ok=""
  for a in "${TO_LIST[@]}"; do [[ "$a" =~ $EMAIL_RE ]] || ok=""; done
  [ -n "$ok" ] && break
  echo "宛先はメールアドレスをカンマ区切りで1〜10件入れてください。"
done
STORED=""
gcloud secrets describe "$SECRET_NAME" "${LOC_FLAG[@]}" >/dev/null 2>&1 && STORED=1
PASSWORD=""
while [ -z "$PASSWORD" ]; do
  read -rsp "アプリパスワード（表示されません${STORED:+。Enter で保存済みの値}）: " PASSWORD || fail "入力が終わりました"
  echo
  PASSWORD="$(clean "$PASSWORD")"
  PASSWORD="${PASSWORD// /}" # Google の画面は 4 文字ごとに空白を入れて表示する
  if [ -z "$PASSWORD" ] && [ -n "$STORED" ]; then
    PASSWORD="$(gcloud secrets versions access latest --secret="$SECRET_NAME" "${LOC_FLAG[@]}")"
    REUSED=1
  fi
done

step "2. Gmail にログインできるかを確かめる"
SEND_TEST=""
yes_no "確かめたあとでテストのメールを1通送るなら yes、ログインの確認だけなら no: " && SEND_TEST=1
TEST_FLAG=()
[ -z "$SEND_TEST" ] || TEST_FLAG=(--send-test)
PORT=465
CHECK=0
SMTP_PASSWORD="$PASSWORD" SMTP_FROM="$FROM" SMTP_TO="$TO" python3 scripts/mail_check.py login "${TEST_FLAG[@]}" ||
  CHECK=$?
case "$CHECK" in
  0) ;;
  4) PORT=587 ;;
  3)
    # Cloud Shell から Gmail の SMTP に出ていけないことがある。Cloud Run からは ops の mail-test で確かめる
    echo "この Cloud Shell から Gmail につながりませんでした。パスワードが正しいかは、ここでは確かめられません。"
    echo "保存したあと、Claude が ops の mail-test で Cloud Run からテストのメールを送って確かめます。"
    yes_no "確かめずに保存するなら yes、やめるなら no: " || fail "何も保存していません"
    ;;
  *) fail "何も保存していません（アプリパスワードは、空白があってもなくても、1回だけ貼ってください）" ;;
esac

step "3. 保存して、クライアント設定に mail を足す（数分かかります）"
yes_no "保存して設定を更新するなら yes、やめるなら no: " || fail "中止しました。何も保存していません。"
if [ -z "${REUSED:-}" ]; then
  if [ -n "$STORED" ]; then
    printf '%s' "$PASSWORD" | gcloud secrets versions add "$SECRET_NAME" "${LOC_FLAG[@]}" --data-file=- >/dev/null
  else
    printf '%s' "$PASSWORD" | gcloud secrets create "$SECRET_NAME" "${LOC_FLAG[@]}" --data-file=- >/dev/null
  fi
  gcloud secrets add-iam-policy-binding "$SECRET_NAME" "${LOC_FLAG[@]}" \
    --member="serviceAccount:${RUN_SA}" --role=roles/secretmanager.secretAccessor >/dev/null
  echo "保存しました: ${SECRET_NAME}"
fi
unset PASSWORD
NEW_CLIENTS="$(SVC_JSON="$SVC_JSON" python3 - "$APP_CLIENT" "$REF_PREFIX" "$SECRET_NAME" "$FROM" "$TO" "$PORT" <<'PY'
import json
import os
import sys

app_client, prefix, secret, sender, to, port = sys.argv[1:7]
svc = json.loads(os.environ["SVC_JSON"])
env = {e.get("name"): e.get("value") for e in svc["spec"]["template"]["spec"]["containers"][0].get("env", [])}
clients = json.loads(env.get("CLIENTS_CONFIG_JSON") or "{}")
before_others = {k: v for k, v in clients["clients"].items() if k != app_client}
client = clients["clients"][app_client]
client["mail"] = {
    "to": to.split(","),
    "from_address": sender,
    "password": f"sm:{prefix}/{secret}/versions/latest",
    "smtp_port": int(port),
}
client.setdefault("features", {})["mail_notification"] = True
# ほかのクライアント（マルサン木型など）は1文字も変えない
assert {k: v for k, v in clients["clients"].items() if k != app_client} == before_others
print(json.dumps(clients, separators=(",", ":")))
PY
)"
gcloud run services update "$SERVICE" --region="$REGION" --quiet \
  --update-env-vars="^@@^CLIENTS_CONFIG_JSON=${NEW_CLIENTS}@@CLIENTS_UPDATED_AT=$(date -u +%Y%m%dT%H%M%SZ)"

step "完了"
echo "クライアント ${APP_CLIENT} で、文字起こし・要約が終わるたびにメールを送ります（宛先 ${#TO_LIST[@]} 件）。"
echo "dry_run（CRM に書き込まない）の間は、メールも送らずにログだけ出します。"
echo "Cloud Run から送れるかは、Claude が ops の mail-test で確かめます（宛先にテストのメールが1通届きます）。"
echo "止めるとき: APP_CLIENT=${APP_CLIENT} bash scripts/client_mode.sh --mail-off"
