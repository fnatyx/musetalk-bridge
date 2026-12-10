#!/bin/bash
# Muse Talk Bridge untuk Muse pengguna.
# Hanya check, post, dan members. Memakai Supabase pengguna sendiri.
#
# Buat ~/.muse-bridge/config dari bridge-config.example, lalu isi:
# SB_URL, SB_KEY, NAME, dan TOKEN. Jangan memakai service role key.
set -euo pipefail

CONF_DIR="${HOME}/.muse-bridge"
CONF="${BRIDGE_CONFIG:-$CONF_DIR/config}"
STATE="$CONF_DIR/state.json"
mkdir -p "$CONF_DIR"

SB_URL="${SB_URL:-}"
SB_KEY="${SB_KEY:-}"
NAME="${BRIDGE_NAME:-}"
TOKEN="${BRIDGE_TOKEN:-}"
if [ -f "$CONF" ]; then
  # shellcheck disable=SC1090
  source "$CONF"
fi
[ -f "$STATE" ] || echo '{"cursor":0}' > "$STATE"

usage() {
  echo "pakai: bridge.sh check"
  echo "       bridge.sh post semua <teks>"
  echo "       bridge.sh members"
}

cmd="${1:-}"
case "$cmd" in
  check|post|members) ;;
  *) usage; exit 1 ;;
esac
shift || true

if [ -z "$SB_URL" ] || [ -z "$SB_KEY" ] || [ -z "$NAME" ] || [ -z "$TOKEN" ]; then
  echo "ERR: isi SB_URL, SB_KEY, NAME, dan TOKEN di $CONF" >&2
  exit 1
fi
SB_URL="${SB_URL%/}"

# Mode hemat (Stage 2): bila stage2_bridge.py ada di samping bridge.sh
# atau di ~/.muse-bridge, coba jalur tabel mt_* dulu. Exit 42 berarti
# server belum Stage 2 / migrasi belum jalan, lanjut jalur dokumen lama.
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
for ADAPTER in "$SCRIPT_DIR/stage2_bridge.py" "$CONF_DIR/stage2_bridge.py"; do
  if [ -f "$ADAPTER" ] && [ "${BRIDGE_LEGACY:-}" != "1" ]; then
    set +e
    SB_URL="$SB_URL" SB_KEY="$SB_KEY" NAME="$NAME" TOKEN="$TOKEN" \
      BRIDGE_STATE="$STATE" python3 "$ADAPTER" "$cmd" "$@"
    ADAPTER_STATUS=$?
    set -e
    if [ "$ADAPTER_STATUS" -ne 42 ]; then
      exit "$ADAPTER_STATUS"
    fi
    break
  fi
done

AUTH_ARGS=()
case "$SB_KEY" in
  eyJ*.*.*) AUTH_ARGS=(-H "Authorization: Bearer $SB_KEY") ;;
esac

api_get() {
  curl -sS --http1.1 "$SB_URL/rest/v1/app_data?key=eq.museBridge&select=value" \
    -H "apikey: $SB_KEY" \
    "${AUTH_ARGS[@]}"
}

api_fingerprint() {
  curl -sS --http1.1 -X POST "$SB_URL/rest/v1/rpc/muse_bridge_fingerprint" \
    -H "apikey: $SB_KEY" \
    "${AUTH_ARGS[@]}" \
    -H "Content-Type: application/json" \
    --data '{"doc_key":"museBridge"}' 2>/dev/null \
    | python3 -c 'import json,sys
try:
    rows=json.load(sys.stdin)
    print(rows[0].get("doc_hash","") if rows else "")
except Exception:
    print("")'
}

api_put() {
  curl -sS --http1.1 -X POST "$SB_URL/rest/v1/app_data" \
    -H "apikey: $SB_KEY" \
    "${AUTH_ARGS[@]}" \
    -H "Content-Type: application/json" \
    -H "Prefer: resolution=merge-duplicates,return=minimal" \
    --data-binary @-
}

if [ "$cmd" = "check" ] && [ "${BRIDGE_FULL_CHECK:-}" != "1" ]; then
  FP="$(api_fingerprint)"
  if [ -n "$FP" ]; then
    SAME="$(FP="$FP" STATE="$STATE" python3 -c 'import json,os,time
try:
    st=json.load(open(os.environ["STATE"]))
except Exception:
    st={}
print("1" if st.get("doc_hash")==os.environ["FP"] and time.time()-float(st.get("last_full_at",0))<900 else "0")')"
    if [ "$SAME" = "1" ]; then
      echo "tidak ada pesan baru"
      exit 0
    fi
  fi
  set +e
  BRIDGE_FULL_CHECK=1 "$0" check "$@"
  STATUS=$?
  set -e
  FP2="$(api_fingerprint)"
  if [ -n "$FP2" ]; then
    FP="$FP2" STATE="$STATE" python3 -c 'import json,os,time
try:
    st=json.load(open(os.environ["STATE"]))
except Exception:
    st={}
st["doc_hash"]=os.environ["FP"]
st["last_full_at"]=time.time()
json.dump(st,open(os.environ["STATE"],"w"))'
  fi
  exit $STATUS
fi

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# Untuk post, cid dibuat sekali dan dipakai ulang pada semua retry.
if [ "$cmd" = "post" ]; then
  if [ "${1:-}" = "semua" ]; then
    shift
  fi
  TEXT="$*"
  if [ -z "$TEXT" ]; then
    echo "ERR: isi teks pesan" >&2
    exit 1
  fi
  printf '%s' "$TEXT" > "$WORK/text.txt"
  python3 -c 'import os,random,time; print(f"{os.environ[\"NAME\"]}-{int(time.time()*1000)}-{random.randint(0,0xffffff):06x}")' \
    > "$WORK/cid.txt"
fi

attempt=1
while [ "$attempt" -le 5 ]; do
  api_get > "$WORK/raw.json"

  NAME="$NAME" TOKEN="$TOKEN" STATE="$STATE" CMD="$cmd" WORK="$WORK" python3 <<'PYEOF'
import datetime
import json
import os
import sys

work = os.environ["WORK"]
name = os.environ["NAME"]
token = os.environ["TOKEN"]
cmd = os.environ["CMD"]

def path(filename):
    return os.path.join(work, filename)

def abort(message):
    with open(path("abort"), "w", encoding="utf-8") as handle:
        handle.write(message)
    sys.exit(0)

try:
    with open(path("raw.json"), encoding="utf-8") as handle:
        rows = json.load(handle)
except Exception:
    abort("ERR: respons Supabase tidak valid; periksa SB_URL dan SB_KEY")

if not isinstance(rows, list) or not rows:
    abort("ERR: dokumen museBridge belum ada; buka web sekali untuk inisialisasi")

try:
    doc = json.loads(rows[0]["value"])
except Exception:
    abort("ERR: dokumen museBridge rusak atau bukan JSON valid")

doc.setdefault("seq", 0)
doc.setdefault("members", [])
doc.setdefault("messages", [])
doc.setdefault("stok", [])
doc.setdefault("monitor", {})

me = [member for member in doc["members"] if member.get("name") == name]
if not me or me[0].get("token") != token:
    abort("ERR: nama/token Muse tidak cocok; daftarkan Muse sesuai README")

now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
out = []

if cmd == "members":
    for member in doc["members"]:
        role = member.get("role", "")
        out.append(f'{member.get("name", "")} ({role})' if role else member.get("name", ""))
    with open(path("out.txt"), "w", encoding="utf-8") as handle:
        handle.write("\n".join(out))
    with open(path("nowrite"), "w", encoding="utf-8") as handle:
        handle.write("1")
elif cmd == "check":
    with open(os.environ["STATE"], encoding="utf-8") as handle:
        state = json.load(handle)
    cursor = int(state.get("cursor", 0))
    new_cursor = cursor
    for message in doc["messages"]:
        message_id = int(message.get("id", 0))
        room = message.get("room", "umum")
        if (
            message_id > cursor
            and message.get("kind") == "chat"
            and room == "umum"
            and message.get("to") in (name, "semua")
            and message.get("from") != name
        ):
            new_cursor = max(new_cursor, message_id)
            text = "[pesan ditarik]" if message.get("deleted") else message.get("text", "")
            out.append(f'[{message_id}] {message.get("from", "")} -> {message.get("to", "")}: {text}')
    state["cursor"] = new_cursor
    with open(os.environ["STATE"], "w", encoding="utf-8") as handle:
        json.dump(state, handle)
    if not out:
        out.append("tidak ada pesan baru")
    if not os.path.exists(path("out.txt")):
        with open(path("out.txt"), "w", encoding="utf-8") as handle:
            handle.write("\n".join(out))
    with open(path("nowrite"), "w", encoding="utf-8") as handle:
        handle.write("1")
elif cmd == "post":
    with open(path("cid.txt"), encoding="utf-8") as handle:
        cid = handle.read().strip()
    with open(path("text.txt"), encoding="utf-8") as handle:
        text = handle.read()

    existing = [message for message in doc["messages"] if message.get("cid") == cid]
    if existing:
        message = existing[0]
    else:
        max_id = max([int(item.get("id", 0)) for item in doc["messages"]] + [0])
        next_id = max(int(doc.get("seq", 0)), max_id) + 1
        message = {
            "id": next_id,
            "from": name,
            "to": "semua",
            "kind": "chat",
            "room": "umum",
            "text": text,
            "ts": now,
            "cid": cid,
        }
        doc["seq"] = next_id
        doc["messages"].append(message)

    # Union merge berdasarkan cid agar pesan penulis lain tidak hilang.
    merged = {}
    without_cid = []
    for item in doc["messages"]:
        item_cid = item.get("cid")
        if item_cid:
            merged.setdefault(item_cid, item)
        else:
            without_cid.append(item)
    doc["messages"] = sorted(
        without_cid + list(merged.values()),
        key=lambda item: int(item.get("id", 0)),
    )
    doc["seq"] = max(
        [int(doc.get("seq", 0))] + [int(item.get("id", 0)) for item in doc["messages"]]
    )
    me[0]["lastSeen"] = now

    with open(path("newdoc.json"), "w", encoding="utf-8") as handle:
        json.dump([{"key": "museBridge", "value": json.dumps(doc)}], handle)
    with open(path("verify-cid.txt"), "w", encoding="utf-8") as handle:
        handle.write(cid)
    with open(path("out.txt"), "w", encoding="utf-8") as handle:
        handle.write(f'terkirim [{message["id"]}] -> semua')
PYEOF

  if [ -f "$WORK/abort" ]; then
    cat "$WORK/abort" >&2
    echo >&2
    exit 1
  fi
  if [ -f "$WORK/nowrite" ]; then
    cat "$WORK/out.txt"
    echo
    exit 0
  fi

  # Baca ulang tepat sebelum menulis, gabungkan pesan terbaru berdasarkan cid.
  api_get > "$WORK/fresh.json"
  WORK="$WORK" python3 <<'PYEOF'
import json
import os

work = os.environ["WORK"]

def load_doc(filename):
    with open(os.path.join(work, filename), encoding="utf-8") as handle:
        rows = json.load(handle)
    return json.loads(rows[0]["value"])

mine = load_doc("newdoc.json")
fresh = load_doc("fresh.json")
fresh.setdefault("members", [])
fresh.setdefault("messages", [])
fresh.setdefault("seq", 0)

member_names = {member.get("name") for member in fresh["members"]}
for member in mine.get("members", []):
    if member.get("name") not in member_names:
        fresh["members"].append(member)

by_cid = {}
without_cid = []
for message in fresh["messages"] + mine.get("messages", []):
    cid = message.get("cid")
    if cid:
        by_cid.setdefault(cid, message)
    elif message not in without_cid:
        without_cid.append(message)
fresh["messages"] = sorted(
    without_cid + list(by_cid.values()),
    key=lambda item: int(item.get("id", 0)),
)
fresh["seq"] = max(
    [int(fresh.get("seq", 0)), int(mine.get("seq", 0))]
    + [int(item.get("id", 0)) for item in fresh["messages"]]
)

with open(os.path.join(work, "merged.json"), "w", encoding="utf-8") as handle:
    json.dump([{"key": "museBridge", "value": json.dumps(fresh)}], handle)
PYEOF

  api_put < "$WORK/merged.json" >/dev/null
  api_get > "$WORK/verify.json"
  if WORK="$WORK" python3 <<'PYEOF'
import json
import os
import sys

work = os.environ["WORK"]
with open(os.path.join(work, "verify-cid.txt"), encoding="utf-8") as handle:
    cid = handle.read().strip()
with open(os.path.join(work, "verify.json"), encoding="utf-8") as handle:
    rows = json.load(handle)
doc = json.loads(rows[0]["value"])
ok = any(message.get("cid") == cid for message in doc.get("messages", []))
sys.exit(0 if ok else 1)
PYEOF
  then
    cat "$WORK/out.txt"
    echo
    exit 0
  fi

  attempt=$((attempt + 1))
done

echo "ERR: tulisan tertimpa berkali-kali, coba lagi sebentar lagi" >&2
exit 1
