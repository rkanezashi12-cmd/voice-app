#!/usr/bin/env bash
# 対面録音1件の、録音ページと音声の送信の記録を時系列で出す（読むだけ）。録音が止まった・届かないときの調査に使う。
# 出すのは時刻・イベントの種類・連番・大きさ・理由だけ（商談の中身・会社名・トークン・署名付き URL は出さない。GitHub Actions のログは公開）。
#
#   bash scripts/recording_trace.sh <商談記録の ID> [時間（既定 24）]
set -euo pipefail
# 接続先の GCP（PROJECT など）は deploy/ops.env から読む
# shellcheck source=scripts/lib/env.sh
source "$(dirname "$0")/lib/env.sh"
RECORD_ID="${1:-}"
HOURS="${2:-24}"
[[ "$RECORD_ID" =~ ^[0-9]{1,30}$ ]] && [[ "$HOURS" =~ ^[0-9]{1,4}$ ]] || {
  echo "使い方: bash scripts/recording_trace.sh <商談記録の ID> [時間]" >&2
  exit 1
}
TMP="$(mktemp)"
trap 'rm -f "$TMP"' EXIT
gcloud logging read "resource.type=\"cloud_run_revision\" AND jsonPayload.record_id=\"${RECORD_ID}\"" \
  --project="$PROJECT" --freshness="${HOURS}h" --limit=3000 --format=json >"$TMP"
python3 - "$TMP" <<'PY'
import json
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))
SHOW = ("reason", "name", "status", "problem", "state", "played", "bytes", "ms", "gap_ms", "muted_ms", "missing",
        "pending", "chunks", "failures", "phase", "resume", "seq", "op", "store")
rows = sorted(json.load(open(sys.argv[1], encoding="utf-8")), key=lambda r: r["timestamp"])
uploads = defaultdict(list)
for r in rows:
    p = r.get("jsonPayload") or {}
    t = datetime.fromisoformat(r["timestamp"][:19] + "+00:00").astimezone(JST).strftime("%m-%d %H:%M:%S")
    msg = p.get("message") or "?"
    if msg == "recording.upload_url_issued":
        uploads[p.get("session_id") or "?"].append((t, int(p.get("seq") or 0)))
        continue
    if msg == "recorder.event":
        kind = p.get("event_type")
        at = p.get("at")
        real = datetime.fromtimestamp(at / 1000, JST).strftime("%H:%M:%S") if isinstance(at, (int, float)) else "-"
        if kind in ("summary", "chunk"):
            if kind == "chunk":
                print(t, "chunk", real, f"seq={p.get('d_seq')} bytes={p.get('d_bytes')} ms={p.get('d_ms')}")
            continue
        detail = " ".join(f"{k}={p['d_' + k]}" for k in SHOW if p.get("d_" + k) is not None)
        print(t, "page", real, kind, detail)
    else:
        extra = " ".join(f"{k}={p[k]}" for k in ("status", "chunks", "missing", "bytes", "objects", "error_code") if k in p)
        print(t, msg, extra)
print("---- 音声の送信（録音の区切りごと。最初と最後の連番と時刻） ----")
for session, items in sorted(uploads.items()):
    seqs = sorted({s for _, s in items})
    gaps = [s for s in range(seqs[0], seqs[-1] + 1) if s not in seqs]
    print(f"区切り {session[:15]} 件数={len(seqs)} 連番={seqs[0]}〜{seqs[-1]} 抜け={gaps[:20]} {items[0][0]} 〜 {items[-1][0]}")
    for t, s in items:
        print(f"  seq={s} {t}")
PY
