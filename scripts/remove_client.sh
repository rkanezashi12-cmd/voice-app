#!/usr/bin/env bash
# 別の環境に移したクライアントを、この Cloud Run のクライアント設定（CLIENTS_CONFIG_JSON）から外す。
# 2026-12-25：マルサン木型（default）が自社の GCP に移ったので、このサービスを monodemo 専用にするために作った。
#
#   REMOVE_CLIENT=default bash scripts/remove_client.sh           # 直近3日の動きと、外せるかを見るだけ
#   REMOVE_CLIENT=default bash scripts/remove_client.sh --apply   # 外す
#
# - 直近3日にそのクライアントの動き（処理・ログイン・URL の発行・通知）があれば、外さずに止まる
# - 変えるのは CLIENTS_CONFIG_JSON だけ。シークレットの値は読まず、消しもしない。CRM・Recall.ai には触らない
# - 元に戻す：最後に出る「前の版」に CLIENTS_CONFIG_JSON が残っている
# 出すのは件数・状態だけ（GitHub Actions のログは公開）。
set -euo pipefail
cd "$(dirname "$0")/.."
# 接続先の GCP（PROJECT・REGION・SERVICE など）は deploy/ops.env から読む
# shellcheck source=scripts/lib/env.sh
source scripts/lib/env.sh
REMOVE_CLIENT="${REMOVE_CLIENT:-}"
fail() {
  printf 'エラー: %s\n' "$*" >&2
  exit 1
}
[[ "$REMOVE_CLIENT" =~ ^[a-z0-9][a-z0-9-]{0,31}$ ]] || fail "使い方: REMOVE_CLIENT=<クライアント> bash scripts/remove_client.sh [--apply]"
[ "$REMOVE_CLIENT" != "${DEFAULT_CLIENT:-}" ] || fail "${REMOVE_CLIENT} は、このサービスで使っているクライアントです"
[ "${1:-}" = "" ] || [ "${1:-}" = --apply ] || fail "使えるのは --apply だけです"

SVC_JSON="$(gcloud run services describe "$SERVICE" --project="$PROJECT" --region="$REGION" --format=json)" ||
  fail "Cloud Run のサービス ${SERVICE} が見つかりません"
# 1行目：外したあとの設定（ASCII）、2行目：残るクライアント、3行目：今の版。無ければ終了コード 3、ほかに残らなければ 4
OUT="$(SVC_JSON="$SVC_JSON" python3 - "$REMOVE_CLIENT" <<'PY'
import json
import os
import sys

svc = json.loads(os.environ["SVC_JSON"])
env = {e.get("name"): e.get("value") for e in svc["spec"]["template"]["spec"]["containers"][0].get("env", [])}
config = json.loads(env.get("CLIENTS_CONFIG_JSON") or "{}")
clients = config.get("clients", {})
if clients.pop(sys.argv[1], None) is None:
    sys.exit(3)
if not clients:
    sys.exit(4)
print(json.dumps(config, separators=(",", ":")))
print(" ".join(sorted(clients)))
print(svc.get("status", {}).get("latestReadyRevisionName") or "-")
PY
)" || {
  case $? in
    3) echo "クライアント ${REMOVE_CLIENT} は、もうありません。何も変えていません。" && exit 0 ;;
    4) fail "ほかのクライアントが残らないので、外しません" ;;
    *) fail "クライアント設定を読めませんでした" ;;
  esac
}
NEW_CLIENTS="$(sed -n 1p <<<"$OUT")"
echo "外したあとに残るクライアント: $(sed -n 2p <<<"$OUT")"

echo "直近3日の ${REMOVE_CLIENT} の動き（イベント,件数）:"
EVENTS="$(gcloud logging read \
  "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${SERVICE}\" AND jsonPayload.client_id=\"${REMOVE_CLIENT}\"" \
  --project="$PROJECT" --freshness=3d --limit=1000 --format='value(jsonPayload.message)')" ||
  fail "ログを読めませんでした（動きを確かめられないので、外しません）"
if [ -n "$EVENTS" ]; then
  sort <<<"$EVENTS" | uniq -c | awk '{print "  " $2 "," $1}'
  fail "まだ使われています。外していません（使っている人・CRM の設定を新しい環境に向けてから、もう一度）"
fi
echo "  なし"
if [ "${1:-}" != --apply ]; then
  echo "外せます。何も変えていません（外すときは --apply）。"
  exit 0
fi

# JSON にカンマが含まれるので、区切り文字を @@ に変えて渡す
gcloud run services update "$SERVICE" --project="$PROJECT" --region="$REGION" --quiet \
  --update-env-vars="^@@^CLIENTS_CONFIG_JSON=${NEW_CLIENTS}@@CLIENTS_UPDATED_AT=$(date -u +%Y%m%dT%H%M%SZ)"
echo "クライアント ${REMOVE_CLIENT} を外しました。シークレットは消していません。前の版: $(sed -n 3p <<<"$OUT")"
