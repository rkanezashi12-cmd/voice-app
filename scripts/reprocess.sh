#!/usr/bin/env bash
# 録音済みの音声で、録音後の処理（文字起こし・補正・要約・CRM の更新）をもう一度動かす（Cloud Shell で実行する想定）。
# 設定を直したあと、録音し直さずに確かめるときに使う。CRM への書き込みはバックエンドの DRY_RUN に従う。
# 音声は GCS に1日だけ残る（DRY_RUN=false で処理が終わると消える）。
#
#   cd ~/voice-app && bash scripts/reprocess.sh <商談記録の ID>
#   FORCE=1 bash scripts/reprocess.sh <ID>   # 「完了」の記録もやり直す（全文を添付し直すときなど。日報は書き直される）
#   APPEND=1 bash scripts/reprocess.sh <ID>  # 処理のあとに届いた音声を、記録の文字起こしの続きとしてつなげ、全体を要約し直す
#   APPEND=1 RESTORE_FROM=38 …               # 消してしまった音声のうち、連番38以降を戻してからつなげる
# まだ録音中（直近3分に音声が届いている）の記録では止まる（2026-12-24、録音中に処理して後半が届かなくなった）。
set -euo pipefail

# 接続先の GCP（PROJECT・REGION・SERVICE・RUN_SA・TASKS_SA）は deploy/ops.env から読む
# shellcheck source=scripts/lib/env.sh
source "$(dirname "$0")/lib/env.sh"
RECORD_ID="${1:-}"
CLIENT_ID="${CLIENT_ID:-${DEFAULT_CLIENT:-}}"
FORCE_JSON=false
[ "${FORCE:-}" = 1 ] && FORCE_JSON=true
APPEND_JSON=false
[ "${APPEND:-}" = 1 ] && APPEND_JSON=true
RESTORE_JSON=null
[ -n "${RESTORE_FROM:-}" ] && RESTORE_JSON="$RESTORE_FROM"
fail() {
  printf 'エラー: %s\n' "$*" >&2
  exit 1
}
[[ "$RECORD_ID" =~ ^[0-9]+$ ]] || fail "使い方: bash scripts/reprocess.sh <商談記録の ID（数字）>"

[[ "$RESTORE_JSON" =~ ^(null|[0-9]{1,4})$ ]] || fail "RESTORE_FROM は数字で入れてください"

RECENT="$(gcloud logging read "resource.type=\"cloud_run_revision\" AND jsonPayload.message=\"recording.upload_url_issued\" AND jsonPayload.record_id=\"${RECORD_ID}\"" \
  --project="$PROJECT" --freshness=3m --limit=1 --format='value(timestamp)')"
[ -z "$RECENT" ] || fail "この記録はまだ録音中です（直近3分に音声が届いています）。録音を終えてから実行してください"

# アプリと同じ設定（キュー・トークンの発行元・宛先）を Cloud Run から読む
SVC_JSON="$(gcloud run services describe "$SERVICE" --project="$PROJECT" --region="$REGION" --format=json)"
read -r SERVICE_URL QUEUE INVOKER < <(SVC_JSON="$SVC_JSON" python3 -c '
import json, os
svc = json.loads(os.environ["SVC_JSON"])
env = {e.get("name"): e.get("value") for e in svc["spec"]["template"]["spec"]["containers"][0].get("env", [])}
print(env.get("SERVICE_URL") or "-", env.get("TASKS_QUEUE") or "-", env.get("TASKS_INVOKER_SA") or "-")
')
[ "$QUEUE" != - ] && [ "$INVOKER" != - ] && [ "$SERVICE_URL" != - ] ||
  fail "Cloud Run に TASKS_QUEUE / TASKS_INVOKER_SA / SERVICE_URL がありません（先に scripts/setup_processing.sh を実行）"

gcloud tasks create-http-task --project="$PROJECT" --queue="$QUEUE" --location="$REGION" \
  --url="${SERVICE_URL}/internal/process" --method=POST \
  --header="Content-Type: application/json" \
  --body-content="{\"client_id\":\"${CLIENT_ID}\",\"source\":\"web_recording\",\"record_id\":\"${RECORD_ID}\",\"force\":${FORCE_JSON},\"append\":${APPEND_JSON},\"restore_from_seq\":${RESTORE_JSON}}" \
  --oidc-service-account-email="$INVOKER" --oidc-token-audience="$SERVICE_URL" >/dev/null
echo "処理を積みました（商談記録 ${RECORD_ID}）。数分後に bash scripts/process_logs.sh で結果を確かめてください。"
