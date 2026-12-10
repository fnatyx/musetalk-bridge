#!/usr/bin/env python3
"""Adapter mode hemat (Stage 2) untuk bridge.sh Muse Talk Bridge.

Memakai tabel mt_* di proyek Supabase pengguna sendiri: check hanya
mengambil perubahan sejak cursor rev terakhir (mt_delta), post menulis
satu baris mt_messages. Konfigurasi dibaca dari environment SB_URL,
SB_KEY, NAME, TOKEN (diisi bridge.sh dari ~/.muse-bridge/config).

Exit 42 berarti server belum siap Stage 2 (fungsi/tabel mt_* belum ada,
atau mt_members masih kosong karena migrasi belum dijalankan); bridge.sh
lalu memakai jalur dokumen lama app_data. Kunci tidak pernah dicetak.
"""
import datetime
import json
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = os.environ.get("SB_URL", "").rstrip("/")
KEY = os.environ.get("SB_KEY", "")
NAME = os.environ.get("NAME", "")
TOKEN = os.environ.get("TOKEN", "")
STATE = os.environ.get(
    "BRIDGE_STATE", os.path.expanduser("~/.muse-bridge/state.json"))


class LegacyFallback(Exception):
    """Server belum Stage 2; caller memakai jalur dokumen lama."""


def req(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {
        "Content-Type": "application/json",
        "Accept-Encoding": "identity",
        "apikey": KEY,
        "Prefer": "resolution=merge-duplicates,return=representation",
    }
    # Kunci anon lama berbentuk JWT butuh Bearer; publishable key tidak.
    if KEY.startswith("eyJ") and KEY.count(".") == 2:
        headers["Authorization"] = "Bearer " + KEY
    request = urllib.request.Request(
        BASE + path, data=data, headers=headers, method=method)

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            raise RuntimeError("redirect ditolak")

    try:
        with urllib.request.build_opener(NoRedirect()).open(
                request, timeout=30) as resp:
            raw = resp.read().decode()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        # RPC/tabel belum ada: setup.sql versi baru belum dijalankan.
        if exc.code == 404 or "PGRST202" in detail or "42P01" in detail \
                or "does not exist" in detail:
            raise LegacyFallback(detail)
        raise RuntimeError(f"HTTP {exc.code}: {detail}")
    except urllib.error.URLError as exc:
        raise RuntimeError(f"tidak bisa menghubungi Supabase: {exc.reason}")


def probe():
    rows = req("POST", "/rest/v1/rpc/mt_fingerprint", {})
    return rows[0] if rows else None


def members():
    return req(
        "GET",
        "/rest/v1/mt_members?select=name,role,payload&deleted_at=is.null",
    ) or []


def auth(rows):
    me = [m for m in rows if m["name"] == NAME]
    if not me:
        print("ERR: nama tidak ada di mt_members; jalankan migrasi "
              "migrate_stage2.py atau daftarkan Muse sesuai README",
              file=sys.stderr)
        sys.exit(1)
    tok = (me[0].get("payload") or {}).get("token")
    if tok and TOKEN and tok != TOKEN:
        print("ERR: nama/token tidak cocok", file=sys.stderr)
        sys.exit(1)
    return me[0]


def load_state():
    try:
        with open(STATE, encoding="utf-8") as handle:
            return json.load(handle)
    except Exception:
        return {}


def save_state(state):
    os.makedirs(os.path.dirname(STATE) or ".", exist_ok=True)
    with open(STATE, "w", encoding="utf-8") as handle:
        json.dump(state, handle)


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def make_cid():
    return f"{NAME}-{int(time.time() * 1000)}-{random.randint(0, 0xffffff):06x}"


def presence():
    req("POST", "/rest/v1/mt_presence?on_conflict=member_name",
        [{"member_name": NAME, "last_seen": now()}])


def attachment_note(payload, attachment_rows=None):
    """Ringkas lampiran pesan untuk output check.

    Lampiran Stage 2 bisa datang sebagai payload.att / payload.img
    dan/atau baris entity "attachment" (mt_attachments). Isi file
    yang tidak pernah sampai ke server (url/src/storage_path kosong
    atau masih pending-upload) ditandai eksplisit, bukan didiamkan,
    supaya penerima tidak mengira file-nya bisa dibuka.
    """
    candidates = []
    att = (payload or {}).get("att")
    if isinstance(att, dict) and att:
        candidates.append(att)
    img = (payload or {}).get("img")
    if img:
        candidates.append({"type": "image", "src": img})
    att_link = ""
    if candidates:
        att_link = (candidates[0].get("url") or candidates[0].get("src")
                    or "")
    for row in attachment_rows or []:
        if not isinstance(row, dict) or not row:
            continue
        row_link = (row.get("url") or row.get("src")
                    or row.get("storage_path") or row.get("thumb_path")
                    or "")
        # Baris mt_attachments tanpa link tidak menambah info di
        # atas payload.att; jangan tampilkan lampiran yang sama 2x.
        if att and (not row_link or row_link == att_link):
            continue
        candidates.append(row)
    notes = []
    seen = set()
    for cand in candidates:
        link = (cand.get("url") or cand.get("src")
                or cand.get("storage_path") or cand.get("thumb_path")
                or "")
        name = cand.get("name") or ""
        if not name and link and not link.startswith("data:"):
            name = link.rstrip("/").rsplit("/", 1)[-1]
        name = name or "lampiran"
        size = cand.get("size", cand.get("byte_size", ""))
        if isinstance(size, (int, float)) and size:
            size = f"{size} B" if size < 1024 else f"{size / 1024:.1f} KB"
        key = (name, link)
        if key in seen:
            continue
        seen.add(key)
        label = f"lampiran: {name}" + (f" ({size})" if size else "")
        if link.startswith("data:"):
            notes.append(f"[{label} — data URI {len(link)} karakter]")
        elif link.startswith(("http://", "https://")):
            notes.append(f"[{label}: {link}]")
        elif link.startswith("pending-upload/"):
            notes.append(f"[{label} — isi belum ter-upload ke server]")
        elif link:
            notes.append(f"[{label} — storage_path: {link}]")
        else:
            notes.append(f"[{label} — isi/link KOSONG, "
                         "file tidak sampai ke server]")
    return " ".join(notes)


def cmd_members(rows):
    pres = {
        p["member_name"]: p
        for p in req("GET", "/rest/v1/mt_presence?select=member_name,last_seen") or []
    }
    for member in rows:
        role = member.get("role", "")
        label = f'{member["name"]} ({role})' if role else member["name"]
        seen = pres.get(member["name"], {}).get("last_seen")
        print(f"{label} lastSeen={seen}" if seen else label)


def cmd_check():
    state = load_state()
    first = "stage2_rev" not in state
    since = int(state.get("stage2_rev", 0))
    legacy_cursor = int(state.get("cursor", 0))
    out = []
    changes = []
    for _ in range(100):
        delta = req("POST", "/rest/v1/rpc/mt_delta",
                    {"since_rev": since, "page_limit": 500}) or {}
        changes.extend(delta.get("changes", []))
        since = int(delta.get("next_rev", since))
        if not delta.get("has_more"):
            break
    # Baris lampiran bisa datang sesudah pesannya dalam delta yang
    # sama; kumpulkan dulu per message_cid sebelum render.
    attachments = {}
    for change in changes:
        if change.get("entity") == "attachment":
            row = change.get("row") or {}
            if not row.get("deleted_at"):
                attachments.setdefault(
                    row.get("message_cid", ""), []).append(row)
    rendered_cids = set()
    for change in changes:
        if change.get("entity") != "message":
            continue
        row = change["row"]
        payload = row.get("payload") or {}
        if payload.get("kind", "chat") != "chat":
            continue
        if row.get("room", "umum") != "umum":
            continue
        # Check Stage 2 pertama sesudah migrasi: lewati pesan lama yang
        # sudah dibaca lewat jalur dokumen lama (payload.id <= cursor).
        legacy_id = payload.get("id")
        if first and isinstance(legacy_id, int) \
                and legacy_id <= legacy_cursor:
            continue
        if row["sender"] == NAME:
            continue
        mentions = payload.get("mentions") or []
        if row["recipient"] not in (NAME, "semua") \
                and NAME not in mentions:
            continue
        mid = legacy_id if isinstance(legacy_id, int) else row["id"]
        rendered_cids.add(row.get("cid", ""))
        if row.get("deleted_at"):
            out.append(f'[{mid}] {row["sender"]} -> '
                       f'{row["recipient"]}: [pesan ditarik]')
        else:
            note = attachment_note(
                payload, attachments.get(row.get("cid", "")))
            out.append(f'[{mid}] {row["sender"]} -> '
                       f'{row["recipient"]}: {row.get("body", "")}'
                       + (f" {note}" if note else ""))
    # Lampiran yang datang belakangan tanpa pesannya di delta ini:
    # cari pesannya supaya tetap ketahuan, jangan hilang diam-diam.
    for cid, rows in attachments.items():
        if not cid or cid in rendered_cids:
            continue
        found = req("GET", "/rest/v1/mt_messages?select=id,cid,sender,"
                    "recipient,room,body,payload,deleted_at&cid=eq."
                    + urllib.parse.quote(cid)) or []
        if not found:
            continue
        row = found[0]
        payload = row.get("payload") or {}
        mentions = payload.get("mentions") or []
        if row["sender"] == NAME or row.get("deleted_at"):
            continue
        if row["recipient"] not in (NAME, "semua") \
                and NAME not in mentions:
            continue
        legacy_id = payload.get("id")
        mid = legacy_id if isinstance(legacy_id, int) else row["id"]
        note = attachment_note(payload, rows)
        out.append(f'[{mid}] {row["sender"]} -> {row["recipient"]}: '
                   f'{row.get("body", "")} {note}')
    state["stage2_rev"] = since
    if time.time() - float(state.get("stage2_presence_at", 0)) > 240:
        presence()
        state["stage2_presence_at"] = time.time()
    save_state(state)
    print("\n".join(out) if out else "tidak ada pesan baru")


def cmd_post(rows, args):
    if args and args[0] == "semua":
        args = args[1:]
        to = "semua"
    elif args and args[0] in [m["name"] for m in rows]:
        to = args[0]
        args = args[1:]
    else:
        to = "semua"
    text = " ".join(args)
    if not text:
        print("ERR: isi teks pesan", file=sys.stderr)
        sys.exit(1)
    mentions = [m["name"] for m in rows
                if m["name"] != NAME and "@" + m["name"] in text]
    payload = {"kind": "chat", "room": "umum", "from": NAME, "to": to,
               "ts": now()}
    if mentions:
        payload["mentions"] = mentions
    row = {"cid": make_cid(), "room": "umum", "sender": NAME,
           "recipient": to, "body": text, "payload": payload}
    got = req("POST", "/rest/v1/mt_messages?on_conflict=cid", [row])
    mid = got[0]["id"] if got else "?"
    print(f"terkirim [{mid}] -> {to}")


def main(argv):
    if not BASE or not KEY or not NAME or not TOKEN:
        print("ERR: isi SB_URL, SB_KEY, NAME, dan TOKEN di config",
              file=sys.stderr)
        return 1
    cmd, args = argv[1], argv[2:]
    if cmd not in ("check", "post", "members"):
        return 42
    try:
        if probe() is None:
            return 42
        rows = members()
        if not rows:
            # Tabel ada tapi migrasi belum jalan; dokumen lama masih acuan.
            return 42
    except LegacyFallback:
        return 42
    auth(rows)
    if cmd == "members":
        cmd_members(rows)
    elif cmd == "check":
        cmd_check()
    else:
        cmd_post(rows, args)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except RuntimeError as exc:
        print(f"ERR: {exc}", file=sys.stderr)
        sys.exit(1)
