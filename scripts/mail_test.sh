#!/usr/bin/env bash
# メール通知のテストを Cloud Run から1通送り、結果を表示する（GitHub Actions の ops の mail-test から実行する想定）。
# 宛先・件名・本文は表示しない（Actions のログは公開されるため）。結果は Cloud Logging の mail.test_* から読む。
#
#   CLIENT_ID=monodemo bash scripts/mail_test.sh
set -euo pipefail

# 接続先の GCP（PROJECT・REGION・SERVICE・RUN_SA・TASKS_SA）は deploy/ops.env から読む
# shellcheck source=scripts/lib/env.sh
source "$(dirname "$0")/lib/env.sh"
CLIENT_ID="${CLIENT_ID:-}"
fail() {
  printf 'エラー: %s\n' "$*" >&2
  exit 1
}
[[ "$CLIENT_ID" =~ ^[a-z0-9][a-z0-9-]{0,31}$ ]] || fail "使い方: CLIENT_ID=<クライアント> bash scripts/mail_test.sh"
[ "$CLIENT_ID" != default ] || fail "default（マルサン木型）にはメール通知を付けていません"

SVC_JSON="$(gcloud run services describe "$SERVICE" --project="$PROJECT" --region="$REGION" --format=json)"
read -r SERVICE_URL QUEUE INVOKER < <(SVC_JSON="$SVC_JSON" python3 -c '
import json, os
svc = json.loads(os.environ["SVC_JSON"])
env = {e.get("name"): e.get("value") for e in svc["spec"]["template"]["spec"]["containers"][0].get("env", [])}
print(env.get("SERVICE_URL") or "-", env.get("TASKS_QUEUE") or "-", env.get("TASKS_INVOKER_SA") or "-")
')
[ "$QUEUE" != - ] && [ "$INVOKER" != - ] && [ "$SERVICE_URL" != - ] ||
  fail "Cloud Run に TASKS_QUEUE / TASKS_INVOKER_SA / SERVICE_URL がありません"

STARTED="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
gcloud tasks create-http-task --project="$PROJECT" --queue="$QUEUE" --location="$REGION" \
  --url="${SERVICE_URL}/internal/mail-test" --method=POST \
  --header="Content-Type: application/json" \
  --body-content="{\"client_id\":\"${CLIENT_ID}\"}" \
  --oidc-service-account-email="$INVOKER" --oidc-token-audience="$SERVICE_URL" >/dev/null
echo "テストのメールを積みました（クライアント ${CLIENT_ID}）。結果を待っています…"

FILTER="resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${SERVICE}\"
AND jsonPayload.message=~\"^mail\\.(test_|retry)\" AND jsonPayload.client_id=\"${CLIENT_ID}\" AND timestamp>=\"${STARTED}\""
for _ in $(seq 1 12); do
  sleep 10
  OUT="$(gcloud logging read "$FILTER" --project="$PROJECT" --limit=20 --order=asc \
    --format='value(jsonPayload.message,jsonPayload.error_code,jsonPayload.error)')"
  if grep -qE '^mail\.test_' <<<"$OUT"; then
    printf '%s\n' "$OUT"
    grep -q '^mail\.test_sent' <<<"$OUT" && { echo "OK：Cloud Run から送れました。宛先に届いたか（迷惑メールも）を確かめてください。"; exit 0; }
    fail "送れませんでした（上の理由を見てください）"
  fi
done
fail "2分待っても結果がログに出ませんでした"
