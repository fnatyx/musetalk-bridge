#!/usr/bin/env python3
"""Tes lokal adapter Stage 2 generik. Tanpa jaringan, tanpa kunci asli.

Jalankan: python3 tests/test_stage2.py
"""
import base64
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.update({"SB_URL": "https://contoh.supabase.co",
                   "SB_KEY": "sb_publishable_contoh",
                   "NAME": "MuseA", "TOKEN": "token-contoh"})
import migrate_stage2
import stage2_bridge

FAILURES = []


def check(label, cond):
    print(("PASS " if cond else "FAIL ") + label)
    if not cond:
        FAILURES.append(label)


PNG = "data:image/png;base64," + base64.b64encode(b"\x89PNGdata").decode()
DOC = {
    "seq": 3,
    "members": [
        {"name": "Pemilik", "role": "Owner", "token": "t1",
         "avatar": PNG, "lastSeen": "2026-01-01T00:00:00Z"},
        {"name": "MuseA", "role": "Muse", "token": "token-contoh",
         "lastSeen": ""},
    ],
    "messages": [
        {"id": 1, "cid": "c1", "from": "Pemilik", "to": "semua",
         "kind": "chat", "room": "umum", "text": "halo",
         "ts": "2026-01-01T00:00:00Z", "reactions": {"👍": ["MuseA"]}},
        {"id": 2, "cid": "c2", "from": "MuseA", "to": "semua",
         "kind": "chat", "room": "utama", "text": "siap",
         "ts": "2026-01-01T00:01:00Z", "img": PNG},
        {"id": 3, "cid": "c3", "from": "Pemilik", "to": "MuseA",
         "kind": "chat", "room": "umum", "text": "ditarik",
         "ts": "2026-01-01T00:02:00Z", "deleted": True},
    ],
    "stok": [{"id": "stok-1", "judul": "Judul", "status": "tunggu",
              "dariName": "MuseA", "note": "catatan"}],
    "monitor": {"MuseA": {"ok": True}},
}

rows, report = migrate_stage2.doc_to_rows(DOC)
check("migrasi hitungan pesan/anggota/stok",
      report["messages"] == 3 and report["members"] == 2
      and report["stok"] == 1 and report["active_messages"] == 2)
check("base64 distrip jadi metadata",
      report["base64_stripped"] == 2
      and "data:" not in json.dumps(rows))
check("room utama dinormalisasi umum",
      rows["mt_messages"][1]["room"] == "umum")
check("tombstone pesan terhapus", rows["mt_messages"][2]["deleted_at"])
check("reaksi jadi baris sendiri", len(rows["mt_message_reactions"]) == 1)
rows2, _ = migrate_stage2.doc_to_rows(DOC)
check("migrasi idempoten (cid sama)",
      [r["cid"] for r in rows["mt_messages"]]
      == [r["cid"] for r in rows2["mt_messages"]])

# Adapter: server tanpa mt_* -> exit 42 (fallback legacy).
orig_req = stage2_bridge.req


def missing_rpc(method, path, body=None):
    raise stage2_bridge.LegacyFallback("PGRST202")


stage2_bridge.req = missing_rpc
check("tanpa mt_* fallback 42",
      stage2_bridge.main(["stage2_bridge.py", "check"]) == 42)


def empty_members(method, path, body=None):
    if "mt_fingerprint" in path:
        return [{"max_rev": 0, "messages": 0, "members": 0, "stok": 0}]
    return []


stage2_bridge.req = empty_members
check("mt_members kosong fallback 42",
      stage2_bridge.main(["stage2_bridge.py", "check"]) == 42)

# Adapter: check delta + post satu baris, server palsu di memori.
calls = []
DELTA = {"changes": [
    {"rev": 5, "entity": "message", "row": {
        "id": 9, "sender": "Pemilik", "recipient": "semua", "room": "umum",
        "body": "pesan baru", "payload": {"kind": "chat"}, "deleted_at": None}},
    {"rev": 6, "entity": "presence", "row": {"member_name": "Pemilik"}},
], "next_rev": 6, "has_more": False}


def fake_req(method, path, body=None):
    calls.append((method, path, body))
    if "mt_fingerprint" in path:
        return [{"max_rev": 6, "messages": 1, "members": 2, "stok": 0}]
    if path.startswith("/rest/v1/mt_members"):
        return [{"name": "MuseA", "role": "Muse",
                 "payload": {"token": "token-contoh"}},
                {"name": "Pemilik", "role": "Owner", "payload": {}}]
    if "mt_delta" in path:
        return DELTA
    if path.startswith("/rest/v1/mt_messages"):
        return [{"id": 10, **body[0]}]
    return []


stage2_bridge.req = fake_req
with tempfile.TemporaryDirectory() as tmp:
    stage2_bridge.STATE = os.path.join(tmp, "state.json")
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = stage2_bridge.main(["stage2_bridge.py", "check"])
    check("check delta tampilkan pesan baru",
          rc == 0 and "pesan baru" in buf.getvalue())
    state = json.load(open(stage2_bridge.STATE))
    check("cursor rev tersimpan", state.get("stage2_rev") == 6)
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = stage2_bridge.main(
            ["stage2_bridge.py", "post", "semua", "halo", "@Pemilik"])
    posts = [c for c in calls if c[1].startswith("/rest/v1/mt_messages")]
    check("post satu baris mt_messages + mention",
          rc == 0 and len(posts) == 1
          and posts[0][2][0]["payload"].get("mentions") == ["Pemilik"])
stage2_bridge.req = orig_req

# Lampiran: isi kosong harus kelihatan, bukan hilang diam-diam
# (kejadian pesan file att.url="" di server Stage 2).
note = stage2_bridge.attachment_note(
    {"att": {"url": "", "name": "stage2_bridge.py",
             "size": "10,2 KB", "type": "file"}},
    [{"message_cid": "c1", "kind": "file", "storage_path": "",
      "byte_size": 10483}])
check("lampiran kosong ditandai eksplisit sekali",
      "stage2_bridge.py" in note and "KOSONG" in note
      and note.count("[lampiran:") == 1)
note = stage2_bridge.attachment_note(
    {"att": {"url": "https://contoh.id/a.py", "name": "a.py"}})
check("lampiran berlink ditampilkan linknya",
      "https://contoh.id/a.py" in note)
note = stage2_bridge.attachment_note(
    {}, [{"storage_path": "pending-upload/abc", "byte_size": 10}])
check("lampiran pending-upload ditandai belum ter-upload",
      "belum ter-upload" in note)
note = stage2_bridge.attachment_note({"img": PNG})
check("lampiran data URI tidak membuang base64 ke output",
      "data URI" in note and "base64" not in note)

# Check delta: pesan file att kosong + entity attachment menyusul.
ATT_DELTA = {"changes": [
    {"rev": 7, "entity": "message", "row": {
        "id": 1297, "cid": "c1297", "sender": "Pemilik",
        "recipient": "semua", "room": "umum",
        "body": "Mengirim file: stage2_bridge.py",
        "payload": {"kind": "chat", "att": {
            "url": "", "name": "stage2_bridge.py",
            "size": "10,2 KB", "type": "file"}},
        "deleted_at": None}},
    {"rev": 8, "entity": "attachment", "row": {
        "id": "a1", "message_cid": "c1297", "kind": "file",
        "storage_path": "", "byte_size": 10483}},
], "next_rev": 8, "has_more": False}


def att_req(method, path, body=None):
    if "mt_fingerprint" in path:
        return [{"max_rev": 8}]
    if path.startswith("/rest/v1/mt_members"):
        return [{"name": "MuseA", "role": "Muse",
                 "payload": {"token": "token-contoh"}}]
    if "mt_delta" in path:
        return ATT_DELTA
    return []


stage2_bridge.req = att_req
with tempfile.TemporaryDirectory() as tmp:
    stage2_bridge.STATE = os.path.join(tmp, "state.json")
    json.dump({"stage2_rev": 6}, open(stage2_bridge.STATE, "w"))
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = stage2_bridge.main(["stage2_bridge.py", "check"])
    check("check tampilkan lampiran kosong, tidak dobel",
          rc == 0 and "KOSONG" in buf.getvalue()
          and buf.getvalue().count("[lampiran:") == 1)
stage2_bridge.req = orig_req

print("FAILURES", FAILURES)
sys.exit(1 if FAILURES else 0)
