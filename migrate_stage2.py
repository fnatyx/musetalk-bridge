#!/usr/bin/env python3
"""Migrasi dokumen lama museBridge ke tabel mt_* (mode hemat Stage 2).

Jalankan satu kali sesudah setup.sql versi baru dijalankan di proyek
Supabase kamu sendiri:

    python3 migrate_stage2.py            # migrasi + verifikasi hitungan
    python3 migrate_stage2.py --dry-run  # hanya hitung isi dokumen lama

Konfigurasi dari environment SB_URL/SB_KEY, atau ~/.muse-bridge/config.
Upsert idempoten berdasarkan cid/id/nama, jadi aman dijalankan ulang.
Dokumen lama app_data tidak diubah dan tetap jadi cadangan. Base64
avatar/lampiran tidak disalin ke baris chat; yang disimpan hanya
metadata (mime, ukuran, hash) dengan storage_path pending-upload/<hash>,
byte file-nya tidak diunggah skrip ini. Kunci/token tidak dicetak.
"""
import base64
import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

EPOCH = "1970-01-01T00:00:00Z"


def load_config():
    cfg = {"SB_URL": os.environ.get("SB_URL", ""),
           "SB_KEY": os.environ.get("SB_KEY", "")}
    path = os.environ.get(
        "BRIDGE_CONFIG", os.path.expanduser("~/.muse-bridge/config"))
    if not cfg["SB_URL"] or not cfg["SB_KEY"]:
        try:
            with open(path, encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if "=" in line and not line.startswith("#"):
                        key, _, value = line.partition("=")
                        key = key.strip()
                        if key in cfg and not cfg[key]:
                            cfg[key] = value.strip().strip('"').strip("'")
        except OSError:
            pass
    cfg["SB_URL"] = cfg["SB_URL"].rstrip("/")
    return cfg


CFG = load_config()


def req(method, path, body=None, prefer=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json",
               "Accept-Encoding": "identity",
               "apikey": CFG["SB_KEY"]}
    if CFG["SB_KEY"].startswith("eyJ") and CFG["SB_KEY"].count(".") == 2:
        headers["Authorization"] = "Bearer " + CFG["SB_KEY"]
    if prefer:
        headers["Prefer"] = prefer
    request = urllib.request.Request(
        CFG["SB_URL"] + path, data=data, headers=headers, method=method)

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            raise RuntimeError("redirect ditolak")

    try:
        with urllib.request.build_opener(NoRedirect()).open(
                request, timeout=120) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else []
    except urllib.error.HTTPError as exc:
        raise RuntimeError(
            f"{method} {path.split('?')[0]} HTTP {exc.code}: "
            f"{exc.read().decode(errors='replace')[:300]}")


def upsert(table, rows, conflict):
    for i in range(0, len(rows), 200):
        req("POST",
            f"/rest/v1/{table}?on_conflict={urllib.parse.quote(conflict)}",
            rows[i:i + 200],
            prefer="resolution=merge-duplicates,return=minimal")
    return len(rows)


def b64meta(value):
    if not isinstance(value, str) or not value.startswith("data:"):
        return None
    head, _, data = value.partition(",")
    mime = head[5:].split(";")[0] or "application/octet-stream"
    try:
        raw = base64.b64decode(data)
    except Exception:
        raw = data.encode()
    return {"mime": mime, "byte_size": len(raw),
            "content_hash": hashlib.sha256(raw).hexdigest()}


def clean_payload(item, exclude):
    return {k: v for k, v in item.items() if k not in exclude}


def doc_to_rows(doc):
    """Ubah dokumen museBridge menjadi baris mt_*; murni, tanpa jaringan."""
    members, presence, attachments = [], [], []
    stripped = stripped_bytes = 0
    for member in doc.get("members", []):
        name = member.get("name")
        if not name:
            continue
        meta = b64meta(member.get("avatar"))
        if meta:
            stripped += 1
            stripped_bytes += meta["byte_size"]
            attachments.append({
                "id": f"avatar-{name}", "message_cid": None, "kind": "avatar",
                "mime": meta["mime"], "byte_size": meta["byte_size"],
                "storage_path": f"pending-upload/{meta['content_hash']}",
                "thumb_path": f"pending-upload/thumb/{meta['content_hash']}",
                "content_hash": meta["content_hash"]})
        members.append({
            "name": name, "role": member.get("role", ""),
            "division": member.get("divisi") or member.get("division", ""),
            "avatar_url": None if meta else (member.get("avatar") or None),
            "avatar_thumb_url": None,
            "avatar_hash": meta["content_hash"] if meta else None,
            "payload": clean_payload(
                member, {"avatar", "lastSeen", "status", "statusKind",
                         "statusAt"})})
        presence.append({
            "member_name": name,
            "last_seen": member.get("lastSeen") or member.get("statusAt")
                         or EPOCH,
            "status": member.get("status", ""),
            "status_kind": member.get("statusKind", ""),
            "status_at": member.get("statusAt")})

    messages_in = doc.get("messages", [])
    cid_by_id = {x.get("id"): str(x.get("cid") or f"legacy-{x.get('id')}")
                 for x in messages_in}
    messages, reactions, skills_map = [], [], {}
    for item in messages_in:
        cid = cid_by_id[item.get("id")]
        messages.append({
            "cid": cid,
            "room": "umum" if item.get("room") in (None, "", "utama", "umum")
                    else item["room"],
            "sender": str(item.get("from", "")),
            "recipient": str(item.get("to", "semua")),
            "body": str(item.get("text", "")),
            "reply_to_cid": cid_by_id.get(item.get("replyTo"))
                            if item.get("replyTo") is not None else None,
            "pinned": bool(item.get("pinned", False)),
            "payload": clean_payload(item, {"text", "img", "att",
                                            "reactions"}),
            "created_at": item.get("ts") or EPOCH,
            "deleted_at": item.get("ts") if item.get("deleted") else None})
        for emoji, names in (item.get("reactions") or {}).items():
            for name in (names if isinstance(names, list) else [names]):
                reactions.append({"message_cid": cid,
                                  "member_name": str(name),
                                  "emoji": str(emoji), "deleted_at": None})
        candidates = []
        if item.get("img"):
            candidates.append(("image", item["img"]))
        att = item.get("att")
        if isinstance(att, dict):
            candidates.append((att.get("type", "file"),
                               att.get("src") or att.get("url")))
        for i, (kind, raw) in enumerate(candidates):
            if not raw:
                continue
            meta = b64meta(raw)
            if meta:
                stripped += 1
                stripped_bytes += meta["byte_size"]
            attachments.append({
                "id": f"{cid}-att-{i}", "message_cid": cid,
                "kind": kind or "file",
                "mime": meta["mime"] if meta else "application/octet-stream",
                "byte_size": meta["byte_size"] if meta else 0,
                "storage_path": f"pending-upload/{meta['content_hash']}"
                                if meta else str(raw),
                "thumb_path": f"pending-upload/thumb/{meta['content_hash']}"
                              if meta else None,
                "content_hash": meta["content_hash"] if meta else None})
        skill = item.get("skill")
        if isinstance(skill, dict) and skill.get("name"):
            sid = hashlib.sha1(
                json.dumps(skill, sort_keys=True).encode()).hexdigest()[:16]
            skills_map[sid] = {
                "id": f"skill-{sid}", "name": str(skill["name"]),
                "description": str(skill.get("description")
                                   or skill.get("desc") or ""),
                "version": str(skill.get("version", "")),
                "file_url": skill.get("url") or skill.get("fileUrl"),
                "file_hash": skill.get("fileHash"), "payload": skill}

    stok = [{"id": str(s["id"]),
             "title": str(s.get("judul") or s.get("title", "")),
             "status": str(s.get("status", "")),
             "owner": str(s.get("dariName") or s.get("owner", "")),
             "note": str(s.get("note", "")), "link": s.get("link"),
             "payload": s, "created_at": s.get("ts") or EPOCH}
            for s in doc.get("stok", []) if s.get("id")]
    monitor = [{"member_name": str(k),
                "payload": v if isinstance(v, dict) else {"value": v}}
               for k, v in (doc.get("monitor") or {}).items()]
    rows = {"mt_members": members, "mt_presence": presence,
            "mt_messages": messages, "mt_message_reactions": reactions,
            "mt_stok": stok, "mt_skills": list(skills_map.values()),
            "mt_monitor": monitor, "mt_attachments": attachments}
    report = {"messages": len(messages),
              "active_messages": sum(1 for x in messages_in
                                     if not x.get("deleted")),
              "members": len(members), "stok": len(stok),
              "skills": len(rows["mt_skills"]),
              "reactions": len(reactions),
              "attachments": len(attachments),
              "base64_stripped": stripped, "base64_bytes": stripped_bytes}
    return rows, report


CONFLICTS = {"mt_members": "name", "mt_presence": "member_name",
             "mt_messages": "cid",
             "mt_message_reactions": "message_cid,member_name,emoji",
             "mt_stok": "id", "mt_skills": "id",
             "mt_monitor": "member_name", "mt_attachments": "id"}
COUNT_COLS = {"mt_messages": "cid", "mt_members": "name", "mt_stok": "id",
              "mt_skills": "id", "mt_message_reactions": "message_cid",
              "mt_attachments": "id", "mt_presence": "member_name",
              "mt_monitor": "member_name"}


def count_rows(table):
    total, offset = 0, 0
    while True:
        page = req("GET", f"/rest/v1/{table}?select={COUNT_COLS[table]}"
                          f"&limit=1000&offset={offset}")
        total += len(page)
        if len(page) < 1000:
            return total
        offset += 1000


def main(argv):
    if not CFG["SB_URL"] or not CFG["SB_KEY"]:
        print("ERR: isi SB_URL dan SB_KEY di environment atau "
              "~/.muse-bridge/config", file=sys.stderr)
        return 1
    found = req("GET", "/rest/v1/app_data?key=eq.museBridge&select=value")
    if len(found) != 1:
        print("ERR: dokumen museBridge belum ada; buka web sekali dulu",
              file=sys.stderr)
        return 1
    doc = json.loads(found[0]["value"])
    rows, report = doc_to_rows(doc)
    print("sumber:", json.dumps(report))
    if "--dry-run" in argv:
        print("dry-run: tidak ada yang ditulis")
        return 0
    # Urutan penting: anggota dan pesan sebelum reaksi/lampiran (FK).
    for table in ("mt_members", "mt_presence", "mt_messages",
                  "mt_message_reactions", "mt_stok", "mt_skills",
                  "mt_monitor", "mt_attachments"):
        upsert(table, rows[table], CONFLICTS[table])
    counts = {table: count_rows(table) for table in COUNT_COLS}
    print("tabel mt_*:", json.dumps(counts))
    expected = {"mt_messages": report["messages"],
                "mt_members": report["members"],
                "mt_stok": report["stok"]}
    ok = all(counts[t] >= n for t, n in expected.items())
    print("verifikasi:", "cocok" if ok else "TIDAK COCOK, periksa lagi")
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except RuntimeError as exc:
        print(f"ERR: {exc}", file=sys.stderr)
        sys.exit(1)
