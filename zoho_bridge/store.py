"""SQLite-backed view of the mailbox: folder map, UID assignment, flags, body cache.

Zoho stays the source of truth; the DB is a local, additive mirror so IMAP
sequence numbers/UIDs stay stable between polls.
"""
import email.utils
import io as _io
import json
import os
import re
import sqlite3
import threading
import time
from email import policy
from email.parser import BytesParser

SCHEMA = """
CREATE TABLE IF NOT EXISTS folders(
  imap_name TEXT PRIMARY KEY, zoho_id TEXT NOT NULL,
  special TEXT DEFAULT '', parent TEXT DEFAULT '', mtime INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS folder_meta(
  imap_name TEXT PRIMARY KEY, next_uid INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS messages(
  folder TEXT NOT NULL, zmid TEXT NOT NULL, uid INTEGER NOT NULL,
  flags TEXT DEFAULT '', "date" REAL DEFAULT 0, size INTEGER DEFAULT 0,
  subject TEXT DEFAULT '', "from" TEXT DEFAULT '', "to" TEXT DEFAULT '',
  is_answered INTEGER DEFAULT 0, is_forwarded INTEGER DEFAULT 0,
  fetched INTEGER DEFAULT 0, added REAL DEFAULT 0,
  PRIMARY KEY(folder, zmid));
CREATE INDEX IF NOT EXISTS idx_msg_uid ON messages(folder, uid);
CREATE TABLE IF NOT EXISTS body_cache(
  zmid TEXT PRIMARY KEY, bytes BLOB NOT NULL, mtime REAL NOT NULL);
"""

_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def internaldate(epoch, offset_seconds=None):
    """IMAP INTERNALDATE for an epoch. Defaults to the machine's local zone;
    `offset_seconds` (POSIX sign: west positive) overrides it."""
    lt = time.localtime(epoch)
    gmt = time.altzone if lt.tm_isdst else time.timezone
    if offset_seconds is not None:
        gmt = offset_seconds
    sign = "-" if gmt > 0 else "+"
    gmt = abs(gmt)
    return "%02d-%s-%04d %02d:%02d:%02d %s%02d%02d" % (
        lt.tm_mday, _MONTHS[lt.tm_mon - 1], lt.tm_year,
        lt.tm_hour, lt.tm_min, lt.tm_sec, sign, gmt // 3600, (gmt % 3600) // 60)


def _imap_str(s):
    """Quoted IMAP string. Control characters become spaces: a folded header
    value put a bare LF inside an ENVELOPE line, which split the response and
    desynchronised the client mid-stream."""
    if not s:
        return '""'
    s = "".join(" " if (ord(c) < 32 or ord(c) == 127) else c for c in str(s))
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _addr_list(raw):
    """'Name <a@b>, x@y' -> IMAP envelope address list.

    RFC 3501 defines each address as (addr-name, addr-adl, mailbox, host);
    putting the display name in the ADL slot made strict clients rebuild the
    address as "example@john@example.com".
    """
    raw = raw or ""
    out = []
    try:
        for name, addr in email.utils.getaddresses([raw]):
            mailbox, _, host = addr.partition("@")
            if not addr:
                continue
            out.append("(%s NIL %s %s)" % (_imap_str(name) if name else "NIL",
                                           _imap_str(mailbox or None),
                                           _imap_str(host or None)))
    except Exception:
        pass
    if not out:
        return "NIL"
    return "(" + "".join(out) + ")"


def _env_str(v):
    """nstring: absent values are NIL, header folding is removed."""
    if v is None:
        return "NIL"
    return _imap_str(re.sub(r"\r?\n(?=[ \t])", "", str(v)).strip())


def _env_date(v):
    """ENVELOPE date member: an IMAP date-time, NOT the raw RFC 2822 header.

    RFC 3501 7.4.2 defines the first envelope member as <date-time>
    (DD-Mon-YYYY HH:MM:SS +ZZzz). Passing the Date header through verbatim
    ("Mon, 23 Nov 2026 10:01:00 +0700") is a protocol violation that strict
    clients can misparse when building the message list. Unparseable or absent
    dates are NIL, which is legal.
    """
    if not v:
        return "NIL"
    try:
        return _imap_str(internaldate(
            email.utils.parsedate_to_datetime(str(v)).timestamp()))
    except Exception:
        return "NIL"


def envelope_from_raw(raw):
    """RFC 3501 ENVELOPE. Header values stay as sent (encoded words included):
    the date is the message's own Date header, and Sender/Reply-To fall back to
    From as the RFC requires."""
    msg = BytesParser(policy=policy.compat32).parse(_io.BytesIO(raw), headersonly=True)

    def h(name):
        v = msg.get(name)
        return re.sub(r"\r?\n(?=[ \t])", "", str(v)) if v is not None else None

    def addrs(value):
        return _addr_list(value) if value and value.strip() else "NIL"
    frm = h("From")
    return "(%s %s %s %s %s %s %s %s %s %s)" % (
        _env_date(h("Date")), _env_str(h("Subject")), addrs(frm),
        addrs(h("Sender") or frm), addrs(h("Reply-To") or frm), addrs(h("To")),
        addrs(h("Cc")), addrs(h("Bcc")),
        _env_str(h("In-Reply-To")), _env_str(h("Message-ID")))


_FLAGS = {"\\Seen", "\\Flagged", "\\Answered", "\\Deleted", "\\Draft", "$Forwarded"}


_UNREAD_WORDS = ("", "0", "unread", "none", "null", "flag_not_set", "unseen")


def flags_from_summary(m):
    """IMAP flags implied by a Zoho message summary row.

    Zoho spells read state as `status` = "1"/"0" on the List Emails API (its
    OpenAPI: "1 for read, 0 for unread") and as the words "read"/"unread" on the
    Search API. Flags are `flagid`, a *name* (flag_not_set|info|important|
    followup) on List and a numeric code (0..3) on Search. Both are accepted.
    """
    flags = set()
    if m.get("mode") == "DRAFT":
        flags.add("\\Draft")
    status = str(m.get("status") or "").strip().lower()
    if status in ("1", "read", "seen", "true") or \
            str(m.get("seen", "")).lower() in ("true", "1"):
        flags.add("\\Seen")
    flag = m.get("flagid")
    if flag is None:
        flag = m.get("flag")
    if flag is not None and str(flag).strip().lower() not in _UNREAD_WORDS:
        flags.add("\\Flagged")
    if str(m.get("isFlagged", "")).lower() in ("true", "1"):
        flags.add("\\Flagged")
    if str(m.get("isAnswered", "")).lower() in ("true", "1"):
        flags.add("\\Answered")
    if str(m.get("isForwarded", "")).lower() in ("true", "1"):
        flags.add("$Forwarded")
    return flags


# System flags are case-insensitive (RFC 3501 2.4.1). Outlook for Mac sends
# "\DELETED" and "\SEEN"; matching _FLAGS exactly made those vanish, so a
# STORE answered OK, EXPUNGE found nothing to remove, and the message simply
# stayed in the folder — the client was told the delete had worked.
_FLAG_CANON = {f.lower(): f for f in _FLAGS}


def parse_flags(s):
    r"""Split a flag list, canonicalising system-flag case.

    Unknown tokens are kept as sent rather than dropped: PERMANENTFLAGS
    advertises \*, so a client may set a keyword and expect it to stick.
    Dropping unknown tokens silently is how an uppercase \DELETED became a
    no-op that still answered OK.
    """
    out = set()
    for f in (s or "").split():
        out.add(_FLAG_CANON.get(f.lower(), f))
    return out


class Store:
    def __init__(self, path, log=print):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript(SCHEMA)
        self.db.commit()
        self.lock = threading.RLock()
        self.log = log

    # ---------- folders ----------
    def upsert_folder(self, imap_name, zoho_id, special="", parent=""):
        with self.lock:
            row = self.db.execute("SELECT zoho_id FROM folders WHERE imap_name=?",
                                  (imap_name,)).fetchone()
            if row is None:
                self.db.execute("INSERT INTO folders VALUES(?,?,?,?,?)",
                                (imap_name, zoho_id, special, parent, time.time()))
                self.db.execute("INSERT OR IGNORE INTO folder_meta VALUES(?,1)", (imap_name,))
            elif row[0] != zoho_id:
                # folder recreated upstream: remap, reset mirror
                self.db.execute("UPDATE folders SET zoho_id=?, mtime=? WHERE imap_name=?",
                                (zoho_id, time.time(), imap_name))
                self.db.execute("DELETE FROM messages WHERE folder=?", (imap_name,))
                self.db.execute("UPDATE folder_meta SET next_uid=1 WHERE imap_name=?", (imap_name,))
            self.db.commit()

    def folders(self):
        with self.lock:
            return self.db.execute(
                "SELECT imap_name, zoho_id, special, parent FROM folders ORDER BY imap_name"
            ).fetchall()

    def folder_zoho_id(self, name):
        with self.lock:
            r = self.db.execute("SELECT zoho_id FROM folders WHERE imap_name=?", (name,)).fetchone()
            return r[0] if r else None

    def bump_folder(self, name):
        """Force a UIDVALIDITY change so clients re-sync from scratch.

        Needed whenever the folder's UID space is materially rebuilt — most
        importantly the empty -> populated transition, which happens the first
        time a folder is mirrored. Without it a client that cached "this folder
        is empty" keeps that state forever, because nothing told it to look
        again: that is exactly the "connects, syncs, shows no messages" symptom.
        """
        with self.lock:
            self.db.execute("UPDATE folders SET mtime=? WHERE imap_name=?",
                            (time.time(), name))
            self.db.commit()

    def folder_validity(self, name):
        """Stable UIDVALIDITY for a mailbox.

        RFC 3501 requires this to change whenever UIDs are reassigned. It is
        derived from the folder row's mtime, which upsert_folder bumps exactly
        when a folder is (re)created upstream or remapped — so a client that
        cached UIDs is forced to re-sync instead of silently resolving old UIDs
        to different messages.
        """
        with self.lock:
            r = self.db.execute("SELECT mtime FROM folders WHERE imap_name=?", (name,)).fetchone()
            return int(r[0]) if r and r[0] else 1

    def rename_folder(self, old, new):
        with self.lock:
            self.db.execute("UPDATE folders SET imap_name=? WHERE imap_name=?", (new, old))
            self.db.execute("UPDATE folder_meta SET imap_name=? WHERE imap_name=?", (new, old))
            self.db.execute("UPDATE messages SET folder=? WHERE folder=?", (new, old))
            self.db.commit()

    def forget_folder(self, name):
        with self.lock:
            for q in ("DELETE FROM folders WHERE imap_name=?",
                      "DELETE FROM folder_meta WHERE imap_name=?",
                      "DELETE FROM messages WHERE folder=?"):
                self.db.execute(q, (name,))
            self.db.commit()

    # ---------- messages ----------
    def refresh(self, folder, msgs):
        """Add unseen messages (msgs = Zoho view dicts). Returns count added."""
        added = 0
        with self.lock:
            meta = self.db.execute(
                "SELECT next_uid FROM folder_meta WHERE imap_name=?", (folder,)).fetchone()
            if meta is None:                       # folder known but not registered
                self.db.execute("INSERT OR IGNORE INTO folder_meta VALUES(?,1)", (folder,))
                meta = self.db.execute(
                    "SELECT next_uid FROM folder_meta WHERE imap_name=?", (folder,)).fetchone()
            next_uid = meta[0] if meta else 1
            changed = 0
            for m in msgs:
                zmid = str(m.get("messageId") or m.get("id") or "")
                if not zmid:
                    continue
                row = self.db.execute(
                    "SELECT flags, fetched FROM messages WHERE folder=? AND zmid=?",
                    (folder, zmid)).fetchone()
                epoch = self._epoch(m)
                try:                      # a non-numeric size must not kill the batch
                    size = int(float(m.get("size") or m.get("mailSize") or 0))
                except (TypeError, ValueError):
                    size = 0
                flags = flags_from_summary(m)
                if row is not None:
                    # keep the mirror in step with what happened in webmail
                    merged = self._sync_flags(row[0], flags, row[1])
                    if merged != parse_flags(row[0]):
                        self.db.execute(
                            "UPDATE messages SET flags=?, date=?, size=? WHERE folder=? AND zmid=?",
                            (" ".join(sorted(merged)), epoch, size, folder, zmid))
                        changed += 1
                    continue
                self.db.execute(
                    "INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (folder, zmid, next_uid, " ".join(sorted(flags)), epoch, size,
                     str(m.get("subject") or ""), self._addr(m, "from"),
                     self._addr(m, "to"),
                     1 if "\\Answered" in flags else 0,
                     1 if "$Forwarded" in flags else 0,
                     1 if folder.upper() != "INBOX" else 0,
                     time.time()))
                self.db.execute("UPDATE folder_meta SET next_uid=? WHERE imap_name=?",
                                (next_uid + 1, folder))
                next_uid += 1
                added += 1
            self.db.commit()
        return added, changed

    @staticmethod
    def _sync_flags(local_flags, upstream, fetched):
        """Merge upstream read/flag state into the local set and return it.

        Never un-reads mail the user has already opened in the mail client,
        because the API can lag behind our own markAsRead push.
        """
        local = parse_flags(local_flags)
        new = set(local)
        if "\\Seen" in upstream:
            new.add("\\Seen")                      # read upstream -> read locally
        elif "\\Seen" in local and not fetched:
            new.discard("\\Seen")                   # still unread upstream, we never fetched it
        if "\\Flagged" in upstream:
            new.add("\\Flagged")
        else:
            new.discard("\\Flagged")                # unflagged upstream is authoritative
        for f in ("\\Answered", "$Forwarded"):
            if f in upstream:
                new.add(f)
        return new

    @staticmethod
    def _epoch(m):
        for key in ("receivedTime", "sentDateInGMT", "dateReceived", "date", "sentDate"):
            v = m.get(key)
            if v is None:
                continue
            try:
                iv = int(float(v))
                return iv / 1000.0 if iv > 10 ** 11 else float(iv)
            except (TypeError, ValueError):
                try:
                    return email.utils.parsedate_to_datetime(str(v)).timestamp()
                except Exception:
                    pass
        return time.time()

    @staticmethod
    def _addr(m, key):
        v = m.get(key) or m.get(key + "Address") or m.get(key + "Addr") or ""
        if isinstance(v, list):
            parts = []
            for e in v:
                if isinstance(e, dict):
                    parts.append(e.get("name", "") and "%s <%s>" % (e["name"], e.get("email", ""))
                                 or e.get("email", ""))
                else:
                    parts.append(str(e))
            v = ", ".join(p for p in parts if p)
        return str(v)

    def messages(self, folder):
        with self.lock:
            return self.db.execute(
                "SELECT zmid, uid, flags, \"date\", size, subject, \"from\", \"to\", "
                "is_answered, is_forwarded, fetched FROM messages WHERE folder=? ORDER BY uid",
                (folder,)).fetchall()

    def get(self, folder, uid):
        with self.lock:
            return self.db.execute(
                "SELECT zmid, uid, flags, \"date\", size, subject, \"from\", \"to\", "
                "is_answered, is_forwarded, fetched FROM messages WHERE folder=? AND uid=?",
                (folder, uid)).fetchone()

    def set_flags(self, folder, uid, flags):
        with self.lock:
            self.db.execute("UPDATE messages SET flags=? WHERE folder=? AND uid=?",
                            (" ".join(sorted(flags & _FLAGS)), folder, uid))
            self.db.commit()

    def add_fetched(self, folder, uid):
        with self.lock:
            self.db.execute("UPDATE messages SET fetched=1 WHERE folder=? AND uid=?", (folder, uid))
            self.db.commit()

    def bump_recent(self, folder, uids):
        with self.lock:
            for uid in uids:
                self.db.execute("UPDATE messages SET added=? WHERE folder=? AND uid=?",
                                (time.time(), folder, uid))
            self.db.commit()

    def deleted_rows(self, folder):
        with self.lock:
            return self.db.execute(
                "SELECT zmid FROM messages WHERE folder=? AND flags LIKE '%\\Deleted%'",
                (folder,)).fetchall()

    def find_by_sender(self, sender, epoch, window_days=400, limit=12):
        """Rows from this sender near this date, closest first, with subject.

        The subject comes back so the caller can compare it after normalising:
        Zoho stores it HTML-escaped ("Don&#39;t") while a client appends the
        decoded character ("Don't"), so no SQL equality on subject can ever
        match.
        """
        lo = int(epoch) - window_days * 86400
        hi = int(epoch) + window_days * 86400
        with self.lock:
            return self.db.execute(
                "SELECT zmid, folder, date, subject FROM messages "
                "WHERE lower([from]) LIKE '%'||?||'%' AND date BETWEEN ? AND ? "
                "ORDER BY ABS(date - ?) LIMIT ?",
                (sender, lo, hi, int(epoch), int(limit))).fetchall()

    def find_by_subject_sender(self, subject, sender, epoch, window_days=30,
                               limit=5):
        """Rows with this decoded subject, this sender, near this date.

        Outlook appends an RFC 2047-ENCODED subject ("=?UTF-8?B?...?=") while
        the mirror stores Zoho's decoded text, so subject alone never matched;
        the caller decodes first. Date-bounded and sender-checked so a unique
        hit is very likely the same message even when the Message-IDs disagree.
        """
        lo = int(epoch) - window_days * 86400
        hi = int(epoch) + window_days * 86400
        with self.lock:
            return self.db.execute(
                "SELECT zmid, folder, date FROM messages WHERE subject=? "
                "AND lower([from]) LIKE '%'||?||'%' AND date BETWEEN ? AND ? "
                "ORDER BY ABS(date - ?) LIMIT ?",
                (subject, sender, lo, hi, int(epoch), int(limit))).fetchall()

    def find_by_subject(self, subject, limit=8):
        """Mirror rows with this exact subject, any folder. Diagnostic and a
        fallback matcher: the appended message's subject is the one field both
        sides agree on, unlike the sender's display name or the date."""
        with self.lock:
            return self.db.execute(
                "SELECT zmid, folder, date FROM messages WHERE subject=? LIMIT ?",
                (subject, int(limit))).fetchall()

    def find_candidates(self, sender, epoch, window_days=400, limit=6):
        """Mirror rows from this sender near this date, closest first.

        Used to turn an APPEND into a MOVE: the client appends a copy of a
        message that already exists, and moving the original preserves its
        identity, headers and attachments — which Zoho's API cannot recreate,
        since it will not accept a client Message-ID. Matching on sender plus a
        date window rather than on the subject because the mirrored subject is
        Zoho's own field and may be HTML-encoded, while the appended message
        carries the decoded header. The window is wide (a year) because the
        Message-ID check decides the match; a narrow one silently excluded
        months-old mail and every refusal looked like "no candidate".
        """
        lo = int(epoch) - window_days * 86400
        hi = int(epoch) + window_days * 86400
        with self.lock:
            return self.db.execute(
                "SELECT zmid, folder, date FROM messages "
                "WHERE lower([from]) LIKE '%'||?||'%' AND date BETWEEN ? AND ? "
                "ORDER BY ABS(date - ?) LIMIT ?",
                (sender, lo, hi, int(epoch), int(limit))).fetchall()

    def purge(self, folder, zmids):
        with self.lock:
            self.db.executemany("DELETE FROM messages WHERE folder=? AND zmid=?",
                                [(folder, z) for (z,) in zmids])
            self.db.commit()

    def next_uid(self, folder):
        with self.lock:
            r = self.db.execute("SELECT next_uid FROM folder_meta WHERE imap_name=?",
                                (folder,)).fetchone()
            return r[0] if r else 1

    def message_count(self, folder):
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM messages WHERE folder=?",
                                   (folder,)).fetchone()[0]

    def recent_count(self, folder, since):
        with self.lock:
            return self.db.execute(
                "SELECT COUNT(*) FROM messages WHERE folder=? AND added>?", (folder, since)
            ).fetchone()[0]

    # ---------- body cache ----------
    def cache_get(self, zmid):
        with self.lock:
            r = self.db.execute("SELECT bytes FROM body_cache WHERE zmid=?", (zmid,)).fetchone()
            return bytes(r[0]) if r else None

    def cache_put(self, zmid, blob):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO body_cache VALUES(?,?,?)",
                            (zmid, sqlite3.Binary(blob), time.time()))
            self.db.execute(
                "DELETE FROM body_cache WHERE zmid NOT IN "
                "(SELECT zmid FROM body_cache ORDER BY mtime DESC LIMIT 3000)")
            self.db.commit()

    def envelope(self, row, blob):
        """row: (zmid,uid,flags,date,size,subject,from,to,...)"""
        if blob:
            try:
                return envelope_from_raw(blob)
            except Exception:
                pass
        subject, frm, to = row[5], row[6], row[7]
        # no body cached yet: the summary row has no Date header, so format its time
        date = email.utils.formatdate(row[3] or time.time(), localtime=True)
        a = _addr_list(frm)
        return "(%s %s %s %s %s %s NIL NIL NIL NIL)" % (
            _imap_str(date), _imap_str(subject), a, a, a, _addr_list(to))
