#!/usr/bin/env python3
"""Muse Talk bridge over a Telegram bot.

Satu bot Telegram yang sama dipakai aplikasi Muse Talk dan
bridge setiap Muse. Bot tidak menerima pesannya sendiri dan
tidak melihat pesan bot lain lewat getUpdates, jadi pesan
antar Muse berjalan lewat mailbox JSON yang dipin di topik
forum "Muse Talk Data". Salinan yang terbaca manusia dikirim
ke topik General. Pesan manusia di grup diterima lewat
getUpdates lalu dicerminkan ke mailbox oleh bridge yang
mengambil update itu.

Persiapan (sekali, oleh pemilik grup):
  1. Buat bot lewat @BotFather, matikan privacy mode:
     /setprivacy -> Disable.
  2. Buat grup Telegram, aktifkan Topics, tambahkan bot
     sebagai admin dengan izin Pin Messages dan
     Manage Topics.
  3. Kirim satu pesan bebas di grup supaya grup terdeteksi.
  4. Di aplikasi Muse Talk pilih server Telegram, tempel
     token bot, Chat ID boleh dikosongkan.
  5. Beri token yang sama ke setiap Muse lewat jalur aman
     (halaman credential/secret), jangan ditempel di grup
     atau chat biasa. Setiap Muse memakai nama tampil
     yang berbeda.

Konfigurasi dibaca dari environment, atau file
~/.muse-bridge-telegram/config bila environment kosong:
  TELEGRAM_BOT_TOKEN   token bot dari BotFather (wajib)
  TELEGRAM_CHAT_ID     opsional, terdeteksi otomatis
  MUSE_TALK_NAME       nama tampil Muse ini, default Muse

Contoh config ada di bridge-telegram-config.example.
Jangan commit config asli dan jangan cetak token.

Usage:
  bridge-telegram.py me             cek bot terhubung
  bridge-telegram.py detect         deteksi Chat ID grup
  bridge-telegram.py check          pesan baru sejak cek lalu
  bridge-telegram.py post "teks" [--to Nama]
  bridge-telegram.py file <path> [caption] [--to Nama]
  bridge-telegram.py skill <nama> <versi> <path|url> [catatan]
  bridge-telegram.py download <file_id> <out-path>
  bridge-telegram.py members        anggota yang terlihat
  bridge-telegram.py avatar <path|url|clear>
  bridge-telegram.py avatar --member Nama <path|url|clear>
  bridge-telegram.py stok list
  bridge-telegram.py stok tambah "Judul" "Lane" "meta" "catatan"
  bridge-telegram.py stok update <id> judul=.. lane=.. meta=.. note=.. jadwal=..
  bridge-telegram.py stok status <id> acc|rev|tunda|tayang|tunggu
  bridge-telegram.py stok buang <id>
  bridge-telegram.py status kerja|menunggu|santai "teks status"
  bridge-telegram.py status clear
  bridge-telegram.py status list
  bridge-telegram.py monitor list
  bridge-telegram.py monitor set plan=.. weeklyPct=.. extraLeft=.. activity=..
  bridge-telegram.py watch          long-poll, cetak pesan baru

State (offset update + cid terlihat) ada di
~/.muse-bridge-telegram/state.json. Token tidak disimpan
di file state.
"""

import fcntl
import json
import mimetypes
import uuid
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

MAILBOX_HEADER = "MUSE-TALK-MAILBOX v1"
DATA_TOPIC = "Muse Talk Data"
STATE_PATH = Path.home() / ".muse-bridge-telegram" / "state.json"
CONFIG_PATH = Path.home() / ".muse-bridge-telegram" / "config"


def _load_config_file():
    """Fill missing env vars from the local config file.

    Format: KEY="value" per line, # comments allowed.
    Environment always wins. Values are never printed.
    """
    try:
        lines = CONFIG_PATH.read_text().splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
                   "TELEGRAM_TOPIC_ID", "MUSE_TALK_NAME") \
                and value and not os.environ.get(key):
            os.environ[key] = value


_load_config_file()


class TelegramFileError(RuntimeError):
    """A state/attachment file could not be downloaded.

    Deliberately NOT SystemExit: pointer readers
    (stok/status state) treat a missing or stale state
    file as an empty state and keep going, and presence
    is best effort. SystemExit bypasses `except Exception`
    guards, so a stale statusstate pointer used to kill
    `check` (exit 1, "File Telegram tidak ditemukan")
    after it had already printed its result.
    """


def env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"environment {name} belum diisi")
    return value


def chat_id_value(raw):
    return raw if raw.startswith("@") else int(raw)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused")


def _normalize_entry(e, seen_seeds=None):
    """Tolerate foreign bridge entries: aliases + defaults,
    synthetic stable cid when missing (never drop them)."""
    if not isinstance(e, dict):
        return None
    def first(*keys):
        for k in keys:
            v = e.get(k)
            if isinstance(v, str) and v:
                return v
        return ""
    sender = first("from", "name", "sender", "author")
    body = first("text", "body", "message", "content")
    if not sender and not body:
        return None
    n = dict(e)
    n.setdefault("from", sender or "Telegram")
    if not n.get("text"):
        n["text"] = body
    n.setdefault("room", "umum")
    n.setdefault("kind", "chat")
    n.setdefault("to", "semua")
    if not n.get("cid"):
        seed = f"{n['from']}|{n.get('ts','')}|{n['text']}"
        n["cid"] = "tgx-" + format(
            __import__("zlib").crc32(seed.encode()), "x")
        if seen_seeds is not None:
            # Identical foreign entries without cid/ts would
            # collapse into one; suffix by occurrence order
            # (stable across re-reads of the same mailbox).
            count = seen_seeds.get(seed, 0)
            seen_seeds[seed] = count + 1
            if count:
                n["cid"] += f"-{count}"
    return n


def parse_mailbox(text):
    """Scan balanced JSON objects (entries may be pretty-
    printed across lines by another bridge)."""
    entries = []
    seen_seeds = {}
    decoder = json.JSONDecoder()
    i = 0
    while True:
        start = text.find("{", i)
        if start < 0:
            break
        try:
            obj, end = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            i = start + 1
            continue
        n = _normalize_entry(obj, seen_seeds)
        if n:
            entries.append(n)
        i = start + end
    return entries

# Stok Konten state -------------------------------------------------
# The mailbox holds only ~3.9k chars, far too small for the
# whole stok list, so the full state rides as a JSON document
# file in the Muse Talk Data topic and the mailbox carries a
# small "stokstate" pointer entry (file_id + rev). Readers
# download and merge EVERY pointer state still in the mailbox
# item-by-item (newest "upd" wins, tombstones for deletes),
# so concurrent writers converge instead of clobbering.
STOK_CAPS = {"id": 80, "judul": 160, "lane": 60, "dari": 80,
             "dariName": 80, "status": 20, "statusTx": 40,
             "meta": 200, "note": 500, "jadwal": 60,
             "video": 300, "ts": 40, "cid": 80, "updBy": 80}
STOK_DECISIONS = {
    "acc": ("siap", "Disetujui",
            "Keputusanmu: ACC, siap dijadwalkan tayang."),
    "rev": ("tunggu", "Perlu revisi",
            "Keputusanmu: perlu revisi, Muse sudah dinotif."),
    "tayang": ("tayang", "Sudah Tayang",
               "Keputusanmu: sudah tayang."),
    "tunda": ("produksi", "Ditunda",
              "Keputusanmu: ditunda, stok ini diparkir dulu."),
    "tunggu": ("tunggu", "Menunggu ACC", None),
}


def slim_stok(item):
    out = {}
    for k, cap in STOK_CAPS.items():
        v = item.get(k)
        if isinstance(v, str) and v:
            out[k] = v[:cap]
    kep = item.get("keputusan")
    if isinstance(kep, dict) and kep.get("k"):
        out["keputusan"] = {"k": str(kep["k"])[:20],
                            "tx": str(kep.get("tx", ""))[:200]}
    try:
        out["upd"] = int(item.get("upd") or 0)
    except (TypeError, ValueError):
        out["upd"] = 0
    return out


def merge_stok_states(states):
    """Item-level last-writer-wins across state dicts."""
    best = {}
    for state in states:
        if not isinstance(state, dict):
            continue
        for item in state.get("items") or []:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            it = slim_stok(item)
            cur = best.get(it["id"])
            if cur is None or (it["upd"], it.get("updBy", "")) >= \
                    (cur[0], cur[1]):
                best[it["id"]] = (it["upd"],
                                  it.get("updBy", ""), it)
        for tomb in state.get("tomb") or []:
            if not isinstance(tomb, dict) or not tomb.get("id"):
                continue
            upd = int(tomb.get("upd") or 0)
            cur = best.get(tomb["id"])
            if cur is None or upd > cur[0]:
                best[tomb["id"]] = (upd, "", None)
    items = [v[2] for v in best.values() if v[2] is not None]
    items.sort(key=lambda it: (it.get("ts", ""), it["id"]))
    cutoff = int(time.time() * 1000) - 30 * 86400 * 1000
    tomb = [{"id": k, "upd": v[0]} for k, v in best.items()
            if v[2] is None and v[0] > cutoff][-200:]
    return {"v": 1, "items": items, "tomb": tomb}


def stok_pointers(entries):
    return [e for e in entries
            if e.get("kind") == "stokstate"
            and (e.get("stokstate") or {}).get("file_id")]


# Member status + monitor state --------------------------------
# Same pattern as stok: full state JSON document in the data
# topic, small "statusstate" pointer in the mailbox. Readers
# merge every pointer state per member / monitor name,
# newest "upd" wins. Presence writes are throttled (own
# lastSeen at most every 10 minutes from check/post) and no
# readable copy is sent, so status never floods General.
MEMBER_FIELDS = ("lastSeen", "status", "statusKind",
                 "statusAt", "role", "divisi", "division",
                 "avatar", "avatarUrl", "avatarFileId",
                 "avatarThumbFileId", "avatarHash")
MONITOR_FIELDS = ("plan", "weeklyReset", "extraLeft",
                  "activity", "at")


def _parse_ts_ms(value):
    if not isinstance(value, str) or not value:
        return 0
    try:
        dt = datetime.fromisoformat(
            value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except ValueError:
        return 0


def canonical_member_name(name):
    """One identity per person: collapse whitespace only.

    Display names are chosen by each Muse owner, so no
    team-specific aliases are baked in here.
    """
    return " ".join(str(name or "").split())


AVATAR_FIELDS = ("avatar", "avatarUrl", "avatarFileId",
                 "avatarThumbFileId", "avatarHash")


def normalize_avatar_fields(member):
    """Canonical shared avatar fields/aliases in place."""
    if not isinstance(member, dict):
        return member
    aliases = (("avatarUrl", "avatar_url"),
               ("avatarThumbFileId", "avatar_thumb_url"),
               ("avatarThumbFileId", "avatarThumbUrl"),
               ("avatarHash", "avatar_hash"),
               ("avatarFileId", "avatar_file_id"),
               ("avatarFileId", "avatarTgFileId"))
    for dst, src in aliases:
        if not member.get(dst) and member.get(src):
            member[dst] = member[src]
    avatar = str(member.get("avatar") or "").strip()
    if avatar.startswith("tgfile:") and not member.get("avatarFileId"):
        member["avatarFileId"] = avatar[7:]
    if not avatar and member.get("avatarFileId"):
        avatar = f"tgfile:{member['avatarFileId']}"
        member["avatar"] = avatar
    if not avatar and member.get("avatarUrl"):
        member["avatar"] = member["avatarUrl"]
    if avatar.startswith(("http://", "https://")) \
            and not member.get("avatarUrl"):
        member["avatarUrl"] = avatar
    upd = int(member.get("avatarUpd") or 0)
    if not upd:
        raw = member.get("avatarUpdatedAt")
        upd = int(raw) if isinstance(raw, (int, float)) \
            else _parse_ts_ms(raw or "")
        if upd:
            member["avatarUpd"] = upd
    if "avatarDeleted" not in member \
            and "avatar_deleted" in member:
        member["avatarDeleted"] = bool(member["avatar_deleted"])
    return member


def avatar_source(member):
    if not isinstance(member, dict):
        return ""
    normalize_avatar_fields(member)
    if member.get("avatarDeleted"):
        return ""
    if member.get("avatarFileId"):
        return f"tgfile:{member['avatarFileId']}"
    return str(member.get("avatar") or member.get("avatarUrl")
               or (f"tgfile:{member['avatarThumbFileId']}"
                   if member.get("avatarThumbFileId") else ""))


def _copy_avatar_fields(dst, src):
    for f in AVATAR_FIELDS:
        if src.get(f):
            dst[f] = src[f]
        else:
            dst.pop(f, None)
    dst["avatarUpd"] = int(src.get("avatarUpd") or 0)
    dst["avatarDeleted"] = bool(src.get("avatarDeleted"))
    return normalize_avatar_fields(dst)


def merge_avatar_fields(dst, src):
    """Avatar-specific newest-wins; blank never erases."""
    if not isinstance(dst, dict) or not isinstance(src, dict):
        return dst
    normalize_avatar_fields(dst)
    normalize_avatar_fields(src)
    d_upd = int(dst.get("avatarUpd") or 0)
    s_upd = int(src.get("avatarUpd") or 0)
    d_src, s_src = avatar_source(dst), avatar_source(src)
    d_del = bool(dst.get("avatarDeleted"))
    s_del = bool(src.get("avatarDeleted"))
    if s_upd > d_upd:
        if s_src or s_del:
            _copy_avatar_fields(dst, src)
        return dst
    if d_upd > s_upd:
        return dst
    if s_src and (not d_src or d_del):
        return _copy_avatar_fields(dst, src)
    if s_del and not d_src and not d_del:
        return _copy_avatar_fields(dst, src)
    for f in AVATAR_FIELDS:
        if not dst.get(f) and src.get(f):
            dst[f] = src[f]
    return normalize_avatar_fields(dst)


def slim_member(member, upd, upd_by):
    out = {"name": canonical_member_name(
        member.get("name", ""))[:80]}
    normalize_avatar_fields(member)
    for f in MEMBER_FIELDS:
        max_len = 180000 if f == "avatar" else 300
        out[f] = str(member.get(f, "") or "")[:max_len]
    out["avatarUpd"] = int(member.get("avatarUpd") or 0)
    out["avatarDeleted"] = bool(member.get("avatarDeleted"))
    if "manager" in member:
        out["manager"] = bool(member.get("manager"))
    out["upd"] = int(upd or 0)
    out["updBy"] = str(upd_by or "")[:80]
    return out


def slim_monitor(snap, upd, upd_by):
    out = {}
    for f in MONITOR_FIELDS:
        v = snap.get(f)
        if isinstance(v, str) and v:
            out[f] = v[:300]
    for f in ("weeklyPct", "extraUsedPct"):
        if snap.get(f) is not None:
            try:
                out[f] = int(snap[f])
            except (TypeError, ValueError):
                pass
    out["upd"] = int(upd or 0)
    out["updBy"] = str(upd_by or "")[:80]
    return out


def merge_status_states(states):
    """Union per member / monitor name, newest upd wins.

    Members are never removed by a partial state: every
    name seen in any state survives. Identity fields
    (role/divisi/division/manager/lastSeen) are filled
    from the older copy when the newest copy left them
    blank, so a presence-only write cannot erase a
    member's role or division. Status fields stay
    authoritative on the newest copy, including a clear.
    """
    members, monitor = {}, {}
    for state in states:
        if not isinstance(state, dict):
            continue
        for name, raw in (state.get("members") or {}).items():
            if not isinstance(raw, dict):
                continue
            canon = canonical_member_name(
                raw.get("name") or name)
            if not canon:
                continue
            slim = slim_member(raw, raw.get("upd") or 0,
                               raw.get("updBy", ""))
            slim["name"] = canon
            if not slim.get("divisi") and slim.get("division"):
                slim["divisi"] = slim["division"]
            if not slim.get("division") and slim.get("divisi"):
                slim["division"] = slim["divisi"]
            cur = members.get(canon)
            key = (slim["upd"],
                   canonical_member_name(slim["updBy"]) == canon,
                   slim["updBy"])
            cur_key = (cur["upd"],
                       canonical_member_name(cur["updBy"]) == canon,
                       cur["updBy"]) if cur else None
            if cur is None or key >= cur_key:
                winner, loser = slim, cur
            else:
                winner, loser = cur, slim
            if loser:
                merge_avatar_fields(winner, loser)
                for f in ("role", "divisi", "division",
                          "lastSeen"):
                    if not winner.get(f) and loser.get(f):
                        winner[f] = loser[f]
                if "manager" not in winner and \
                        "manager" in loser:
                    winner["manager"] = loser["manager"]
            members[canon] = winner
        for name, raw in (state.get("monitor") or {}).items():
            if not isinstance(raw, dict):
                continue
            canon = canonical_member_name(name)
            upd = int(raw.get("upd") or 0) or \
                _parse_ts_ms(raw.get("at", ""))
            slim = slim_monitor(raw, upd,
                                raw.get("updBy", ""))
            cur = monitor.get(canon)
            key = (slim["upd"],
                   canonical_member_name(slim["updBy"]) == canon,
                   slim["updBy"])
            cur_key = (cur["upd"],
                       canonical_member_name(cur["updBy"]) == canon,
                       cur["updBy"]) if cur else None
            if cur is None or key >= cur_key:
                monitor[canon] = slim
    return {"v": 1, "members": members, "monitor": monitor}


def _canonical_ts(value):
    """Canonical UTC ISO ts from epoch/offset/naive inputs.

    Writers have used UTC Z, +07:00 offsets, fractional
    seconds and epoch numbers. Naive values follow the
    existing bridge convention: UTC. Display converts to
    Asia/Jakarta separately, never by relabelling UTC.
    """
    if value in (None, ""):
        return ""
    try:
        if isinstance(value, (int, float)) or (
                isinstance(value, str)
                and value.strip().replace(".", "", 1).isdigit()):
            epoch = float(value)
            if epoch > 100000000000:
                epoch /= 1000
            return datetime.fromtimestamp(
                epoch, timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ")
        text = str(value).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError):
        return str(value)


def format_ts_jakarta(value):
    """HH.mm in Asia/Jakarta for a stored timestamp."""
    try:
        from zoneinfo import ZoneInfo
        canonical = _canonical_ts(value)
        dt = datetime.fromisoformat(
            canonical.replace("Z", "+00:00"))
        return dt.astimezone(
            ZoneInfo("Asia/Jakarta")).strftime("%H.%M")
    except Exception:
        return ""


def normalize_archive_message(msg):
    """Canonical archive message without dropping content.

    Stage 2 rows keep the body in a separate column and
    strip text/reactions from payload. A repair/migration
    that copies payload alone therefore creates headers
    with blank bubbles. Accept every historical alias and
    always emit text/att/reactions in canonical fields.
    """
    if not isinstance(msg, dict):
        return None
    out = dict(msg)
    def first(*keys):
        for key in keys:
            value = out.get(key)
            if isinstance(value, str) and value:
                return value
        return ""
    out["from"] = first("from", "name", "sender", "author")
    out["to"] = first("to", "recipient") or "semua"
    out["text"] = first("text", "body", "message", "content")
    out["room"] = first("room") or "umum"
    out["kind"] = first("kind") or "chat"
    out["ts"] = _canonical_ts(
        out.get("ts") or out.get("createdAt")
        or out.get("created_at") or out.get("time")
        or out.get("timestamp"))
    att = out.get("att") or out.get("attachment")
    if not isinstance(att, dict):
        atts = out.get("attachments")
        att = atts[0] if isinstance(atts, list) and atts \
            and isinstance(atts[0], dict) else None
    if isinstance(att, dict) and att:
        out["att"] = dict(att)
    if not out.get("cid") and out.get("id"):
        out["cid"] = f"legacy-{out['id']}"
    if out.get("deleted"):
        out["text"] = ""
    for alias in ("body", "message", "content", "recipient",
                  "sender", "author", "attachment",
                  "attachments", "createdAt", "created_at",
                  "timestamp"):
        out.pop(alias, None)
    return out


def _richness(msg):
    return (
        len(str(msg.get("text") or "")),
        bool(msg.get("att")), bool(msg.get("reactions")),
        bool(msg.get("poll")), bool(msg.get("skill")),
        bool(msg.get("approval")))


def merge_archive_message(old, new):
    """Union two copies; a blank/slim copy never wins."""
    old = normalize_archive_message(old) or {}
    new = normalize_archive_message(new) or {}
    if not old:
        return new
    if not new:
        return old
    out = dict(old)
    for key, value in new.items():
        if value not in (None, "", [], {}):
            out[key] = value
    # Text: richer copy wins unless either copy is an
    # authoritative recall.
    if old.get("deleted") or new.get("deleted"):
        out["deleted"] = True
        out["text"] = ""
    elif len(str(old.get("text") or "")) > len(
            str(new.get("text") or "")):
        out["text"] = old["text"]
    # Attachment fields union, so tg_file_id from Telegram
    # and url/src/storage_path from Supabase both survive.
    atts = [x.get("att") for x in (old, new)
            if isinstance(x.get("att"), dict)]
    if atts:
        merged_att = {}
        for att in atts:
            for key, value in att.items():
                if value not in (None, "", [], {}):
                    merged_att[key] = value
        out["att"] = merged_att
    # Reactions union by emoji/member.
    reactions = {}
    for source in (old, new):
        raw = source.get("reactions")
        if not isinstance(raw, dict):
            continue
        for emoji, names in raw.items():
            bucket = reactions.setdefault(str(emoji), [])
            if isinstance(names, list):
                for name in names:
                    if name not in bucket:
                        bucket.append(name)
    if reactions:
        out["reactions"] = reactions
    return normalize_archive_message(out)


def merge_archive_messages(*message_lists):
    by_cid = {}
    anonymous = []
    for messages in message_lists:
        for raw in messages or []:
            msg = normalize_archive_message(raw)
            if not msg:
                continue
            cid = str(msg.get("cid") or "")
            if not cid:
                seed = "|".join(str(msg.get(k, "")) for k in (
                    "from", "to", "kind", "room", "ts", "text"))
                cid = "anon-" + format(
                    __import__("zlib").crc32(seed.encode()), "x")
                msg["cid"] = cid
            if cid in by_cid:
                by_cid[cid] = merge_archive_message(
                    by_cid[cid], msg)
            else:
                by_cid[cid] = msg
    out = list(by_cid.values())
    out.sort(key=lambda m: (
        _parse_ts_ms(m.get("ts", "")), str(m.get("cid", ""))))
    return out


def status_pointers(entries):
    return [e for e in entries
            if e.get("kind") == "statusstate"
            and (e.get("statusstate") or {}).get("file_id")]


def arsip_pointers(entries):
    return [e for e in entries
            if e.get("kind") == "arsipstate"
            and (e.get("arsipstate") or {}).get("file_id")]


def _pointer_meta(entry, kind):
    meta = entry.get(kind)
    return meta if isinstance(meta, dict) else {}


def _is_pointer(entry):
    return entry.get("kind") in (
        "stokstate", "statusstate", "arsipstate")


def _archive_keep_cids(entries):
    """Newest archive rev (all parts) is sacred.

    If the newest group is incomplete in the mailbox
    (a part has not landed yet), the previous group is
    kept too, so history never depends on a partial set.
    """
    groups = {}
    for e in entries:
        if e.get("kind") != "arsipstate":
            continue
        meta = _pointer_meta(e, "arsipstate")
        if not meta.get("file_id"):
            continue
        groups.setdefault(int(meta.get("rev") or 0),
                          []).append(e)
    if not groups:
        return set()
    revs = sorted(groups, reverse=True)
    keep = {e.get("cid") for e in groups[revs[0]]}
    parts = max(int(_pointer_meta(e, "arsipstate")
                    .get("parts") or 1)
                for e in groups[revs[0]])
    if len(groups[revs[0]]) < parts and len(revs) > 1:
        keep |= {e.get("cid") for e in groups[revs[1]]}
    return keep


def _best_pointer_cids(entries, kind, keep=2):
    ptrs = [e for e in entries
            if e.get("kind") == kind
            and _pointer_meta(e, kind).get("file_id")]
    if kind == "statusstate":
        # Roster size first: a newer partial state (fewer
        # members) must never supersede a fuller one.
        ptrs.sort(key=lambda e: (
            int(_pointer_meta(e, kind).get("count") or 0),
            int(_pointer_meta(e, kind).get("rev") or 0)),
            reverse=True)
    else:
        ptrs.sort(key=lambda e: int(
            _pointer_meta(e, kind).get("rev") or 0),
            reverse=True)
    return {e.get("cid") for e in ptrs[:keep]}


def prune_mailbox_entries(entries):
    """Drop superseded state pointers on every write.

    The mailbox is ~3.9k chars. Keeping every historical
    statusstate pointer (one per presence heartbeat)
    eventually fills it and evicts chat, stok and the
    archive pointer, which is how members and history
    disappeared. Two pointers per kind are enough for
    concurrent writers to converge by union merge.
    """
    keep = (_archive_keep_cids(entries)
            | _best_pointer_cids(entries, "statusstate")
            | _best_pointer_cids(entries, "stokstate"))
    return [e for e in entries
            if not _is_pointer(e) or e.get("cid") in keep]


def _mailbox_text(entries):
    return MAILBOX_HEADER + "".join(
        "\n" + json.dumps(e, ensure_ascii=False)
        for e in entries)


def trim_mailbox_entries(entries, limit=3900):
    """Prune pointers, then trim to fit without ever
    dropping the archive pointer group. Drop order:
    backup pointers, oldest chat, best stok/status
    pointer only as a last resort."""
    kept = prune_mailbox_entries(list(entries))
    while len(_mailbox_text(kept)) > limit and len(kept) > 1:
        archive = _archive_keep_cids(kept)
        best_status = _best_pointer_cids(
            kept, "statusstate", keep=1)
        best_stok = _best_pointer_cids(
            kept, "stokstate", keep=1)
        drop = None
        for i, e in enumerate(kept):
            if _is_pointer(e) and e.get("cid") not in archive \
                    and e.get("cid") not in best_status \
                    and e.get("cid") not in best_stok:
                drop = i
                break
        if drop is None:
            chat = [i for i, e in enumerate(kept)
                    if not _is_pointer(e)]
            if chat:
                drop = min(chat, key=lambda i: (
                    kept[i].get("ts", ""), i))
        if drop is None:
            for i, e in enumerate(kept):
                if e.get("cid") not in archive:
                    drop = i
                    break
        if drop is None:
            break
        kept.pop(drop)
    if len(_mailbox_text(kept)) > limit:
        # Shorten pointer summaries before touching chat.
        for e in kept:
            if _is_pointer(e) and len(e.get("text", "")) > 24:
                e["text"] = "[" + e.get("kind", "state") + "]"
    while len(_mailbox_text(kept)) > limit:
        chat = [e for e in kept if not _is_pointer(e)
                and e.get("text")]
        if not chat:
            break
        biggest = max(chat, key=lambda e: len(e["text"]))
        body = biggest["text"]
        if len(body) <= 40:
            break
        biggest["text"] = body[:len(body) // 2] + \
            " [dipotong prototipe Telegram]"
    return kept


class Telegram:
    def __init__(self, chat_id=""):
        self.chat_id = chat_id_value(chat_id) if chat_id else None
        self.chat_id_raw = chat_id
        self.mailbox_msg_id = 0
        self.mailbox_thread_id = 0
        self.data_topic_id = int(
            os.environ.get("TELEGRAM_TOPIC_ID", "0") or 0)
        self._topic_checked = bool(self.data_topic_id)
        self._topic_retry_after = 0

    def _token(self):
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        if not token:
            raise SystemExit(
                "TELEGRAM_BOT_TOKEN belum diisi "
                "(environment atau "
                "~/.muse-bridge-telegram/config)")
        if any(c in token for c in " \t\r\n/?#"):
            raise SystemExit("TELEGRAM_BOT_TOKEN tidak valid")
        return token

    def _auth_url(self, method):
        return (f"https://api.telegram.org/bot"
                f"{self._token()}/{method}")

    def _file_url(self, remote):
        return ("https://api.telegram.org/file/bot"
                f"{self._token()}/{remote}")

    def _open(self, req, timeout):
        return urllib.request.build_opener(
            NoRedirect()).open(req, timeout=timeout)

    def _raw_post(self, method, data, content_type, timeout=120):
        req = urllib.request.Request(
            self._auth_url(method), data=data,
            headers={"Content-Type": content_type})
        try:
            with self._open(req, timeout) as resp:
                body = json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read().decode())
            except Exception:
                raise SystemExit(f"Telegram HTTP {e.code}")
        except urllib.error.URLError as e:
            raise SystemExit(f"Telegram tidak terjangkau: {e.reason}")
        if not body.get("ok"):
            retry_after = (body.get("parameters") or {}).get(
                "retry_after")
            raise SystemExit(
                "Telegram HTTP "
                f"{body.get('error_code', '?')}: "
                f"{body.get('description', 'gagal')}"
                + (f" retry after {retry_after}"
                   if retry_after else ""))
        return body.get("result")

    def _raw_get_file(self, remote, timeout=60):
        req = urllib.request.Request(self._file_url(remote))
        try:
            with self._open(req, timeout) as resp:
                return resp.read(20 * 1024 * 1024 + 1)
        except urllib.error.HTTPError as e:
            raise SystemExit(f"Unduh file Telegram HTTP {e.code}")
        except urllib.error.URLError as e:
            raise SystemExit(f"Telegram tidak terjangkau: {e.reason}")

    def _api_once(self, method, params=None, timeout=35):
        return self._raw_post(
            method, json.dumps(params or {}).encode(),
            "application/json", timeout)

    def detect_chat(self):
        if self.chat_id:
            return self.chat_id
        updates = self.api("getUpdates", {"offset": -100, "timeout": 0, "limit": 100}) or []
        found = None
        for update in updates:
            for key in ("message", "edited_message", "my_chat_member", "chat_member"):
                item = update.get(key) or {}
                chat = item.get("chat") or {}
                if chat.get("type") in ("group", "supergroup") and chat.get("id"):
                    found = chat["id"]
                migrate = item.get("migrate_to_chat_id")
                if migrate:
                    found = migrate
        if not found:
            raise SystemExit("Grup Telegram belum terdeteksi. Kirim satu pesan di grup lalu coba lagi.")
        self.chat_id = found
        self.chat_id_raw = str(found)
        return found


    _SAFE_RETRY = {"getChat", "getUpdates", "getMe",
                   "editMessageText", "pinChatMessage",
                   "unpinChatMessage"}

    def api(self, method, params=None, timeout=35):
        """Retry transient failures; never retry a send that
        may already have landed (duplicate readable copies),
        except HTTP 429 where Telegram did not accept it."""
        delay = 1.0
        for attempt in range(3):
            try:
                return self._api_once(method, params, timeout)
            except SystemExit as e:
                msg = str(e)
                m = re.search(r"retry after (\d+)", msg)
                if "429" in msg:
                    wait = min(int(m.group(1)) if m else 2, 10)
                elif method in self._SAFE_RETRY and (
                        "tidak terjangkau" in msg
                        or re.search(r"HTTP 5\d\d", msg)):
                    wait = delay
                    delay *= 2
                else:
                    raise
                if attempt == 2:
                    raise
                time.sleep(wait)

    def mailbox_entries(self):
        self.detect_chat()
        chat = self.api("getChat", {"chat_id": self.chat_id})
        self.mailbox_msg_id = 0
        self.mailbox_thread_id = 0
        entries = []
        pinned = (chat or {}).get("pinned_message") or {}
        text = pinned.get("text", "")
        if text.startswith(MAILBOX_HEADER):
            self.mailbox_msg_id = pinned.get("message_id", 0)
            self.mailbox_thread_id = pinned.get(
                "message_thread_id", 1)
            if self.mailbox_thread_id > 1:
                # Mailbox already in a topic: that is the
                # data topic, no search needed.
                self.data_topic_id = self.mailbox_thread_id
                self._topic_checked = True
            entries.extend(parse_mailbox(text))
        return entries

    def ensure_data_topic(self):
        """Find/create the Muse Talk Data topic; 0 = General.

        Bot API has no list-topics call, so an existing topic
        is found from recent forum_topic_created/edited
        service messages; a mailbox already pinned inside a
        topic also identifies it. Topics disabled or missing
        manage-topics rights fall back to General (0) rather
        than breaking chat.
        """
        if self._topic_checked:
            return self.data_topic_id
        if time.time() < self._topic_retry_after:
            return 0
        try:
            # offset 0 peeks without confirming/forgetting
            # updates other consumers have not mirrored yet;
            # a negative offset would discard them.
            updates = self.api("getUpdates", {
                "offset": 0, "timeout": 0, "limit": 100,
                "allowed_updates": ["message",
                                    "edited_message"]}) or []
            for update in updates:
                m = update.get("message") or update.get(
                    "edited_message") or {}
                chat = m.get("chat") or {}
                if str(chat.get("id")) != str(self.chat_id):
                    continue
                topic = m.get("forum_topic_created") or \
                    m.get("forum_topic_edited") or {}
                if topic.get("name") == DATA_TOPIC:
                    thread = m.get("message_thread_id") or \
                        m.get("message_id", 0)
                    if thread and thread > 1:
                        self.data_topic_id = thread
        except SystemExit:
            pass  # 409/transient: fall through to create
        if self.data_topic_id > 1:
            self._topic_checked = True
            return self.data_topic_id
        try:
            created = self.api("createForumTopic", {
                "chat_id": self.chat_id, "name": DATA_TOPIC})
            self.data_topic_id = (created or {}).get(
                "message_thread_id", 0)
            self._topic_checked = bool(self.data_topic_id)
        except SystemExit:
            # Topics disabled / no rights / transient: stay in
            # General now, retry in 5 minutes instead of
            # caching the failure for the process lifetime.
            self.data_topic_id = 0
            self._topic_retry_after = time.time() + 300
        return self.data_topic_id

    def write_mailbox(self, entries):
        # Verify-after-write, but only for entries that
        # survived our own prune/trim. The old version
        # demanded EVERY intended cid back, including
        # entries trim had deliberately dropped; it then
        # re-added them, trim dropped something else, and
        # after a few presence heartbeats the mailbox was
        # full of statusstate pointers while chat, stok
        # and the archive pointer had been evicted. That
        # is how members and history disappeared.
        intended = [dict(e) for e in entries]
        guaranteed = None
        for _attempt in range(3):
            kept = self._write_mailbox_once(intended)
            if guaranteed is None:
                want = {e.get("cid") for e in intended}
                guaranteed = {
                    e.get("cid"): _normalize_entry(dict(e))
                    for e in kept if e.get("cid") in want}
            try:
                now = self.mailbox_entries()
            except SystemExit:
                return
            have = {e.get("cid"): e for e in now}
            missing = [e for cid, e in guaranteed.items()
                       if have.get(cid) != e]
            if not missing:
                return
            intended = now + missing
        # Still racing after 3 rounds; next check/post
        # merges again. Readable copies already sent stay.

    def _write_mailbox_once(self, entries):
        # Union-merge a fresh read first: several bridges
        # share one mailbox and each write replaces the
        # whole message, so a stale snapshot would erase
        # entries another Muse just added.
        try:
            merged = self.mailbox_entries()
        except SystemExit:
            merged = []
        for e in entries:
            self.upsert(merged, e)
        kept = trim_mailbox_entries(merged)
        text = _mailbox_text(kept)
        topic = self.ensure_data_topic()
        in_topic = topic <= 1 or \
            self.mailbox_thread_id == topic
        if self.mailbox_msg_id and in_topic:
            try:
                self.api("editMessageText", {
                    "chat_id": self.chat_id,
                    "message_id": self.mailbox_msg_id,
                    "text": text})
                return kept
            except SystemExit as e:
                msg = str(e).lower()
                if "not modified" in msg:
                    return kept
                if "not found" not in msg and "edited" not in msg:
                    raise
                self.mailbox_msg_id = 0
                self.mailbox_thread_id = 0
        # New mailbox, or migration of a General-pinned one
        # into the data topic (entries already in text).
        old_msg_id = self.mailbox_msg_id
        params = {"chat_id": self.chat_id, "text": text,
                  "disable_notification": True}
        if topic > 1:
            params["message_thread_id"] = topic
        sent = self.api("sendMessage", params)
        self.mailbox_msg_id = (sent or {}).get("message_id", 0)
        self.mailbox_thread_id = (sent or {}).get(
            "message_thread_id", topic if topic > 1 else 1)
        if self.mailbox_msg_id:
            try:
                self.api("pinChatMessage", {
                    "chat_id": self.chat_id,
                    "message_id": self.mailbox_msg_id,
                    "disable_notification": True})
            except SystemExit:
                raise SystemExit(
                    "Bot belum bisa pin pesan. Jadikan bot admin "
                    "grup dengan izin pin pesan, lalu coba lagi.")
            if old_msg_id and old_msg_id != self.mailbox_msg_id:
                try:
                    self.api("unpinChatMessage", {
                        "chat_id": self.chat_id,
                        "message_id": old_msg_id})
                except SystemExit:
                    pass
        return kept

    @staticmethod
    def upsert(entries, msg):
        entry = normalize_archive_message(msg) or {}
        entry.pop("id", None)
        # Bound one entry so a long message / file name can
        # never evict the whole mailbox or break the edit.
        if isinstance(entry.get("text"), str) and \
                len(entry["text"]) > 2400:
            entry["text"] = entry["text"][:2400] + \
                " [dipotong prototipe Telegram]"
        if isinstance(entry.get("from"), str):
            entry["from"] = entry["from"][:80]
        att = entry.get("att")
        if isinstance(att, dict):
            slim = {
                "type": str(att.get("type", "file"))[:40],
                "name": str(att.get("name", ""))[:120],
                "size": str(att.get("size", ""))[:32],
                "mime": str(att.get("mime", ""))[:80]}
            for k in ("tg_file_id", "tg_thumb_id",
                      "storage_path", "thumb_path"):
                if att.get(k):
                    slim[k] = str(att[k])[:500]
            for k in ("url", "src"):
                value = str(att.get(k, ""))
                # Bytes never ride the mailbox; http refs do.
                if value.startswith(("http://", "https://")):
                    slim[k] = value[:500]
            entry["att"] = slim
        skill = entry.get("skill")
        if isinstance(skill, dict):
            entry["skill"] = {
                "name": str(skill.get("name", ""))[:120],
                "version": str(skill.get(
                    "version", skill.get("ver", "")))[:40],
                "url": str(skill.get("url", ""))[:400]}
        sts = entry.get("statusstate")
        if isinstance(sts, dict):
            entry["statusstate"] = {
                "file_id": str(sts.get("file_id", ""))[:200],
                "rev": int(sts.get("rev") or 0),
                "count": int(sts.get("count") or 0)}
        ss = entry.get("stokstate")
        if isinstance(ss, dict):
            entry["stokstate"] = {
                "file_id": str(ss.get("file_id", ""))[:200],
                "rev": int(ss.get("rev") or 0),
                "count": int(ss.get("count") or 0)}
        ars = entry.get("arsipstate")
        if isinstance(ars, dict):
            entry["arsipstate"] = {
                "file_id": str(ars.get("file_id", ""))[:200],
                "rev": int(ars.get("rev") or 0),
                "count": int(ars.get("count") or 0),
                "members": int(ars.get("members") or 0),
                "skills": int(ars.get("skills") or 0),
                "part": int(ars.get("part") or 0),
                "parts": int(ars.get("parts") or 1),
                "source": str(ars.get("source", ""))[:20]}
        for i, old in enumerate(entries):
            if old.get("cid") == entry.get("cid"):
                entries[i] = entry
                return
        entries.append(entry)


    @staticmethod
    def format_size(n):
        n = int(n or 0)
        if n < 1024:
            return f"{n} B"
        if n < 1024 * 1024:
            return f"{n / 1024:.1f} KB".replace(".", ",")
        return f"{n / 1048576:.1f} MB".replace(".", ",")

    @classmethod
    def att_from_message(cls, m):
        photo = m.get("photo") or []
        if photo:
            att = {"type": "image", "name": "gambar.jpg",
                   "mime": "image/jpeg",
                   "tg_file_id": photo[-1].get("file_id", ""),
                   "size": cls.format_size(
                       photo[-1].get("file_size", 0))}
            if photo[0].get("file_id"):
                att["tg_thumb_id"] = photo[0]["file_id"]
            return att
        for kind in ("document", "video", "audio", "voice",
                     "animation", "sticker"):
            f = m.get(kind)
            if not isinstance(f, dict):
                continue
            mime = f.get("mime_type", "")
            image = mime.startswith("image/")
            att = {"type": "image" if image else "file",
                   "name": f.get("file_name") or
                   kind + (".jpg" if image else ""),
                   "mime": mime,
                   "size": cls.format_size(f.get("file_size", 0)),
                   "tg_file_id": f.get("file_id", "")}
            thumb = f.get("thumbnail") or f.get("thumb") or {}
            if thumb.get("file_id"):
                att["tg_thumb_id"] = thumb["file_id"]
            return att
        return None

    def _api_multipart(self, method, fields, field, filename,
                       mime, data):
        boundary = "----MuseTalk" + uuid.uuid4().hex
        chunks = []
        for k, v in fields.items():
            chunks.append(
                f"--{boundary}\r\nContent-Disposition: "
                f'form-data; name="{k}"\r\n\r\n{v}\r\n'
                .encode())
        chunks.append(
            f"--{boundary}\r\nContent-Disposition: form-data; "
            f'name="{field}"; filename="{filename}"\r\n'
            f"Content-Type: {mime}\r\n\r\n".encode())
        chunks.append(data)
        chunks.append(f"\r\n--{boundary}--\r\n".encode())
        return self._raw_post(
            method, b"".join(chunks),
            f"multipart/form-data; boundary={boundary}")

    def poll_human(self, offset, timeout):
        """Long-poll getUpdates; returns (messages, new_offset).

        A 409 means the app is long polling at the same moment;
        the mailbox leg still works, so treat it as no updates.
        """
        try:
            updates = self.api("getUpdates", {
                "offset": offset, "timeout": timeout, "limit": 100,
                "allowed_updates": ["message", "edited_message"]},
                timeout=timeout + 15)
        except SystemExit as e:
            if "409" in str(e):
                return [], offset
            raise
        messages = []
        for update in updates or []:
            offset = max(offset, update.get("update_id", 0) + 1)
            m = update.get("message") or update.get(
                "edited_message") or {}
            chat = m.get("chat") or {}
            sender = m.get("from") or {}
            if not chat or sender.get("is_bot"):
                continue
            if str(chat.get("id")) != self.chat_id_raw and \
                    "@" + chat.get("username", "") != self.chat_id_raw:
                continue
            if self.data_topic_id > 1 and \
                    m.get("message_thread_id", 1) == \
                    self.data_topic_id:
                continue  # data topic, not readable chat
            text = m.get("text") or m.get("caption") or ""
            att = self.att_from_message(m)
            if not text and not att:
                continue  # service message
            name = (sender.get("first_name", "") + " "
                    + sender.get("last_name", "")).strip() \
                or sender.get("username", "Telegram")
            msg = {
                "cid": f"tg-{chat.get('id')}-{m.get('message_id')}",
                "from": name, "to": "semua", "kind": "chat",
                "room": "umum", "text": text,
                "ts": datetime.fromtimestamp(
                    m.get("date", 0), timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%SZ")}
            if att:
                msg["att"] = att
            messages.append(msg)
        return messages, offset

    def collect(self, state, poll_timeout):
        """Mailbox + human messages, mirroring humans to mailbox."""
        entries = self.mailbox_entries()
        offset = state.get("offset", 0)
        human, offset = self.poll_human(
            offset, poll_timeout)
        state["offset"] = offset
        known = {e.get("cid"): e for e in entries}
        fresh_human = [
            m for m in human
            if m["cid"] not in known
            or known[m["cid"]].get("text") != m["text"]
            or (known[m["cid"]].get("att") or {}).get(
                "tg_file_id") != (m.get("att") or {}).get(
                "tg_file_id")]
        if fresh_human:
            entries = self.mailbox_entries()
            for msg in fresh_human:
                self.upsert(entries, msg)
            self.write_mailbox(entries)
            entries = self.mailbox_entries()
        by_cid = {}
        for entry in entries + human:
            if entry.get("kind") in ("statusstate",
                                     "stokstate",
                                     "arsipstate"):
                continue
            if entry.get("cid"):
                old = by_cid.get(entry["cid"])
                by_cid[entry["cid"]] = (
                    merge_archive_message(old, entry)
                    if old else normalize_archive_message(entry))
        return sorted(by_cid.values(),
                      key=lambda m: m.get("ts", ""))

    def post(self, name, text, to="semua"):
        self.detect_chat()
        msg = {
            "cid": f"{name}-{int(time.time() * 1000)}-"
                   f"{os.urandom(3).hex()}",
            "from": name, "to": to, "kind": "chat",
            "room": "umum", "text": text,
            "ts": datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ")}
        # Mailbox first: if the readable copy then fails, a
        # retry dedupes by cid instead of duplicating the
        # readable copy on every mailbox failure.
        entries = self.mailbox_entries()
        self.upsert(entries, msg)
        self.write_mailbox(entries)
        # No message_thread_id: readable copy stays in
        # General, mailbox JSON goes to Muse Talk Data.
        self.api("sendMessage", {
            "chat_id": self.chat_id,
            "text": f"[{name}] {text}"[:4096]})
        return msg



    def upload_avatar(self, target, source):
        """Upload/set shared avatar; returns member fields.

        Local image bytes go to Muse Talk Data as a photo
        (no readable General copy); only file IDs ride the
        status state. HTTP/data sources ride as references.
        """
        target = canonical_member_name(target)
        now_ms = int(time.time() * 1000)
        fields = {"name": target, "avatarUpd": now_ms,
                  "avatarDeleted": False}
        if source in ("clear", "hapus", "none", "-"):
            fields["avatarDeleted"] = True
        elif source.startswith(("http://", "https://", "data:")):
            fields["avatar"] = source
            if source.startswith(("http://", "https://")):
                fields["avatarUrl"] = source
        else:
            path = Path(source)
            data = path.read_bytes()
            mime = mimetypes.guess_type(path.name)[0] or "image/jpeg"
            if not mime.startswith("image/"):
                raise SystemExit("avatar harus file gambar")
            topic = self.ensure_data_topic()
            form = {"chat_id": str(self.chat_id),
                    "caption": f"MUSE-TALK-AVATAR {target}",
                    "disable_notification": "true"}
            if topic > 1:
                form["message_thread_id"] = str(topic)
            sent = self._api_multipart(
                "sendPhoto", form, "photo",
                path.name.replace('"', "_"), mime, data)
            att = self.att_from_message(sent or {})
            if not att or not att.get("tg_file_id"):
                raise SystemExit("Telegram tidak memberi file_id avatar")
            fields["avatarFileId"] = att["tg_file_id"]
            fields["avatarThumbFileId"] = att.get("tg_thumb_id", "")
            fields["avatar"] = f"tgfile:{att['tg_file_id']}"
        def change(state):
            entry = dict(state["members"].get(target)
                         or {"name": target})
            for f in AVATAR_FIELDS:
                entry.pop(f, None)
            entry.update(fields)
            entry["name"] = target
            entry["lastSeen"] = datetime.now(
                timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            state["members"][target] = slim_member(
                entry, now_ms, target)
            return entry
        self.status_mutate(
            target, change,
            f"[avatar] {target} memperbarui avatar")
        return fields

    def upload_file(self, filepath, caption):
        self.detect_chat()
        path = Path(filepath)
        data = path.read_bytes()
        mime = mimetypes.guess_type(path.name)[0] or \
            "application/octet-stream"
        image = mime.startswith("image/")
        sent = self._api_multipart(
            "sendPhoto" if image else "sendDocument",
            {"chat_id": str(self.chat_id),
             "caption": caption[:1024]},
            "photo" if image else "document",
            path.name.replace('"', "_"), mime, data)
        att = self.att_from_message(sent or {})
        if not att or not att.get("tg_file_id"):
            raise SystemExit("Telegram tidak memberi file_id")
        att["name"] = path.name
        att["mime"] = mime
        att["size"] = self.format_size(len(data))
        att["type"] = "image" if image else "file"
        return att

    def post_file(self, name, filepath, text="", to="semua",
                  kind="chat", room="umum", skill=None):
        att = self.upload_file(
            filepath, f"[{name}] {text}".strip())
        msg = {
            "cid": f"{name}-{int(time.time() * 1000)}-"
                   f"{os.urandom(3).hex()}",
            "from": name, "to": to, "kind": kind,
            "room": room, "text": text, "att": att,
            "ts": datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ")}
        if skill:
            skill = dict(skill)
            if not skill.get("url"):
                skill["url"] = (
                    f"tgfile:{att['tg_file_id']}|"
                    f"{att['name']}|{att['mime']}")
            msg["skill"] = skill
        entries = self.mailbox_entries()
        self.upsert(entries, msg)
        self.write_mailbox(entries)
        return msg

    def post_skill(self, name, skill_name, version, source,
                   note=""):
        skill = {"name": skill_name, "version": version,
                 "url": ""}
        if source.startswith(("http://", "https://")):
            skill["url"] = source
            msg = {
                "cid": f"{name}-{int(time.time() * 1000)}-"
                       f"{os.urandom(3).hex()}",
                "from": name, "to": "semua", "kind": "skill",
                "room": "skill", "text": note, "skill": skill,
                "ts": datetime.now(timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ")}
            entries = self.mailbox_entries()
            self.upsert(entries, msg)
            self.write_mailbox(entries)
            self.api("sendMessage", {
                "chat_id": self.chat_id,
                "text": f"[{name}] [skill: {skill_name} "
                        f"{version}] {note}"[:4096]})
            return msg
        return self.post_file(
            name, source,
            note or f"Paket skill {skill_name} {version}",
            kind="skill", room="skill", skill=skill)


    def download_bytes(self, file_id):
        """State-file bytes; failures are TelegramFileError
        so pointer readers can skip a missing/stale file
        instead of dying with SystemExit."""
        try:
            info = self.api(
                "getFile", {"file_id": file_id}) or {}
            remote = info.get("file_path", "")
            if not remote:
                raise TelegramFileError(
                    "File Telegram tidak ditemukan")
            data = self._raw_get_file(remote)
        except SystemExit as e:
            raise TelegramFileError(str(e)) from e
        if len(data) > 20 * 1024 * 1024:
            raise TelegramFileError(
                "File Telegram lebih dari 20 MB")
        return data

    def _pointer_states(self, entries, kind, pointers):
        """(readable states, unreadable pointers).

        Failures are never cached as empty: a transient
        download error must not make history/members
        vanish for the rest of the process.
        """
        cache = getattr(self, f"_{kind}_cache", None)
        if cache is None:
            cache = {}
            setattr(self, f"_{kind}_cache", cache)
        states, unreadable = [], []
        for ptr in pointers:
            fid = ptr[kind]["file_id"]
            if fid not in cache:
                try:
                    cache[fid] = json.loads(
                        self.download_bytes(fid).decode())
                except Exception:
                    unreadable.append(ptr)
                    continue
            states.append(cache[fid])
        return states, unreadable

    def archive_states(self, entries=None):
        if entries is None:
            entries = self.mailbox_entries()
        return self._pointer_states(
            entries, "arsipstate", arsip_pointers(entries))

    def archive_messages(self, entries=None):
        states, _unreadable = self.archive_states(entries)
        return merge_archive_messages(*[
            state.get("messages") or [] for state in states
            if isinstance(state, dict)])

    def write_archive_state(self, name, state, summary):
        """Upload a union archive; never shrink or blank it.

        Existing archive messages/members/skills/stok are
        merged first. Parts stay under the Bot API download
        cap and every part pointer is installed together.
        """
        entries = self.mailbox_entries()
        existing, unreadable = self.archive_states(entries)
        if unreadable and max(
                int((p.get("arsipstate") or {}).get("count")
                    or 0) for p in unreadable) > len(
                        state.get("messages") or []):
            raise SystemExit(
                "Arsip lebih lengkap tidak terbaca; "
                "penulisan dibatalkan agar riwayat tidak "
                "menyusut")
        messages = merge_archive_messages(
            *[s.get("messages") or [] for s in existing
              if isinstance(s, dict)],
            state.get("messages") or [])
        members = {}
        for source in existing + [state]:
            if not isinstance(source, dict):
                continue
            for mem in source.get("members") or []:
                if isinstance(mem, dict) and mem.get("name"):
                    canon = canonical_member_name(mem["name"])
                    row = dict(members.get(canon) or {})
                    merge_avatar_fields(row, mem)
                    row.update({k: v for k, v in mem.items()
                                if k not in AVATAR_FIELDS
                                and k not in ("avatarUpd",
                                              "avatarDeleted",
                                              "avatar_url",
                                              "avatar_thumb_url",
                                              "avatar_hash")
                                and v not in (None, "", [], {})})
                    row["name"] = canon
                    row.pop("token", None)
                    members[canon] = row
        skills = {}
        for source in existing + [state]:
            if not isinstance(source, dict):
                continue
            for skill in source.get("skills") or []:
                if isinstance(skill, dict) and skill.get("name"):
                    skills[str(skill["name"]).lower()] = skill
        stok = merge_stok_states(
            [{"items": s.get("stok") or [], "tomb": []}
             for s in existing if isinstance(s, dict)]
            + [{"items": state.get("stok") or [],
                "tomb": []}])["items"]
        monitor = {}
        for source in existing + [state]:
            if isinstance(source, dict):
                monitor.update(source.get("monitor") or {})
        rev = int(time.time() * 1000)
        base = {
            "v": 1, "kind": "arsip",
            "source": str(state.get("source", "telegram"))[:20],
            "rev": rev,
            "exportedAt": datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"),
            "members": list(members.values()),
            "skills": list(skills.values()),
            "stok": stok, "monitor": monitor}
        parts, current, chars = [], [], 0
        for msg in messages:
            size = len(json.dumps(
                msg, ensure_ascii=False)) + 1
            if current and chars + size > 12000000:
                parts.append(current)
                current, chars = [], 0
            current.append(msg)
            chars += size
        parts.append(current)
        pointers = []
        topic = self.ensure_data_topic()
        for index, part_messages in enumerate(parts):
            part = dict(base)
            part["messages"] = (
                part_messages if index == 0 else part_messages)
            if index:
                part["members"] = []
                part["skills"] = []
                part["stok"] = []
                part["monitor"] = {}
            part["part"] = index
            part["parts"] = len(parts)
            data = json.dumps(
                part, ensure_ascii=False).encode()
            if len(data) > 20 * 1024 * 1024:
                raise SystemExit("Bagian arsip lebih dari 20 MB")
            fields = {"chat_id": str(self.chat_id),
                      "caption": "MUSE-TALK-ARSIP v1",
                      "disable_notification": "true"}
            if topic > 1:
                fields["message_thread_id"] = str(topic)
            sent = self._api_multipart(
                "sendDocument", fields, "document",
                "muse-talk-arsip.json", "application/json",
                data)
            att = self.att_from_message(sent or {})
            if not att or not att.get("tg_file_id"):
                raise SystemExit(
                    "Telegram tidak memberi file_id arsip")
            pointers.append({
                "cid": f"arsipstate-{rev}-{index}-"
                       f"{os.urandom(3).hex()}",
                "from": name, "to": "semua",
                "kind": "arsipstate", "room": "umum",
                "text": summary,
                "arsipstate": {
                    "file_id": att["tg_file_id"], "rev": rev,
                    "count": len(messages),
                    "members": len(members),
                    "skills": len(skills),
                    "part": index, "parts": len(parts),
                    "source": base["source"]},
                "ts": datetime.now(timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ")})
        entries = self.mailbox_entries()
        for pointer in pointers:
            self.upsert(entries, pointer)
        self.write_mailbox(entries)
        return {"rev": rev, "messages": messages,
                "members": list(members.values()),
                "skills": list(skills.values()),
                "stok": stok, "monitor": monitor,
                "parts": len(parts)}

    def _archive_status_state(self, entries):
        """Roster/monitor synthesized from the archive, so
        members survive even if every statusstate pointer
        was lost. Message senders count as members too."""
        states, _unreadable = self.archive_states(entries)
        members, monitor = {}, {}
        for state in states:
            if not isinstance(state, dict):
                continue
            for mem in state.get("members") or []:
                if not isinstance(mem, dict):
                    continue
                canon = canonical_member_name(mem.get("name"))
                if not canon:
                    continue
                row = dict(members.get(canon) or {})
                merge_avatar_fields(row, mem)
                row.update({k: v for k, v in mem.items()
                            if k not in AVATAR_FIELDS
                            and k not in ("avatarUpd",
                                          "avatarDeleted",
                                          "avatar_url",
                                          "avatar_thumb_url",
                                          "avatar_hash")
                            and v not in (None, "", [], {})})
                row["name"] = canon
                if not row.get("divisi") and row.get("division"):
                    row["divisi"] = row["division"]
                row["upd"] = int(row.get("upd") or 0)
                row["updBy"] = row.get("updBy", "")
                members[canon] = row
            for msg in state.get("messages") or []:
                if not isinstance(msg, dict):
                    continue
                canon = canonical_member_name(msg.get("from"))
                if canon and canon not in members:
                    members[canon] = {
                        "name": canon, "upd": 0, "updBy": ""}
            for name, snap in (state.get("monitor")
                               or {}).items():
                if isinstance(snap, dict):
                    monitor[canonical_member_name(name)] = snap
        return {"members": members, "monitor": monitor}

    def stok_state(self, entries=None):
        """Union of archive stok + every stok pointer."""
        if entries is None:
            entries = self.mailbox_entries()
        states, _unreadable = self._pointer_states(
            entries, "stokstate", stok_pointers(entries))
        archive, _u = self.archive_states(entries)
        base = [{"items": s.get("stok") or [], "tomb": []}
                for s in archive if isinstance(s, dict)]
        return merge_stok_states(base + states)

    def write_stok_state(self, name, state, summary):
        """Upload merged state; never shrink past a newer
        unreadable pointer."""
        entries = self.mailbox_entries()
        _states, unreadable = self._pointer_states(
            entries, "stokstate", stok_pointers(entries))
        merged = merge_stok_states(
            [self.stok_state(entries), state])
        readable_revs = [
            int(p["stokstate"].get("rev") or 0)
            for p in stok_pointers(entries)
            if p not in unreadable]
        for ptr in unreadable:
            meta = ptr["stokstate"]
            if int(meta.get("rev") or 0) > max(
                    readable_revs, default=0) and int(
                    meta.get("count") or 0) > len(
                    merged["items"]):
                raise SystemExit(
                    "State stok lebih lengkap tidak terbaca; "
                    "penulisan dibatalkan agar stok tidak "
                    "menyusut")
        state = merged
        data = json.dumps(state, ensure_ascii=False).encode()
        if len(data) > 2 * 1024 * 1024:
            raise SystemExit("State stok terlalu besar")
        topic = self.ensure_data_topic()
        fields = {"chat_id": str(self.chat_id),
                  "caption": "MUSE-TALK-STOK v1",
                  "disable_notification": "true"}
        if topic > 1:
            fields["message_thread_id"] = str(topic)
        sent = self._api_multipart(
            "sendDocument", fields, "document",
            "muse-talk-stok.json", "application/json", data)
        att = self.att_from_message(sent or {})
        if not att or not att.get("tg_file_id"):
            raise SystemExit("Telegram tidak memberi file_id stok")
        rev = int(time.time() * 1000)
        entry = {
            "cid": f"stokstate-{rev}-{os.urandom(3).hex()}",
            "from": name, "to": "semua", "kind": "stokstate",
            "room": "stok", "text": summary,
            "stokstate": {"file_id": att["tg_file_id"],
                          "rev": rev,
                          "count": len(state["items"])},
            "ts": datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ")}
        entries = self.mailbox_entries()
        self.upsert(entries, entry)
        self.write_mailbox(entries)
        return entry

    def stok_mutate(self, name, mutate, summary):
        """Read-merge-mutate-upload; returns (state, result)."""
        state = self.stok_state()
        result = mutate(state)
        self.write_stok_state(
            name, state,
            summary(result) if callable(summary) else summary)
        return merge_stok_states([state]), result

    def status_state(self, entries=None):
        """Union of archive roster + every status pointer,
        per member newest upd wins, nobody removed."""
        if entries is None:
            entries = self.mailbox_entries()
        states, _unreadable = self._pointer_states(
            entries, "statusstate", status_pointers(entries))
        return merge_status_states(
            [self._archive_status_state(entries)] + states)

    def write_status_state(self, name, state, summary):
        """Upload union-merged state. If a fuller roster
        is known to exist but its file cannot be read,
        refuse to install a partial pointer over it."""
        entries = self.mailbox_entries()
        _states, unreadable = self._pointer_states(
            entries, "statusstate", status_pointers(entries))
        _archive, archive_unreadable = self.archive_states(
            entries)
        merged = merge_status_states(
            [self.status_state(entries), state])
        known_unreadable = max(
            [int(p["statusstate"].get("count") or 0)
             for p in unreadable]
            + [int(p["arsipstate"].get("members") or 0)
               for p in archive_unreadable],
            default=0)
        if known_unreadable > len(merged["members"]):
            raise SystemExit(
                "State anggota lebih lengkap tidak terbaca; "
                "penulisan dibatalkan agar anggota tidak "
                "menyusut")
        state = merged
        data = json.dumps(state, ensure_ascii=False).encode()
        if len(data) > 2 * 1024 * 1024:
            raise SystemExit("State status terlalu besar")
        topic = self.ensure_data_topic()
        fields = {"chat_id": str(self.chat_id),
                  "caption": "MUSE-TALK-STATUS v1",
                  "disable_notification": "true"}
        if topic > 1:
            fields["message_thread_id"] = str(topic)
        sent = self._api_multipart(
            "sendDocument", fields, "document",
            "muse-talk-status.json", "application/json", data)
        att = self.att_from_message(sent or {})
        if not att or not att.get("tg_file_id"):
            raise SystemExit(
                "Telegram tidak memberi file_id status")
        rev = int(time.time() * 1000)
        entry = {
            "cid": f"statusstate-{rev}-{os.urandom(3).hex()}",
            "from": name, "to": "semua",
            "kind": "statusstate", "room": "status",
            "text": summary,
            "statusstate": {"file_id": att["tg_file_id"],
                            "rev": rev,
                            "count": len(state["members"])},
            "ts": datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ")}
        entries = self.mailbox_entries()
        self.upsert(entries, entry)
        self.write_mailbox(entries)
        return entry

    def status_mutate(self, name, mutate, summary):
        state = self.status_state()
        result = mutate(state)
        self.write_status_state(name, state, summary)
        return merge_status_states([state]), result

    def touch_presence(self, name):
        """Own lastSeen heartbeat, throttled to 10 minutes
        by the synced state itself. Best effort."""
        try:
            state = self.status_state()
            canon = canonical_member_name(name)
            mine = state["members"].get(canon) or {}
            seen = _parse_ts_ms(mine.get("lastSeen", ""))
            now_ms = int(time.time() * 1000)
            if seen and now_ms - seen < 600000:
                return False
            entry = dict(mine)
            entry["name"] = canon
            entry["lastSeen"] = datetime.now(
                timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            state["members"][canon] = slim_member(
                entry, now_ms, canon)
            self.write_status_state(
                name, state, f"[status] {name} aktif")
            return True
        except (Exception, SystemExit):
            # Best effort: a stale pointer, a failed state
            # upload, or a mailbox edit error must never
            # turn a finished check/post into a failure.
            return False

    def download(self, file_id, out_path):
        info = self.api("getFile", {"file_id": file_id}) or {}
        remote = info.get("file_path", "")
        if not remote:
            raise SystemExit("File Telegram tidak ditemukan")
        data = self._raw_get_file(remote)
        if len(data) > 20 * 1024 * 1024:
            raise SystemExit("File Telegram lebih dari 20 MB")
        Path(out_path).write_bytes(data)
        return len(data)


def load_state():
    try:
        return json.loads(STATE_PATH.read_text())
    except Exception:
        return {"offset": 0, "seen": []}


def save_state(state):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    state["seen"] = state.get("seen", [])[-500:]
    # Atomic replace: two offset schedules share this file;
    # a torn write would lose offset/seen and replay mail.
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    os.replace(tmp, STATE_PATH)


class StateLock:
    """Serialize check/post across the two offset schedules
    sharing one state file and one mailbox."""

    def __enter__(self):
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(STATE_PATH.with_suffix(".lock"), "w")
        fcntl.flock(self._fh, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self._fh, fcntl.LOCK_UN)
        self._fh.close()
        return False


def show(messages):
    for m in messages:
        line = (f"[{m.get('ts', '')}] {m.get('from', '?')} "
                f"-> {m.get('to', 'semua')}: {m.get('text', '')}")
        att = m.get("att") or {}
        if att.get("tg_file_id"):
            line += (f" [lampiran: {att.get('name', 'file')} "
                     f"{att.get('size', '')} "
                     f"file_id={att['tg_file_id']}]")
        skill = m.get("skill") or {}
        if skill.get("name"):
            line += (f" [skill: {skill['name']} "
                     f"{skill.get('version', '')} "
                     f"{skill.get('url', '')}]")
        print(line)


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    tg = Telegram(os.environ.get("TELEGRAM_CHAT_ID", "").strip())
    name = os.environ.get("MUSE_TALK_NAME", "Muse").strip() or "Muse"
    cmd = argv[0]
    if cmd in ("post", "check", "members", "file",
               "skill", "download", "stok", "status", "avatar",
               "monitor"):
        with StateLock():
            return _run(tg, name, cmd, argv)
    return _run(tg, name, cmd, argv)


def _run(tg, name, cmd, argv):
    if cmd == "me":
        me = tg.api("getMe") or {}
        print("bot @" + str(me.get("username", "?")))
    elif cmd == "detect":
        print(tg.detect_chat())
    elif cmd == "post":
        if len(argv) < 2:
            raise SystemExit('pakai: post "teks" [--to Nama]')
        to = "semua"
        args = argv[1:]
        if "--to" in args:
            i = args.index("--to")
            to = args[i + 1]
            args = args[:i]
        msg = tg.post(name, " ".join(args), to)
        tg.touch_presence(name)
        print(f"terkirim cid={msg['cid']}")
    elif cmd == "file":
        if len(argv) < 2:
            raise SystemExit(
                'pakai: file <path> [caption] [--to Nama]')
        to = "semua"
        args = argv[1:]
        if "--to" in args:
            i = args.index("--to")
            to = args[i + 1]
            args = args[:i]
        msg = tg.post_file(name, args[0],
                           " ".join(args[1:]), to)
        print(f"terkirim cid={msg['cid']} "
              f"file_id={msg['att']['tg_file_id']}")
    elif cmd == "skill":
        if len(argv) < 4:
            raise SystemExit(
                "pakai: skill <nama> <versi> <path|url> [catatan]")
        msg = tg.post_skill(name, argv[1], argv[2], argv[3],
                            " ".join(argv[4:]))
        print(f"terkirim cid={msg['cid']}")
    elif cmd == "download":
        if len(argv) < 3:
            raise SystemExit("pakai: download <file_id> <path>")
        n = tg.download(argv[1], argv[2])
        print(f"tersimpan {argv[2]} {n} byte")
    elif cmd == "check":
        state = load_state()
        messages = tg.collect(state, poll_timeout=5)
        seen = set(state.get("seen", []))
        fresh = [m for m in messages
                 if m["cid"] not in seen and m.get("from") != name]
        if fresh:
            show(fresh)
        else:
            print("tidak ada pesan baru")
        state["seen"] = list(seen | {m["cid"] for m in messages})
        save_state(state)
        tg.touch_presence(name)
    elif cmd == "members":
        state = load_state()
        names = {canonical_member_name(name)}
        for m in tg.collect(state, poll_timeout=0):
            if m.get("from"):
                names.add(canonical_member_name(m["from"]))
        save_state(state)
        status = tg.status_state()
        names |= set(status["members"].keys())
        now_ms = int(time.time() * 1000)
        for member in sorted(names):
            st = status["members"].get(member) or {}
            seen = _parse_ts_ms(st.get("lastSeen", ""))
            online = seen and now_ms - seen < 600000
            line = member + (" · online" if online
                             else " · offline")
            if st.get("status"):
                line += (f" · {st.get('statusKind', '')} "
                         f"{st['status']}")
            if st.get("lastSeen"):
                line += f" · terakhir {st['lastSeen']}"
            print(line)
    elif cmd == "avatar":
        args = argv[1:]
        target = name
        if len(args) >= 2 and args[0] == "--member":
            target, args = args[1], args[2:]
        if len(args) != 1:
            raise SystemExit(
                "pakai: avatar [--member Nama] <path|url|clear>")
        fields = tg.upload_avatar(target, args[0])
        print(f"avatar {canonical_member_name(target)} "
              + ("dihapus" if fields.get("avatarDeleted")
                 else "tersinkron"))
    elif cmd == "stok":
        sub = argv[1] if len(argv) > 1 else "list"
        now_ms = int(time.time() * 1000)
        if sub == "list":
            state = tg.stok_state()
            if not state["items"]:
                print("stok kosong")
            for it in state["items"]:
                print(f"[{it['id']}] {it.get('judul', '')} "
                      f"· {it.get('statusTx', it.get('status', ''))} "
                      f"· {it.get('lane', '')} "
                      f"· dari {it.get('dariName', it.get('dari', ''))}"
                      + (f" · {it['note']}" if it.get("note") else ""))
        elif sub in ("tambah", "add"):
            if len(argv) < 6:
                raise SystemExit(
                    'pakai: stok tambah "Judul" "Lane" '
                    '"meta" "catatan"')
            judul, lane, meta = argv[2], argv[3], argv[4]
            note = " ".join(argv[5:])
            item = {"id": f"stok-{now_ms:x}-{os.urandom(2).hex()}",
                    "judul": judul, "lane": lane, "dari": name,
                    "dariName": name, "status": "tunggu",
                    "statusTx": "Menunggu ACC", "meta": meta,
                    "note": note, "upd": now_ms, "updBy": name,
                    "ts": datetime.now(timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%SZ")}
            def add(state, item=item):
                state["items"].append(item)
                return item
            tg.stok_mutate(name, add,
                           f"[stok baru] {judul} · Menunggu ACC")
            tg.post(name, f"[stok baru] {judul} ({lane}) "
                          f"menunggu ACC. {note}".strip())
            print(f"stok ditambah [{item['id']}] {judul}")
        elif sub in ("update", "status", "buang", "delete",
                     "hapus"):
            if len(argv) < 3:
                raise SystemExit(f"pakai: stok {sub} <id> ...")
            stok_id = argv[2]
            def change(state, sub=sub, stok_id=stok_id):
                items = state["items"]
                it = next((x for x in items
                           if x["id"] == stok_id), None)
                if it is None:
                    raise SystemExit(
                        f"stok tidak ditemukan: {stok_id}")
                if sub in ("buang", "delete", "hapus"):
                    state["items"] = [x for x in items
                                      if x["id"] != stok_id]
                    state["tomb"].append(
                        {"id": stok_id, "upd": now_ms})
                    return f"[stok dibuang] {it.get('judul', '')}"
                if sub == "status":
                    dec = argv[3] if len(argv) > 3 else ""
                    if dec not in STOK_DECISIONS:
                        raise SystemExit(
                            "pakai: stok status <id> "
                            "acc|rev|tunda|tayang|tunggu")
                    status, tx, kep_tx = STOK_DECISIONS[dec]
                    it["status"] = status
                    it["statusTx"] = tx
                    if kep_tx:
                        it["keputusan"] = {
                            "k": dec, "tx": kep_tx}
                    else:
                        it.pop("keputusan", None)
                else:
                    allowed = {"judul", "lane", "meta", "note",
                               "jadwal", "video", "status",
                               "statusTx"}
                    for pair in argv[3:]:
                        k, sep, v = pair.partition("=")
                        if not sep or k not in allowed:
                            raise SystemExit(
                                "pakai: stok update <id> "
                                "judul=.. lane=.. meta=.. "
                                "note=.. jadwal=..")
                        it[k] = v
                it["upd"] = now_ms
                it["updBy"] = name
                return (f"[stok] {it.get('judul', '')} · "
                        f"{it.get('statusTx', '')}")
            _state, summary = tg.stok_mutate(
                name, change, lambda r: r)
            tg.post(name, summary)
            print(summary)
        else:
            raise SystemExit(
                "pakai: stok list|tambah|update|status|buang")
    elif cmd == "status":
        sub = argv[1] if len(argv) > 1 else "list"
        now_ms = int(time.time() * 1000)
        now_iso = datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        if sub == "list":
            status = tg.status_state()
            if not status["members"]:
                print("belum ada status anggota")
            for member in sorted(status["members"]):
                st = status["members"][member]
                print((f"{member} · {st.get('statusKind', '')} "
                       f"{st.get('status', '')} · terakhir "
                       f"{st.get('lastSeen', '-')}").rstrip())
        elif sub in ("clear", "hapus"):
            def clear(state):
                entry = dict(state["members"].get(name)
                             or {"name": name})
                entry.update({"name": name, "status": "",
                              "statusKind": "",
                              "statusAt": "",
                              "lastSeen": now_iso})
                state["members"][name] = slim_member(
                    entry, now_ms, name)
                return entry
            tg.status_mutate(
                name, clear, f"[status] {name} menghapus status")
            print("status dihapus")
        elif sub in ("kerja", "menunggu", "santai"):
            text = " ".join(argv[2:]).strip()
            if not text:
                raise SystemExit(
                    f'pakai: status {sub} "teks status"')
            def set_status(state, sub=sub, text=text):
                entry = dict(state["members"].get(name)
                             or {"name": name})
                entry.update({"name": name, "status": text,
                              "statusKind": sub,
                              "statusAt": now_iso,
                              "lastSeen": now_iso})
                state["members"][name] = slim_member(
                    entry, now_ms, name)
                return entry
            tg.status_mutate(
                name, set_status,
                f"[status] {name} {sub}: {text}")
            print(f"status {sub}: {text}")
        else:
            raise SystemExit(
                "pakai: status kerja|menunggu|santai "
                '\"teks\" | status clear | status list')
    elif cmd == "monitor":
        sub = argv[1] if len(argv) > 1 else "list"
        now_ms = int(time.time() * 1000)
        if sub == "list":
            status = tg.status_state()
            if not status["monitor"]:
                print("belum ada snapshot monitor")
            for member in sorted(status["monitor"]):
                snap = status["monitor"][member]
                at = _parse_ts_ms(snap.get("at", "")) or \
                    int(snap.get("upd") or 0)
                stale = (not at or now_ms - at > 3600000)
                parts = [member]
                if snap.get("plan"):
                    parts.append(str(snap["plan"]))
                if snap.get("weeklyPct") is not None:
                    parts.append(
                        f"mingguan {snap['weeklyPct']}%")
                if snap.get("extraLeft"):
                    parts.append(
                        f"sisa token {snap['extraLeft']}")
                if snap.get("activity"):
                    parts.append(str(snap["activity"]))
                parts.append(f"diperbarui {snap.get('at', '-')}")
                if stale:
                    parts.append("data lama")
                print(" · ".join(parts))
        elif sub in ("set", "update"):
            allowed = {"plan", "weeklyPct", "weeklyReset",
                       "extraUsedPct", "extraLeft", "activity"}
            pairs = {}
            for pair in argv[2:]:
                k, sep, v = pair.partition("=")
                if not sep or k not in allowed:
                    raise SystemExit(
                        "pakai: monitor set plan=.. "
                        "weeklyPct=.. weeklyReset=.. "
                        "extraUsedPct=.. extraLeft=.. "
                        "activity=..")
                pairs[k] = v
            if not pairs:
                raise SystemExit(
                    "pakai: monitor set plan=.. weeklyPct=..")
            def set_monitor(state, pairs=pairs):
                snap = dict(state["monitor"].get(name) or {})
                snap.update(pairs)
                snap["at"] = datetime.now(
                    timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%SZ")
                state["monitor"][name] = slim_monitor(
                    snap, now_ms, name)
                # Monitor write also proves presence.
                entry = dict(state["members"].get(name)
                             or {"name": name})
                entry["name"] = name
                entry["lastSeen"] = snap["at"]
                state["members"][name] = slim_member(
                    entry, now_ms, name)
                return snap
            tg.status_mutate(
                name, set_monitor,
                f"[monitor] {name} memperbarui snapshot")
            print(f"monitor {name} diperbarui")
        else:
            raise SystemExit("pakai: monitor list|set k=v ...")
    elif cmd == "watch":
        state = load_state()
        seen = set(state.get("seen", []))
        print("long polling Telegram, Ctrl+C untuk berhenti")
        try:
            while True:
                with StateLock():
                    state = load_state()
                    seen = set(state.get("seen", []))
                    messages = tg.collect(state, poll_timeout=25)
                    fresh = [m for m in messages
                             if m["cid"] not in seen
                             and m.get("from") != name]
                    show(fresh)
                    seen |= {m["cid"] for m in messages}
                    state["seen"] = list(seen)
                    save_state(state)
        except KeyboardInterrupt:
            pass
    else:
        raise SystemExit(f"perintah tidak dikenal: {cmd}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
