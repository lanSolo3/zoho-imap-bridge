"""Minimal IMAP4rev1 server backed by the Zoho Mail REST API.

Threaded (blocking) implementation — good enough for a handful of
localhost client connections, and lets API calls stay synchronous.
"""
import io
import base64
import os
import re
import socket
import socketserver
import sqlite3
import ssl
import threading
import time
from email import policy
from email.parser import BytesParser

from zoho_bridge import store as st
from zoho_bridge.api import ZohoError
from zoho_bridge.localcert import make_ssl_context
from zoho_bridge.smtp_server import _attachments, _best_body
from zoho_bridge.store import internaldate, parse_flags
from email import message_from_bytes
from email.utils import parseaddr, parsedate_to_datetime
from email.header import decode_header

SPECIALS = {"INBOX": "", "SENT": "\\Sent", "DRAFTS": "\\Drafts",
            "TRASH": "\\Trash", "JUNK": "\\Junk", "SPAM": "\\Junk",
            "ARCHIVE": "\\All", "ARCHIVES": "\\All"}
_ATTR_BY_UP = {v: k for k, v in SPECIALS.items() if v}


def _under_trash(imap_name):
    """True when a mailbox path sits inside the special-use Trash.

    Some providers keep a record of folders deleted into the Trash by
    parenting them *under* it - Zoho names such remnants "Trash/<x>". IMAP
    has no folders-within-the-Trash, and listing the remnants makes clients
    treat them as real mailboxes and breed lookalikes ("Friends 1"). The test
    is by ROLE - the Trash special-use flag looked up in SPECIALS - so it
    holds for any mailbox, not a hardcoded name or id. Every ancestor of the
    path is checked, so a remnant nested below the first level is caught too;
    only the bare top-level name maps to the Trash flag, so a folder merely
    *named* "Trash" under, say, Archive is left alone.
    """
    anc = imap_name
    while "/" in anc:
        anc = anc.rsplit("/", 1)[0]
        if SPECIALS.get(anc.upper(), None) == "\\Trash":
            return True
    return False


# Date-proximity guards for turning a subject+sender match into a move when
# several messages share both. The client appends the original Date, so the
# same message is near-zero off; _MOVE_MAX_DATE_GAP rejects a nearest candidate
# that is implausibly far (a coincidental subject+sender clash), and
# _MOVE_MIN_MARGIN requires the nearest to be clearly nearer than the runner-up
# so a genuine duplicate still refuses instead of moving one at random.
_MOVE_MAX_DATE_GAP = 48 * 3600
_MOVE_MIN_MARGIN = 6 * 3600


def _pick_by_date(cands, epoch, max_gap=_MOVE_MAX_DATE_GAP,
                  min_margin=_MOVE_MIN_MARGIN):
    """Choose which candidate to move by date proximity, or None to refuse.

    cands is a sequence of (zmid, folder, date) with date as a unix epoch;
    epoch is the appended message's Date as a unix epoch. Returns the winning
    candidate tuple when the nearest is plausibly the same message and
    unambiguously the closest, else None. Pure and side-effect free so the
    decision can be unit-tested apart from the server.
    """
    if not cands:
        return None
    ranked = sorted(cands, key=lambda c: abs(c[2] - epoch))
    best = ranked[0]
    best_gap = abs(best[2] - epoch)
    if best_gap > max_gap:
        return None                    # nearest is implausibly the same mail
    if len(ranked) > 1:
        runner_gap = abs(ranked[1][2] - epoch)
        if runner_gap - best_gap < min_margin:
            return None                # a tie / near-tie: too close to call
    return best


def _clean(s):
    """IMAP quoted strings must not contain raw control characters: a folded
    header value put a bare LF inside an ENVELOPE line and split the response,
    which desynchronised the client mid-stream."""
    if not s:
        return ""
    return "".join(" " if (ord(c) < 32 or ord(c) == 127) else c for c in str(s))


def q(s):
    return '"' + _clean(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


def unq(s):
    s = (s or "").strip()
    if s.startswith("{") and s.endswith("}"):
        return s[1:-1]
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        out, esc = [], False
        for ch in s[1:-1]:
            if esc:
                out.append(ch); esc = False
            elif ch == "\\":
                esc = True
            else:
                out.append(ch)
        return "".join(out)
    return s


def mbox_token(name):
    """Bare atom when the name allows it, quoted otherwise."""
    if name and re.match(r"^[A-Za-z0-9._-]+$", name):
        return name
    return q(name)


def split_fetch_items(tail):
    """Split a FETCH item list, keeping parenthesised groups attached."""
    tail = (tail or "").strip()
    if tail.startswith("(") and tail.endswith(")"):
        tail = tail[1:-1]
    out, buf, depth, inq = [], [], 0, False
    for ch in tail:
        if ch == '"':
            inq = not inq
            buf.append(ch)
        elif not inq and ch in "([":        # a section spec may itself contain
            depth += 1                      # a parenthesised field list, and
            buf.append(ch)                  # whitespace must not split items
        elif not inq and ch in ")]":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif not inq and ch.isspace() and depth == 0:
            if buf:
                out.append("".join(buf))
                buf = []
        else:
            buf.append(ch)
    if buf:
        out.append("".join(buf))
    return out


def _crlf(blob):
    """Message text on the wire uses CRLF line endings (RFC 3501 / RFC 5322);
    Zoho bodies are cached with bare LF."""
    return re.sub(rb"\r?\n", b"\r\n", blob)


def fetch_label(item_upper):
    """Name a FETCH data item the way it must appear in the *response*.

    RFC 3501 7.4.2: the reply to BODY.PEEK[...] is labelled BODY[...], and a
    partial <offset.size> is echoed as <offset> only. Clients match on that
    name, so echoing the request ("BODY.PEEK[]<0.1024>") made them discard
    every header and body: folders and counts synced, but no mail appeared.
    """
    label = re.sub(r"^BODY\.PEEK\[", "BODY[", item_upper)
    return re.sub(r"<(\d+)(?:\.\d*)?>$", r"<\1>", label)


def _norm_subject(value):
    """Compare-ready subject: RFC 2047-decoded, HTML-unescaped, whitespace
    folded, Unicode-normalised.

    Zoho stores "Don&#39;t" where a client appends "Don't", and emoji arrive
    with or without their U+FE0F variation selector depending on which side
    produced the string — so plain equality misses messages that are plainly the
    same. NFKC folds the compatibility forms and the selector is dropped; both
    are safe for a comparison key that is never displayed.
    """
    import html
    import unicodedata
    text = html.unescape(_decode_header(value))
    text = unicodedata.normalize("NFKC", text)
    text = text.replace("\ufe0f", "").replace("\ufe0f", "")
    return " ".join(text.split())


def _decode_header(value):
    """RFC 2047-decode a header value and collapse its folding whitespace.

    Outlook appends subjects like "=?UTF-8?B?TmFnaWIs...?="; the mirror stores
    Zoho's decoded text, so comparing the raw header never matched.
    """
    if not value:
        return ""
    try:
        parts = decode_header(str(value))
    except Exception:
        return " ".join(str(value).split())
    out = []
    for text, enc in parts:
        if isinstance(text, bytes):
            try:
                text = text.decode(enc or "utf-8", "replace")
            except (LookupError, UnicodeDecodeError):
                text = text.decode("utf-8", "replace")
        out.append(text)
    return " ".join("".join(out).split())


class SearchError(Exception):
    """An unparseable or unsupported SEARCH key.

    RFC 3501 6.4.4 allows the server to answer BAD for a search string it
    cannot parse. Fabricating an answer is worse than refusing: the unknown-key
    fallback in parse_search used to search the key's own NAME as a substring
    of the subject, so `UID SEARCH UID 323` became "subject contains uid AND
    323" and confidently returned the wrong messages.
    """


def parse_seq(spec, count):
    out = set()
    for part in (spec or "").split(","):
        m = re.match(r"^(\d+|\*)(?::(\d+|\*))?$", part.strip())
        if not m:
            continue
        a = count if m.group(1) == "*" else int(m.group(1))
        if m.group(2) is None:
            out.update([a])
        else:
            b = count if m.group(2) == "*" else int(m.group(2))
            lo, hi = min(a, b), max(a, b)
            out.update(range(max(1, lo), min(count, hi) + 1))
    return sorted(x for x in out if 1 <= x <= count)


class Session:
    def __init__(self, srv, sock, addr):
        self.srv = srv
        self.raw = sock
        self.sock = sock
        self.addr = addr
        self.authed = False
        self.mbox = None          # imap name or None
        self.examine = False      # EXAMINE selects are read-only (no \Seen, no expunge)
        self.select_time = 0.0
        self.select_count = 0
        self.select_recent = 0
        self.wlock = threading.Lock()
        self.written = 0            # bytes written for the command in flight
        self.rec = None             # verbatim session recorder (diagnostics)
        self.rec_id = None
        if getattr(srv, "record_session", False):
            path = srv.cfg.get("local", "record_file") or os.path.expanduser(
                "~/.zoho-bridge/imap-session.log")
            self.rec_id = "%s-%d" % (time.strftime("%H%M%S"),
                                     threading.get_ident() % 100000)
            try:
                self.rec = open(path, "ab", buffering=0)
                self.rec.write(("\n=== session %s from %s at %s ===\n"
                                % (self.rec_id, self.addr[0],
                                   time.strftime("%Y-%m-%d %H:%M:%S"))).encode())
            except OSError:
                self.rec = None
        self.literal = None
        self.inbuf = b""            # received but not yet consumed (pipelining)
        self.stop = threading.Event()

    def record(self, direction, payload):
        """Append one verbatim conversation line; huge literals get summarised
        so the file stays readable while exact sizes are preserved."""
        if not self.rec:
            return
        try:
            text = payload if isinstance(payload, str) else payload.decode("utf-8", "replace")
            if len(text) > 6000:
                text = "%s…<TRUNCATED %d bytes>…%s" % (text[:3000], len(text), text[-500:])
            self.rec.write(("%s %s\n" % (direction, text.replace("\r", "\\r")
                                              .replace("\n", "\\n"))).encode())
        except Exception:
            pass

    # ---------- io ----------
    def write(self, data):
        if isinstance(data, str):
            data = data.encode("utf-8", "replace")
        with self.wlock:
            self.written += len(data)
            self.record("S:", data)
            try:
                self.sock.sendall(data)
            except OSError:
                self.stop.set()

    def read_line(self):
        """One CRLF-terminated line. Whatever follows it stays in self.inbuf.

        Clients pipeline: several commands can arrive in one recv(). Returning
        everything received as a single "line" ran the first command with a
        corrupted argument and silently dropped the rest.
        """
        while not self.stop.is_set():
            line, sep, rest = self.inbuf.partition(b"\r\n")
            if sep:
                self.inbuf = rest
                return line.decode("utf-8", "replace")
            if len(self.inbuf) > (1 << 20):  # 1 MiB: a client streaming bytes with no
                self.stop.set()              # CRLF must not grow this without bound
                return None
            try:
                b = self.sock.recv(65536)
            except (ssl.SSLError, OSError):
                return None
            if not b:
                return None
            self.inbuf += b

    def read_n(self, n):
        buf, self.inbuf = self.inbuf[:n], self.inbuf[n:]
        while len(buf) < n and not self.stop.is_set():
            try:
                b = self.sock.recv(min(65536, n - len(buf)))
            except OSError:
                return None
            if not b:
                return None
            buf += b
        return buf

    def read_cmd(self, line, verb=""):
        """A trailing {N} means N bytes of literal follow.

        Only APPEND takes literals: testing for `{N}` at the end of *any*
        argument made a search term ending in "{5}" (or a password ending in
        digits) swallow the next command and desynchronise the connection.
        """
        self.literal = None
        if (verb or "").upper() != "APPEND":
            return line
        m = re.search(r"\{(\d+)\}$", line) if line.endswith("}") else None
        if m:
            n = int(m.group(1))
            self.write("+ Ready for %d literal bytes\r\n" % n)
            blob = self.read_n(n)
            if blob is None:
                return None
            self.literal = blob
        return line

    # ---------- mailbox helpers ----------
    def sync_folders(self, force=False):
        # LIST/SELECT/STATUS all trigger this and it is a network call to Zoho;
        # cache the answer briefly so a client's folder sweep stays cheap.
        if not force and time.time() - getattr(self.srv, "_folders_synced_at", 0) < 30:
            return
        self.srv._folders_synced_at = time.time()
        try:
            upstream = self.srv.client.folders()
            # drop tombstones older than a minute; Zoho's deletion has surely
            # propagated by then
            cutoff = time.time() - 60
            for nm in [k for k, t in list(self.srv._tombstones.items()) if t < cutoff]:
                self.srv._tombstones.pop(nm, None)
        except (ZohoError, OSError) as e:
            self.srv.log("folder sync failed: %s" % e)
            return
        names = set()
        for f in upstream:
            _nm = str(f.get("folderName") or f.get("displayName") or "")
            if _nm and _nm in self.srv._tombstones:
                continue      # deleted locally moments ago — do not resurrect
            fid = str(f.get("folderId") or f.get("id") or "")
            name = str(f.get("folderName") or f.get("name") or "").strip()
            if not fid or not name:
                continue
            up = name.upper()
            imap = "INBOX" if up == "INBOX" else name
            parent = ""
            if "/" in imap:
                parent = imap.rsplit("/", 1)[0]
            special = SPECIALS.get(up, "")
            if up == "INBOX":
                special = ""
            # Providers keep folders that were deleted into the Trash as
            # folders *parented inside it* — Zoho names them "Trash/<x>" and
            # parents them under the Trash. IMAP has no folders-within-the-
            # Trash; listing the remnants makes clients treat them as real
            # mailboxes and breed lookalikes ("Friends 1"). Hide anything
            # whose parent carries the \Trash special-use flag — decided by
            # role via SPECIALS, so it holds for any mailbox, not a hardcoded
            # name or id. Every ancestor is checked, so a remnant nested below
            # the first level is caught too; only the bare top-level name maps
            # to \Trash, so "Archive/Trash/Notes" is unaffected.
            if _under_trash(imap):
                continue
            self.srv.store.upsert_folder(imap, fid, special, parent)
            names.add(imap)
        for name, _z, _s, _p in self.srv.store.folders():
            if name != "INBOX" and name not in names:
                self.srv.store.forget_folder(name)

    def mailbox(self, name):
        for ent in self.srv.store.folders():
            if ent[0].upper() == name.upper():
                return ent[0]
        return None

    def refresh_mbox(self, full=False):
        fid = self.srv.store.folder_zoho_id(self.mbox)
        if not fid:
            return 0
        return self.srv.reconcile(self.mbox, fid, session=self, full=full)

    def body(self, zmid):
        blob = self.srv.store.cache_get(zmid)
        if blob is not None:
            return _crlf(blob)
        try:
            blob = self.srv.client.original_message(zmid)
        except (ZohoError, OSError) as e:
            self.srv.log("originalmessage %s failed: %s" % (zmid, e))
            return None
        self.srv.store.cache_put(zmid, blob)
        return _crlf(blob)

    def push_seen(self, zmid, seen):
        try:
            if seen:
                self.srv.client.mark_read([zmid])
            else:
                self.srv.client.mark_unread([zmid])
        except (ZohoError, OSError) as e:
            self.srv.log("mark read/unread %s failed: %s" % (zmid, e))

    def push_flag(self, zmid, flagged):
        try:
            fid = self.srv.store.folder_zoho_id(self.mbox) if self.mbox else None
            self.srv.client.set_flag([zmid], "important" if flagged else "flag_not_set", fid)
        except (ZohoError, OSError) as e:
            self.srv.log("setFlag %s failed: %s" % (zmid, e))


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        srv = self.server
        sess = Session(srv, self.request, self.client_address[:2])
        if getattr(srv, "implicit_tls", False):
            # implicit TLS (IMAPS): handshake before any protocol text, which
            # is what Outlook for Mac's "Use SSL to connect" expects.
            try:
                sess.sock = sess.raw = make_ssl_context(srv.cfg).wrap_socket(
                    self.request, server_side=True)
            except (ssl.SSLError, OSError) as e:
                srv.log("IMAPS handshake failed: %s" % e)
                return
        srv.sessions.add(sess)
        try:
            caps = ["IMAP4rev1"]
            if not getattr(srv, "implicit_tls", False):
                caps.append("STARTTLS")     # already secure on an IMAPS port
            caps += ["LOGO", "IDLE", "UNSELECT", "AUTH=" + "PLAIN"]
            sess.write("* OK [CAPABILITY %s] zoho-bridge ready\r\n" % " ".join(caps))
            while not sess.stop.is_set():
                line = sess.read_line()
                if line is None:
                    break
                line = line.strip()
                if not line:
                    continue
                words = line.split(None, 2)
                peek_verb = words[1] if len(words) > 1 else ""
                if getattr(srv, "record_session", False):
                    sess.record("C:", line if peek_verb.upper() not in
                                ("LOGIN", "AUTHENTICATE") else
                                "%s <redacted>" % peek_verb)
                if peek_verb.upper() == "DONE":
                    # RFC 2177: DONE is not a tagged command — it ends IDLE. If it
                    # reaches the dispatcher the IDLE has already finished (or the
                    # bytes were absorbed by the buffered reader), so ignore it
                    # instead of answering "BAD unknown command", which strict
                    # clients log as a protocol error and can abort the session.
                    sess.stop.set()
                    continue
                t_cmd = time.time()
                sess.written = 0
                line = sess.read_cmd(line, peek_verb)
                if line is None:
                    break
                tag, cmd, rest = self.split(line)
                if tag.startswith("+"):
                    continue
                fn = getattr(self, "cmd_" + cmd.lower().replace("-", "_"), None)
                try:
                    if fn is None:
                        sess.write("%s BAD unknown command %s\r\n" % (tag, cmd))
                    elif cmd.upper() in ("LOGIN", "AUTHENTICATE", "CAPABILITY",
                                         "STARTTLS", "LOGOUT"):
                        fn(sess, tag, rest)
                    elif not sess.authed:
                        sess.write("%s NO not authenticated\r\n" % tag)
                    else:
                        fn(sess, tag, rest)
                    if srv.log_commands:
                        # never log credentials
                        shown = rest if cmd.upper() not in ("LOGIN", "AUTHENTICATE") else "<redacted>"
                        srv.log("imap %s %s %s -> %.2fs %dB"
                                % (self.client_address[0], cmd, shown[:70],
                                   time.time() - t_cmd, sess.written))
                    if cmd.upper() == "LOGOUT":
                        break
                except Exception as e:  # never kill the connection on one bad command
                    import traceback
                    traceback.print_exc()
                    srv.log("error in %s: %r" % (cmd, e))
                    sess.write("%s BAD internal error\r\n" % tag)
        finally:
            srv.sessions.discard(sess)
            try:
                sess.sock.close()
            except OSError:
                pass

    @staticmethod
    def split(line):
        parts = line.split(None, 2)
        tag = parts[0]
        cmd = parts[1] if len(parts) > 1 else ""
        rest = parts[2] if len(parts) > 2 else ""
        return tag, cmd, rest

    # ---------- any state ----------
    def cmd_capability(self, s, tag, rest):
        caps = ["IMAP4rev1"]
        if isinstance(s.sock, ssl.SSLSocket):
            caps += ["IDLE", "UNSELECT", "MOVE", "LOGO"]
        else:
            caps += ["STARTTLS", "LOGO"]
        if not s.authed:
            caps.append("AUTH=" + "PLAIN")
        s.write("* CAPABILITY %s\r\n%s OK CAPABILITY done\r\n" % (" ".join(caps), tag))

    def cmd_authenticate(self, s, tag, rest):
        """Only PLAIN is supported; password check mirrors LOGIN."""
        mech = (rest.split()[0].upper() if rest.split() else "")
        if mech != "PLAIN":
            s.write("%s NO only AUTH=" + "PLAIN" +
                    " is supported\r\n" % tag)
            return
        parts = rest.split(None, 1)
        blob = None
        if len(parts) > 1 and parts[1].strip() != "=":
            blob = base64.b64decode(parts[1].strip())
        else:
            s.write("+ \r\n")
            line = s.read_line()
            if line is None:
                s.stop.set()
                return
            if line.strip() != "=":
                try:
                    blob = base64.b64decode(line.strip())
                except Exception:
                    blob = None
        try:
            chunks = (blob or b"").split(b"\x00")
            user, pw = (chunks[-2].decode(), chunks[-1].decode())
        except Exception:
            s.write("%s NO malformed PLAIN response\r\n" % tag)
            return
        want = s.srv.cfg.get("local", "password")
        if want and pw != want:
            s.write("%s NO invalid credentials\r\n" % tag)
            return
        s.authed = True
        s.sync_folders()
        s.write("%s OK AUTHENTICATE completed\r\n" % tag)

    def cmd_id(self, s, tag, rest):
        s.write('* ID ("name" "zoho-bridge" "version" "0.1")\r\n'
                "%s OK ID completed\r\n" % tag)

    def cmd_unselect(self, s, tag, rest):
        s.mbox = None
        s.write("%s OK UNSELECT completed\r\n" % tag)

    def cmd_check(self, s, tag, rest):
        s.write("%s OK CHECK completed\r\n" % tag)

    def cmd_compress(self, s, tag, rest):
        s.write("%s NO compression not supported here\r\n" % tag)

    @staticmethod
    def _unsupported(name):
        def fn(_self, sess, tag, rest):     # stored as a class attribute -> bound
            sess.write("%s NO %s not supported by this bridge\r\n" % (tag, name))
        return fn

    def cmd_logout(self, s, tag, rest):
        s.write("* BYE zoho-bridge signing off\r\n")
        s.write("%s OK LOGOUT completed\r\n" % tag)

    def cmd_starttls(self, s, tag, rest):
        if isinstance(s.sock, ssl.SSLSocket):
            s.write("%s BAD already secure\r\n" % tag)
            return
        s.inbuf = b""        # never carry plaintext commands into the TLS session
        s.write("%s OK begin TLS\r\n" % tag)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        key, crt = s.srv.cfg.cert_paths()
        ctx.load_cert_chain(crt, key)
        try:
            s.sock = ctx.wrap_socket(s.raw, server_side=True)
        except ssl.SSLError as e:
            s.srv.log("TLS handshake failed: %s" % e)
            s.stop.set()

    # ---------- authenticated ----------
    def cmd_login(self, s, tag, rest):
        user, _, pw = rest.partition(" ")
        want = s.srv.cfg.get("local", "password")
        if want and unq(pw) != want:
            s.write("%s NO invalid credentials\r\n" % tag)
            return
        s.authed = True
        s.sync_folders()
        s.write("%s OK LOGIN completed\r\n" % tag)

    def cmd_namespace(self, s, tag, rest):
        s.write('* NAMESPACE (("" "/")) NIL NIL\r\n%s OK NAMESPACE done\r\n' % tag)

    def cmd_enable(self, s, tag, rest):
        # nothing to enable; RFC 2177 answers with the tagged OK only — a stray
        # "* ENABLE" untagged line confuses strict clients
        s.write("%s OK ENABLE completed\r\n" % tag)

    def cmd_list(self, s, tag, rest, label="LIST"):
        ref, pat = self.two_strings(rest)
        if pat == "" and label == "LIST":
            # RFC 3501 6.3.8: an empty pattern only asks for the delimiter
            s.write('* LIST (\\Noselect) "/" ""\r\n%s OK LIST completed\r\n' % tag)
            return
        # "*" matches anything, "%" anything within one hierarchy level
        regex = re.compile("^" + "".join(
            ".*" if c == "*" else "[^/]*" if c == "%" else re.escape(c)
            for c in ref + pat) + "$", re.I) if ref + pat != "*" else None
        s.sync_folders()
        out = []
        for name, _z, special, _p in s.srv.store.folders():
            if regex and not regex.match(name):
                continue
            # Conventional LIST response: flags, delimiter, mailbox name.
            # The old "* LIST (/) \"INBOX\"" merged the delimiter into the
            # flags position and carried no \HasNoChildren, which is not a form
            # any mainstream server emits — Outlook listed our folders and then
            # never selected one.
            flags = "\\HasNoChildren" + (" " + special if special else "")
            out.append("* %s (%s) \"/\" %s\r\n" % (label, flags, mbox_token(name)))
        s.write("".join(out))
        s.write("%s OK %s completed\r\n" % (tag, label))

    def cmd_lsub(self, s, tag, rest):
        # untagged responses must carry the command's own name
        self.cmd_list(s, tag, rest, label="LSUB")

    def cmd_listextended(self, s, tag, rest):
        self.cmd_list(s, tag, rest, label="LIST-EXTENDED")

    def cmd_status(self, s, tag, rest):
        name, items = self.mbox_and_paren(rest)
        mname = s.mailbox(name)
        if not mname:
            s.write("%s NO no such mailbox\r\n" % tag)
            return
        # Clients ask for STATUS precisely to learn folder counts, but a folder
        # nobody has SELECTed has no rows yet — mirror it first (the throttle in
        # reconcile keeps this from hammering the API). No untagged output leaks
        # because the session has no mailbox selected here.
        fid = s.srv.store.folder_zoho_id(mname)
        if fid and not s.srv.store.message_count(mname):
            # First sight of this folder: mirror it so the counts are real.
            # Already-mirrored folders are left alone — new mail arrives through
            # the IDLE/NOOP poll, and re-paging every folder on each Outlook
            # launch is what made the first sync look frozen.
            try:
                s.srv.reconcile(mname, fid, session=s, full=True)
            except Exception:
                pass
        msgs = s.srv.store.messages(mname)
        vals = []
        for it in items:
            it = it.upper()
            if it == "MESSAGES":
                vals.append("MESSAGES %d" % len(msgs))
            elif it == "UIDNEXT":
                vals.append("UIDNEXT %d" % s.srv.store.next_uid(mname))
            elif it == "UIDVALIDITY":
                vals.append("UIDVALIDITY %d" % s.srv.store.folder_validity(mname))
            elif it == "UNSEEN":
                vals.append("UNSEEN %d" % sum(1 for m in msgs if "\\Seen" not in m[2]))
            elif it == "RECENT":
                vals.append("RECENT %d" % len(msgs))
        s.write("* STATUS %s (%s)\r\n%s OK STATUS done\r\n" % (q(mname), " ".join(vals), tag))

    def cmd_select(self, s, tag, rest, examine=False):
        name = self.first_name(rest)
        mname = s.mailbox(name)
        if not mname:
            s.sync_folders()
            mname = s.mailbox(name)
        if not mname:
            s.write("%s NO mailbox not found\r\n" % tag)
            return
        s.mbox = mname
        s.examine = bool(examine)
        if not s.srv.store.message_count(mname):
            # first ever look at this folder: mirror it now, or the client sees
            # an empty mailbox and gives up
            s.refresh_mbox(full=True)
        else:
            # answer now, sync later — and the background pass must be a
            # COMPLETE one, or vanished rows are never pruned
            s.srv.refresh_async(mname, full=True)
        s.select_time = time.time()
        msgs = s.srv.store.messages(mname)
        s.select_count = len(msgs)
        s.select_recent = len(msgs) if s.select_count else 0
        # Only the standard system flags: a "$"-prefixed keyword belongs to an
        # IMAP extension, and advertising one we neither define nor support is
        # the kind of thing a strict client can reject outright.
        s.write("* FLAGS (\\Answered \\Flagged \\Deleted \\Seen \\Draft)\r\n")
        s.write("* %d EXISTS\r\n* %d RECENT\r\n" % (s.select_count, s.select_recent))
        s.write("* OK [UIDVALIDITY %d] uids valid\r\n"
                % s.srv.store.folder_validity(mname))
        s.write("* OK [UIDNEXT %d] predicts next uid\r\n" % s.srv.store.next_uid(mname))
        s.write("* OK [PERMANENTFLAGS (\\Answered \\Flagged \\Deleted \\Seen \\Draft \\*)] limited\r\n")
        # RFC 3501 7.2.1 requires the mailbox status in the completion; real
        # servers send [READ-WRITE]/[READ-ONLY] and a client that keys off it
        # can otherwise treat the selection as never having been established.
        s.write("%s OK [%s] %s completed\r\n"
                % (tag, "READ-ONLY" if examine else "READ-WRITE",
                   "EXAMINE" if examine else "SELECT"))

    def cmd_examine(self, s, tag, rest):
        self.cmd_select(s, tag, rest, examine=True)

    def cmd_close(self, s, tag, rest):
        if not s.examine:            # CLOSE on an EXAMINE-selected mailbox must not expunge
            self._expunge(s)
        s.mbox = None
        s.examine = False
        s.write("%s OK CLOSE completed\r\n" % tag)

    def cmd_noop(self, s, tag, rest):
        # full=True is throttled internally to one complete pass per
        # [local] full_pass_seconds; it is what lets a deletion or an upstream
        # move reach this session as EXPUNGE instead of waiting for a re-select
        added = s.refresh_mbox(full=True) if s.mbox else 0
        if added:
            count = s.srv.store.message_count(s.mbox)
            s.write("* %d EXISTS\r\n" % count)
        s.write("%s OK NOOP completed\r\n" % tag)

    def cmd_idle(self, s, tag, rest):
        s.write("+ idling\r\n")
        poll = max(1, int(s.srv.cfg.get("local", "poll_seconds") or 45))

        def drain():
            """Non-blocking read; True once the client has sent DONE.

            DONE can straddle TCP segments, so the bytes are accumulated and
            scanned rather than matched per recv (a split "DON"+"E" used to be
            swallowed and the connection hung until the client gave up).
            """
            import select

            def done():
                # keep anything after DONE: it is the client's next command
                m = re.search(rb"(?:^|\n)DONE\r?\n", s.inbuf, re.I)
                if m:
                    s.inbuf = s.inbuf[m.end():]
                return bool(m)

            if done():
                return True
            try:
                r, _, _ = select.select([s.sock], [], [], 0)
            except (OSError, ValueError):
                return False
            if not r:
                return False
            try:
                chunk = s.sock.recv(65536)
            except OSError:
                return True                     # socket gone == idle is over
            if not chunk:
                return True
            s.inbuf += chunk
            return done()

        try:
            next_poll = 0.0
            while not s.stop.is_set():
                if time.time() >= next_poll:
                    next_poll = time.time() + min(poll, 290)
                    if s.mbox:
                        added = s.refresh_mbox(full=True)
                        if added:
                            count = s.srv.store.message_count(s.mbox)
                            if count > s.select_count:
                                s.select_count = count
                                s.select_recent += added
                                s.write("* %d EXISTS\r\n* %d RECENT\r\n"
                                        % (count, s.select_recent))
                if drain():
                    break
                time.sleep(0.2)
        finally:
            s.write("%s OK IDLE terminated\r\n" % tag)

    # ---------- fetch / store ----------
    @staticmethod
    def _sq(s):
        return '"' + _clean(s).replace("\\", "\\\\").replace('"', '\\"') + '"'

    @classmethod
    def _structure(cls, blob):
        """BODYSTRUCTURE, or the string NIL when the message will not parse.

        One malformed message used to raise out of the parser (a Microsoft-style
        bracketed token in a header, and a Content-Type without a "/" whose
        split()[1] is an IndexError) and take the whole FETCH down with it —
        which is how a single bad message could empty a folder sync.
        """
        try:
            out = cls._structure_inner(blob)
        except Exception:
            return "NIL"
        return out if out else "NIL"

    @classmethod
    def _structure_inner(cls, blob):
        """RFC 3501 7.4.2 BODYSTRUCTURE.

        Non-multipart: type subtype params id description encoding octets
        [lines for text/*] md5 disposition language location. Octets and lines
        count the *encoded* body, i.e. exactly what BODY[n] returns.
        """
        msg = BytesParser(policy=policy.compat32).parsebytes(blob)
        sq = cls._sq

        def nstr(v):
            return sq(v) if v else "NIL"

        def params(part, header):
            pairs = part.get_params(header=header, unquote=True) or []
            out = []
            for k, v in pairs[1:]:          # the first pair is the value itself
                if isinstance(v, tuple):    # RFC 2231 (charset, lang, value)
                    v = v[2]
                out.append("%s %s" % (sq(k), sq(v)))
            return "(%s)" % " ".join(out) if out else "NIL"

        def disposition(part):
            disp = part.get_content_disposition()
            return "(%s %s)" % (sq(disp), params(part, "content-disposition")) \
                if disp else "NIL"

        def node(part):
            if part.get_content_maintype() == "multipart" and part.is_multipart():
                return "(%s %s %s %s NIL NIL)" % (
                    "".join(node(k) for k in part.get_payload()),
                    sq(part.get_content_subtype()),
                    params(part, "content-type"), disposition(part))
            main, _, subtype = part.get_content_type().partition("/")
            raw = cls._raw_payload(part)
            prm = params(part, "content-type")
            if main == "text" and prm == "NIL":
                prm = '("charset" "us-ascii")'
            extra = ""
            if main == "message" and subtype == "rfc822":
                inner = part.get_payload()
                inner = inner[0] if isinstance(inner, list) and inner else None
                if inner is None:
                    subtype = "x-unparsed"
                else:
                    extra = " %s %s %d" % (st.envelope_from_raw(raw), node(inner),
                                           raw.count(b"\n"))
            elif main == "text":
                extra = " %d" % raw.count(b"\n")
            return "(%s %s %s %s %s %s %d%s NIL %s NIL NIL)" % (
                sq(main), sq(subtype), prm, nstr(part.get("Content-ID")),
                nstr(part.get("Content-Description")),
                sq((part.get("Content-Transfer-Encoding") or "7bit").strip()),
                len(raw), extra, disposition(part))
        return node(msg)

    @staticmethod
    def _raw_payload(part):
        """A part's body exactly as transmitted (still base64/quoted-printable)."""
        if part.is_multipart():
            data = part.as_bytes(policy=policy.compat32.clone(linesep="\r\n"))
            head, sep, body = data.partition(b"\r\n\r\n")
            return body
        text = part.get_payload(decode=False) or ""
        return text.encode("utf-8", "surrogateescape")

    @staticmethod
    def _header_bytes(blob, parsed):
        """Header block terminated by a blank line (CRLF normalized)."""
        for sep in (b"\r\n\r\n", b"\n\n"):
            if sep in blob:
                return blob.split(sep, 1)[0] + b"\r\n\r\n"
        return blob

    @staticmethod
    def _text_bytes(blob, parsed):
        for sep in (b"\r\n\r\n", b"\n\n"):
            if sep in blob:
                return blob.split(sep, 1)[1]
        return b""

    def cmd_fetch(self, s, tag, rest, reply_uid=False):
        if s.mbox is None:
            s.write("%s NO no mailbox selected\r\n" % tag)
            return
        seqs, items = self.seq_and_items(rest)
        if seqs is None:
            s.write("%s BAD malformed FETCH\r\n" % tag)
            return
        count = s.srv.store.message_count(s.mbox)
        for n in parse_seq(seqs, count):
            row = s.srv.store.get(s.mbox, self._uid_at(s, n))
            if row is None:
                continue
            zmid, uid, flagstr, date, size, _subj, _frm, _to, _ans, _fw, fetched = row
            flags = parse_flags(flagstr)
            blob = None
            parsed = None
            # Decide what the client actually asked for. Substring tests here used
            # to treat "RFC822.SIZE" as a content request, which meant every
            # Outlook list-sync FETCH silently marked mail as read on Zoho.
            items_u = [it.upper() for it in items]
            content_items = [u for u in items_u
                             if u.startswith("BODY[") or u.startswith("BODY.PEEK[")
                             or u in ("RFC822", "RFC822.TEXT")]
            # RFC 3501 \F: a non-PEEK content request sets \Seen; PEEK never does.
            # BODYSTRUCTURE and ALL carry no message text, so neither may mark
            # the mail as read (it used to, and pushed markAsRead to Zoho).
            non_peek = any(u.startswith("BODY[")
                           or u in ("RFC822", "RFC822.TEXT") for u in content_items)
            meta_items = {"BODYSTRUCTURE", "BODY[STRUCTURE]"}
            need_body = bool(content_items) or any(
                u in meta_items or u.startswith("BODY[HEADER") or u == "RFC822.HEADER"
                for u in items_u)
            if need_body:
                blob = s.body(zmid)
            elif any(u in ("ENVELOPE", "ALL") for u in items_u):
                # Envelopes come from the cached summary row; only reuse a body
                # that is ALREADY cached. Downloading full MIME for every
                # envelope made a 20-message bulk fetch take 33 seconds, which
                # is why a folder sync appeared never to finish.
                blob = s.srv.store.cache_get(zmid)
                if blob:
                    try:
                        parsed = BytesParser(policy=policy.default).parsebytes(blob)
                    except Exception:
                        parsed = None
            auto_seen = bool(content_items) and non_peek and blob \
                and "\\Seen" not in flags and not fetched and not s.examine
            segs = []
            if reply_uid:
                segs.append(("UID %d" % uid))
            for it in items:
                U = it.upper()
                if U == "UID":
                    if not reply_uid:
                        segs.append("UID %d" % uid)
                elif U == "FLAGS":
                    segs.append("FLAGS (%s)" % " ".join(sorted(flags)))
                elif U == "INTERNALDATE":
                    segs.append("INTERNALDATE %s" % q(internaldate(date or time.time())))
                elif U == "RFC822.SIZE":
                    # When the message itself is being returned, the announced
                    # size MUST equal the bytes we send. Zoho's `size` field is
                    # not the RFC822 length (observed: announced 1659 while
                    # sending 7294, and 8020 while sending 16069), and a client
                    # that checks sees a truncated or inflated message and can
                    # drop it — which is what Outlook appeared to be doing.
                    segs.append("RFC822.SIZE %d" % (
                        len(blob) if (blob and content_items) else (size or 0)))
                elif U == "ENVELOPE":
                    segs.append("ENVELOPE %s" % s.srv.store.envelope(row, blob))
                elif U in ("BODY[STRUCTURE]", "BODYSTRUCTURE"):
                    label = "BODY[STRUCTURE]" if U.startswith("BODY[") else "BODYSTRUCTURE"
                    if blob:
                        try:
                            segs.append("%s %s" % (label, self._structure(blob)))
                        except Exception:
                            segs.append("%s NIL" % label)
                    else:
                        segs.append("%s NIL" % label)
                elif U == "ALL":
                    segs.append("FLAGS (%s)" % " ".join(sorted(flags)))
                    segs.append("INTERNALDATE %s" % q(internaldate(date or time.time())))
                    segs.append("RFC822.SIZE %d" % (
                        len(blob) if (blob and content_items) else (size or 0)))
                    segs.append("ENVELOPE %s" % s.srv.store.envelope(row, blob))
                elif U.startswith("BODY") or U in ("RFC822", "RFC822.HEADER", "RFC822.TEXT"):
                    if blob is None:
                        segs.append("%s NIL" % fetch_label(U))
                        continue
                    sec, _peek = self.section_of(U)
                    SU = sec.upper()
                    if U == "RFC822" or U in ("BODY[]", "BODY.PEEK[]"):
                        data, label = blob, U
                    elif SU.startswith("HEADER.FIELDS"):
                        data = self.mime_section(blob, sec)
                        label = U
                        if data is None:
                            segs.append("%s NIL" % fetch_label(U))
                            continue
                    elif U == "RFC822.HEADER" or SU.startswith("HEADER"):
                        data = self._header_bytes(blob, parsed)
                        label = "RFC822.HEADER" if U == "RFC822.HEADER" else U
                    elif U == "RFC822.TEXT":
                        data, label = self._text_bytes(blob, parsed), U
                    else:
                        data = self.mime_section(blob, sec)
                        label = U
                        if data is None:
                            segs.append("%s NIL" % fetch_label(U))
                            continue
                    # BODY[]<offset[.size]> — answer the requested slice, not all of it
                    pm = re.search(r"<(\d+)(?:\.(\d*))?>", U)
                    if pm:
                        off = int(pm.group(1))
                        span = int(pm.group(2)) if pm.group(2) else None
                        data = data[off:] if span is None else data[off:off + span]
                    segs.append((fetch_label(label), data))
            if auto_seen:
                flags.add("\\Seen")
                s.srv.store.set_flags(s.mbox, uid, flags)
                s.srv.store.add_fetched(s.mbox, uid)
                s.push_seen(zmid, True)
            payload = bytearray(("* %d FETCH (" % n).encode())
            for i, x in enumerate(segs):
                if i:
                    payload += b" "
                if isinstance(x, tuple):
                    label, blob_ = x          # ("LIT-label", bytes)
                    payload += ("%s {%d}\r\n" % (label, len(blob_))).encode()
                    payload += blob_
                else:
                    payload += x.encode("utf-8")
            payload += b")\r\n"
            s.write(bytes(payload))
        s.write("%s OK FETCH completed\r\n" % tag)

    @staticmethod
    def _uid_at(s, seq):
        msgs = s.srv.store.messages(s.mbox)
        return msgs[seq - 1][1] if 0 < seq <= len(msgs) else -1

    @staticmethod
    def section_of(item_upper):
        m = re.match(r"^BODY(?:\.PEEK)?\[([^\]]*)\](?:<\d+(?:\.\d+)?>)?$", item_upper)
        sec = m.group(1) if m else ""
        return sec, ".PEEK" in item_upper

    @staticmethod
    def mime_section(blob, sec):
        """A section of a message, or None (-> NIL) when it will not parse."""
        try:
            return Handler._mime_section_inner(blob, sec)
        except Exception:
            return None

    @staticmethod
    def _split_head(blob):
        """(header block including its blank line, body)"""
        if blob.startswith(b"\r\n"):
            return b"\r\n", blob[2:]
        head, sep, body = blob.partition(b"\r\n\r\n")
        return (head + sep, body) if sep else (blob.rstrip(b"\r\n") + b"\r\n\r\n", b"")

    @staticmethod
    def _pick_fields(head, names, invert=False):
        """HEADER.FIELDS[.NOT]: the named headers, untouched (folding and
        encoded words included), followed by the blank line."""
        want = {n.lower() for n in names}
        out = []
        for f in re.findall(rb"[^\r\n]+(?:\r\n[ \t][^\r\n]*)*\r\n", head):
            name = f.split(b":", 1)[0].strip().decode("ascii", "replace").lower()
            if (name in want) != invert:
                out.append(f)
        return b"".join(out) + b"\r\n"

    @staticmethod
    def _mime_section_inner(blob, sec):
        """BODY[<sec>]: a part number and/or HEADER, HEADER.FIELDS, TEXT, MIME.

        Part bodies are returned still encoded: the client decodes them using
        the encoding announced in BODYSTRUCTURE, so decoding here corrupted
        every base64 or quoted-printable part.
        """
        blob = _crlf(blob)
        m = re.match(r"^((?:\d+(?:\.\d+)*)?)\.?(.*)$", (sec or "").strip(), re.S)
        nums, what = [int(x) for x in m.group(1).split(".") if x], m.group(2).upper()
        if nums:
            part = BytesParser(policy=policy.compat32).parsebytes(blob)
            for depth, n in enumerate(nums):
                if part.get_content_type() == "message/rfc822" and part.is_multipart():
                    part = part.get_payload()[0]
                if part.is_multipart():
                    kids = part.get_payload()
                    if not 1 <= n <= len(kids):
                        return None
                    part = kids[n - 1]
                elif n != 1 or (depth and what != "MIME"):
                    return None
            body = Handler._raw_payload(part)
            if what == "MIME":
                return "".join("%s: %s\r\n" % kv for kv in part.items()).encode(
                    "utf-8", "surrogateescape") + b"\r\n"
            if what == "":
                return body
            if part.get_content_type() != "message/rfc822":
                return None                  # only embedded messages have these
            blob = body
        if what == "":
            return blob
        head, text = Handler._split_head(blob)
        if what == "HEADER":
            return head
        if what == "TEXT":
            return text
        if what.startswith("HEADER.FIELDS"):
            names = re.findall(r"[^\s()\"]+", what[what.find("("):]) if "(" in what else []
            return Handler._pick_fields(head, names, ".NOT" in what.split("(")[0])
        return None

    def cmd_store(self, s, tag, rest):
        if s.mbox is None:
            s.write("%s NO no mailbox selected\r\n" % tag)
            return
        m = re.match(r"^((?:\d|\*)[\d:,*]*)\s+([+-]?FLAGS(?:\.SILENT)?)\s*\(([^)]*)\)$",
                     rest.strip(), re.I)
        if not m:
            s.write("%s BAD malformed STORE\r\n" % tag)
            return
        seqs, mode, flags_txt = m.groups()
        delta = parse_flags(flags_txt)
        silent = ".SILENT" in mode.upper()
        count = s.srv.store.message_count(s.mbox)
        action = "add" if mode.upper().startswith("+") else \
                 "rem" if mode.upper().startswith("-") else "set"
        for n in parse_seq(seqs, count):
            uid = self._uid_at(s, n)
            row = s.srv.store.get(s.mbox, uid)
            if row is None:
                continue
            zmid = row[0]
            flags = parse_flags(row[2])
            if action == "add":
                new = flags | delta
            elif action == "rem":
                new = flags - delta
            else:
                new = delta & st._FLAGS
            if new != flags:
                if ("\\Seen" in new) != ("\\Seen" in flags):
                    s.push_seen(zmid, "\\Seen" in new)
                    if "\\Seen" in new:
                        # The client has seen this message; remember it, so an
                        # API response that lags behind our own markAsRead push
                        # cannot flip it back to unread (and cause a loop).
                        s.srv.store.add_fetched(s.mbox, uid)
                if ("\\Flagged" in new) != ("\\Flagged" in flags):
                    s.push_flag(zmid, "\\Flagged" in new)
                s.srv.store.set_flags(s.mbox, uid, new)
            if not silent:
                s.write("* %d FETCH (FLAGS (%s))\r\n" % (n, " ".join(sorted(new))))
        s.write("%s OK STORE completed\r\n" % tag)

    def cmd_copy(self, s, tag, rest):
        # The Zoho Mail API offers move (updatemessage/moveMessage) but no
        # server-side COPY. Answering NO makes clients fall back to their
        # fetch+APPEND path instead of silently destroying the source copy.
        s.write("%s NO Zoho API has no server-side COPY; client should FETCH+APPEND\r\n"
                % tag)

    def cmd_move(self, s, tag, rest):
        if s.mbox is None:
            s.write("%s NO no mailbox selected\r\n" % tag)
            return
        m = re.match(r"^((?:\d|\*)[\d:,*]*)\s+(.+)$", rest.strip())
        if not m:
            s.write("%s BAD malformed MOVE\r\n" % tag)
            return
        seqs, dest_name = m.group(1), unq(m.group(2).strip())
        dest = s.mailbox(dest_name)
        if not dest:
            s.sync_folders()
            dest = s.mailbox(dest_name)
        if not dest:
            s.write("%s NO no such mailbox %r\r\n" % (tag, dest_name))
            return
        src_fid = s.srv.store.folder_zoho_id(s.mbox)
        dst_fid = s.srv.store.folder_zoho_id(dest)
        count = s.srv.store.message_count(s.mbox)
        ids, moved_seqs = [], []
        for n in parse_seq(seqs, count):
            row = s.srv.store.get(s.mbox, self._uid_at(s, n))
            if row:
                ids.append(row[0])
                moved_seqs.append(n)
        try:
            if ids:
                s.srv.client.move(ids, dst_fid, src_fid)
                # drop moved rows locally; the destination mailbox will pull
                # them on its next refresh/SELECT
                s.srv.store.purge(s.mbox, [(z,) for z in ids])
                # Announce the sequence numbers that actually disappeared,
                # highest first — assuming they were the tail of the mailbox
                # (the old behaviour) renumbers a client's cache wrongly when
                # anything but the last messages is moved.
                for n in sorted(moved_seqs, reverse=True):
                    s.write("* %d EXPUNGE\r\n" % n)
                s.select_count = s.srv.store.message_count(s.mbox)
                s.write("* %d EXISTS\r\n" % s.select_count)
            s.write("%s OK MOVE completed\r\n" % tag)
        except (ZohoError, OSError) as e:
            s.write("%s NO move failed: %s\r\n" % (tag, e))

    def cmd_uid_move(self, s, tag, rest):
        rest = rest.strip()
        m = re.match(r"^(\d[\d:,*]*)\s+\"?([^\"}]+)\"?$", rest)
        if not m:
            s.write("%s BAD malformed UID MOVE\r\n" % tag)
            return
        msgs = s.srv.store.messages(s.mbox) if s.mbox else []
        uid_to_seq = {r[1]: i + 1 for i, r in enumerate(msgs)}
        hi = max(uid_to_seq, default=1)
        seqs = sorted({uid_to_seq[u] for u in self.uid_range(m.group(1), hi)
                       if u in uid_to_seq})
        self.cmd_move(s, tag, (",".join(str(x) for x in seqs) or "1") + " " + m.group(2))

    def _expunge(self, s):
        if not s.mbox:
            return
        fid = s.srv.store.folder_zoho_id(s.mbox)
        rows = s.srv.store.deleted_rows(s.mbox)
        if not rows:
            return
        # Compute every sequence number against the state *before* any deletion,
        # then announce them highest-first: that is the numbering convention a
        # client expects when several messages disappear in one EXPUNGE.
        msgs = s.srv.store.messages(s.mbox)
        gone = {z for (z,) in rows}
        seqs = sorted((i + 1 for i, m in enumerate(msgs) if m[0] in gone), reverse=True)
        removed = []
        for (zmid,) in rows:
            try:
                s.srv.client.delete(fid, zmid)
            except (ZohoError, OSError) as e:
                s.srv.log("delete %s failed: %s" % (zmid, e))
                continue
            removed.append(zmid)
        for n in seqs:
            s.write("* %d EXPUNGE\r\n" % n)
        if removed:
            s.srv.store.purge(s.mbox, [(z,) for z in removed])
            s.select_count = s.srv.store.message_count(s.mbox)

    def cmd_expunge(self, s, tag, rest):
        self._expunge(s)
        s.write("%s OK EXPUNGE completed\r\n" % tag)

    def cmd_uid_expunge(self, s, tag, rest):
        r"""Delete only the named UIDs (the plain EXPUNGE deletes every message
        marked \Deleted, which would silently destroy unrelated mail)."""
        if not s.mbox:
            s.write("%s OK EXPUNGE completed\r\n" % tag)
            return
        parts = [t for t in rest.split() if t.upper() != "MODSEQ"]
        if parts and parts[0].upper() == "MODSEQ":
            parts = parts[2:] if len(parts) > 2 else []
        want = {int(x) for x in parse_seq(":".join(parts), 10 ** 9)} if parts else set()
        fid = s.srv.store.folder_zoho_id(s.mbox)
        removed = 0
        for uid in sorted(want):
            row = s.srv.store.get(s.mbox, uid)
            if not row:
                continue
            try:
                s.srv.client.delete(fid, row[0])
                s.srv.store.purge(s.mbox, [(row[0],)])
                removed += 1
            except (ZohoError, OSError) as e:
                s.srv.log("UID EXPUNGE delete %s failed: %s" % (uid, e))
        s.select_count = s.srv.store.message_count(s.mbox)
        s.write("%s OK UID EXPUNGE completed (%d removed)\r\n" % (tag, removed))

    def _append_as_move(self, s, tag, raw, mname):
        """Move the message contained in an APPEND to the target folder.

        Outlook for Mac implements "move to folder" as APPEND-then-delete, and
        Zoho cannot create a message carrying the client's own Message-ID, so
        the only faithful implementation is to find the message that already
        exists and MOVE it. Two tiers, strictest first:

        1. sender + date window, confirmed against Zoho by Message-ID
        2. decoded subject + sender + date window, a unique hit — needed because
           Outlook appends an RFC 2047-ENCODED subject ("=?UTF-8?B?...?=") while
           the mirror stores Zoho's decoded text, and because the two sides can
           disagree on the Message-ID of the very same message

        Anything less unique is refused. Moving the wrong message is worse than
        moving none, and a refused APPEND leaves the mail where it was.
        """
        try:
            msg = message_from_bytes(raw, policy=policy.compat32)
            when = parsedate_to_datetime(msg.get("Date"))
        except Exception as e:
            s.srv.log("APPEND to %s: cannot parse the appended message (%s: %s)"
                      % (mname, type(e).__name__, str(e)[:80]))
            return False
        sender = parseaddr(str(msg.get("From") or ""))[1].lower()
        mid = (msg.get("Message-ID") or msg.get("Message-Id") or "").strip()
        subj = _decode_header(msg.get("Subject") or "")
        if not sender or when is None:
            s.srv.log("APPEND to %s: no usable From/Date (sender=%r date=%r)"
                      % (mname, sender, msg.get("Date")))
            return False
        epoch = when.timestamp()

        zmid = src_folder = None
        how = None
        ambiguous = False
        checked = []

        # --- tier 1: confirm by Message-ID -------------------------------
        for z, folder, _d in s.srv.store.find_candidates(sender, epoch)[:5]:
            try:
                up = message_from_bytes(s.srv.client.original_message(z),
                                        policy=policy.compat32)
            except (ZohoError, OSError):
                continue
            up_mid = (up.get("Message-ID") or up.get("Message-Id") or "").strip()
            checked.append("%s/%s" % (folder, up_mid[:34]))
            if mid and up_mid == mid:
                if zmid is not None:
                    ambiguous = True          # two messages claim this ID
                    break
                zmid, src_folder, how = z, folder, "Message-ID"

        # --- tier 2: unique normalised-subject + sender + date match ------
        if zmid is None and not ambiguous:
            want = _norm_subject(subj)
            uniq = {}
            for z, folder, d, stored in s.srv.store.find_by_sender(sender, epoch):
                if _norm_subject(stored) == want:
                    uniq.setdefault(z, (folder, d))
            if len(uniq) == 1:
                zmid, (src_folder, _d) = next(iter(uniq.items()))
                how = "subject+sender+date"
            elif uniq:
                dst = s.srv.store.folder_zoho_id(mname)
                if all(s.srv.store.folder_zoho_id(f) == dst
                       for f, _d in uniq.values()):
                    # every match is already in the target folder: nothing to
                    # move, and saying so is better than refusing a no-op
                    s.write("%s OK APPEND completed (already in %s)\r\n"
                            % (tag, q(mname)))
                    return True
                pick = _pick_by_date(
                    [(z, f, d) for z, (f, d) in uniq.items()], epoch)
                if pick is None:
                    s.srv.log("APPEND to %s: %d messages match subject %r from "
                              "%s and none is clearly the nearest — refusing "
                              "to guess" % (mname, len(uniq), subj[:48], sender))
                    return False
                zmid, src_folder = pick[0], pick[1]
                how = "subject+sender+closest-date"
                s.srv.log("APPEND to %s: %d messages share subject %r from %s; "
                          "moving the date-nearest %s (%.0fh from the append)"
                          % (mname, len(uniq), subj[:48], sender, pick[0],
                             abs(pick[2] - epoch) / 3600.0))

        if zmid is None:
            # the full subject: these messages differ only in punctuation and
            # ellipsis, and a 48-character cut hid exactly that
            near = [n for _z, _f, _d, n in
                    s.srv.store.find_by_sender(sender, epoch)[:6]]
            s.srv.log("APPEND to %s: no match (mid=%s subj=%r date=%s%s; "
                      "id-checked: %s; mirror subjects near it: %s)"
                      % (mname, mid[:40] or "<none>", subj, when.date(),
                         " AMBIGUOUS Message-ID" if ambiguous else "",
                         "; ".join(checked) or "none",
                         " | ".join(_norm_subject(n)[:70] for n in near) or "none"))
            # The mirror is a cache and can lag Zoho by the whole
            # full_pass_seconds window. Catch it up now so the client's next
            # retry finds the message instead of being refused again — the
            # refusal-then-delete cycle is what lands moved mail in Trash.
            s.srv.resync_all()
            return False

        dst_fid = s.srv.store.folder_zoho_id(mname)
        if not dst_fid:
            return False
        src_fid = s.srv.store.folder_zoho_id(src_folder) if src_folder else None
        if src_fid and src_fid == dst_fid:
            s.write("%s OK APPEND completed (already in %s)\r\n" % (tag, q(mname)))
            return True
        try:
            # no source folder is passed: Zoho holds the message in one place
            # and the mirror may list it in two
            s.srv.client.move([zmid], dst_fid)
        except (ZohoError, OSError) as e:
            s.srv.log("APPEND to %s: move of %s failed: %s" % (mname, zmid, e))
            return False
        if src_folder:
            s.srv.store.purge(src_folder, [(zmid,)])
        s.srv.refresh_async(mname, full=True)
        s.srv.log("APPEND to %s: moved %s from %s (matched by %s)"
                  % (mname, zmid, src_folder, how))
        s.write("%s OK APPEND completed (moved the existing message)\r\n" % tag)
        return True

    def cmd_append(self, s, tag, rest):
        stripped = rest.strip()
        m = re.match(r"^\"((?:[^\"\\]|\\.)*)\"|^([^\s]+)", stripped)
        lit = re.search(r"\{(\d+)\}$", stripped)
        if m and lit:
            name = m.group(1) or m.group(2)
            raw = s.literal
            if raw is None:
                # literal was not consumed by the reader (nonstandard client)
                s.write("+ ready for text\r\n")
                raw = s.read_n(int(lit.group(1)))
            if not raw:
                s.write("%s BAD connection lost\r\n" % tag)
                return
        else:
            # non-literal form: mailbox [flags] ["date"] then {N} on its own line
            mb = self.first_name(rest)
            s.write("+ ready for literal size\r\n")
            line = s.read_line()
            mm = re.search(r"\{(\d+)\}", line or "")
            if not mm:
                s.write("%s BAD expected literal size\r\n" % tag)
                return
            raw = s.read_n(int(mm.group(1)))
            if raw is None:
                s.write("%s BAD connection lost\r\n" % tag)
                return
            name = mb
        mname = s.mailbox(unq(name or ""))
        if not mname:
            s.write("%s NO no such mailbox\r\n" % tag)
            return
        # The Zoho Mail API can only CREATE messages as drafts (mode=draft,
        # no folderId); there is no generic APPEND. Accept APPEND to Drafts,
        # refuse elsewhere so the client knows the copy did not land.
        for ent in s.srv.store.folders():
            if ent[0] == mname and ent[2] == "\\Drafts":
                break
        else:
            # Not Drafts. Zoho cannot store an arbitrary message, but it CAN
            # move one — and Outlook for Mac implements "move to folder" as
            # APPEND-to-destination followed by deleting the source. Refusing
            # made every drag-and-drop move fail and Zoho filed the source in
            # Trash, which is how mail appeared to vanish on the phone while
            # still showing in Outlook. Identify the message being appended and
            # move it instead, preserving it exactly.
            if self._append_as_move(s, tag, raw, mname):
                return
            s.write("%s NO Zoho API can only create drafts; APPEND to %s unsupported\r\n"
                    % (tag, q(mname)))
            return
        try:
            msg = message_from_bytes(raw, policy=policy.default)
            subject = str(msg.get("Subject") or "")
            content, fmt = _best_body(msg)
            frm = parseaddr(str(msg.get("From") or ""))[1] or s.srv.cfg.get("zoho", "mailbox")
            to = str(msg.get("To") or "") or s.srv.cfg.get("zoho", "mailbox")
            cc = str(msg.get("Cc") or "") or None
            # one batched upload, and a failure fails the APPEND: silently
            # storing an attachment-less draft is worse than telling the client
            refs = s.srv.client.upload_attachments(_attachments(msg))
            s.srv.client.send(frm, to, subject, content, mail_format=fmt, cc=cc,
                              attachments=refs or None, save_draft=True)
            s.write("%s OK APPEND completed (stored as a Zoho draft)\r\n" % tag)
        except (ZohoError, OSError, ValueError) as e:
            s.srv.log("append failed: %s" % e)
            s.write("%s NO append failed: %s\r\n" % (tag, str(e)[:120]))

    # ---------- search ----------
    def cmd_search(self, s, tag, rest, as_uid=False):
        if s.mbox is None:
            s.write("%s NO no mailbox selected\r\n" % tag)
            return
        count = s.srv.store.message_count(s.mbox)
        msgs = s.srv.store.messages(s.mbox)
        try:
            crit, i = self.parse_search(rest)
        except SearchError as e:
            s.write("%s BAD %s\r\n" % (tag, e))
            return
        hits = []
        for idx, row in enumerate(msgs):
            if crit(row, idx + 1):
                # UID SEARCH must answer with UIDs, not sequence numbers —
                # answering with positions made clients fetch the wrong mail.
                hits.append(row[1] if as_uid else idx + 1)
        s.write("* SEARCH %s\r\n%s OK SEARCH completed\r\n" %
                (" ".join(str(h) for h in hits), tag))

    def parse_search(self, rest):
        toks = self.tokenize(rest)
        preds = []
        i = 0

        def simple(t):
            if t == "ANSWERED":
                return lambda row, n: bool(row[8])
            if t == "ALL":
                return lambda row, n: True
            if t == "UNANSWERED":
                return lambda row, n: not bool(row[8])
            if t == "UNSEEN":
                return lambda row, n: "\\Seen" not in row[2]
            if t == "SEEN":
                return lambda row, n: "\\Seen" in row[2]
            if t == "FLAGGED":
                return lambda row, n: "\\Flagged" in row[2]
            if t == "UNFLAGGED":
                return lambda row, n: "\\Flagged" not in row[2]
            if t == "DELETED":
                return lambda row, n: "\\Deleted" in row[2]
            if t == "UNDELETED":
                return lambda row, n: "\\Deleted" not in row[2]
            if t == "DRAFT":
                return lambda row, n: "\\Draft" in row[2]
            if t in ("NEW", "RECENT"):
                return lambda row, n: bool(row[3])
            return None

        def take():
            nonlocal i
            if i < len(toks):
                v = toks[i]
                i += 1
                return v
            return ""

        def col_pred(word, col):
            return lambda row, n, c=col, v=word: v in (row[c] or "").lower()

        def term():
            """One search term, including NOT/OR (which take operands here)."""
            nonlocal i
            if i >= len(toks):
                return lambda row, n: True
            t = toks[i].upper()
            if t == "NOT":
                i += 1
                inner = term()
                return lambda row, n: not inner(row, n)
            if t == "OR":
                i += 1
                left, right = term(), term()
                return lambda row, n: left(row, n) or right(row, n)
            i += 1
            sp = simple(t)
            if sp:
                return sp
            if t in ("SINCE", "BEFORE", "ON"):
                try:
                    day = self.day_epoch(take())
                except Exception:
                    day = 0
                if not day:
                    return lambda row, n: True       # unparseable date: ignore it
                if t == "SINCE":
                    return lambda row, n, d=day: (row[3] or 0) >= d
                if t == "BEFORE":
                    return lambda row, n, d=day: (row[3] or 0) < d
                return lambda row, n, d=day: d <= (row[3] or 0) < d + 86400
            if t in ("SUBJECT", "FROM", "TO"):
                col = {"SUBJECT": 5, "FROM": 6, "TO": 7}[t]
                return col_pred(unq(take()).lower(), col)
            if t in ("TEXT", "BODY"):
                return self._body_pred(unq(take()).lower())
            if t == "HEADER":
                field = unq(take()).lower()
                value = unq(take()).lower()
                col = {"subject": 5, "from": 6, "to": 7}.get(field)
                if col is not None:
                    return col_pred(value, col)
                return col_pred(value, 5)            # unknown header: try the subject
            if t == "CHARSET":
                take()
                return lambda row, n: True
            # Unknown key. Searching the key's own name as text produced
            # confident nonsense (UID SEARCH UID 323 -> "subject contains
            # 'uid' AND '323'"), and matching everything would show mail the
            # client never asked for. Refuse instead, as RFC 3501 6.4.4 allows.
            raise SearchError("unsupported search key %r" % t)

        preds = []
        while i < len(toks):
            if toks[i].upper() in ("AND",):
                i += 1
                continue
            preds.append(term())

        def combined(row, n):
            return all(p(row, n) for p in preds)
        return combined, i

    def _body_pred(self, needle):
        def pred(row, n):
            if needle in (row[5] or "").lower() or needle in (row[6] or "").lower():
                return True
            blob = None
            return False
        return pred

    @staticmethod
    def tokenize(rest):
        out, i, n = [], 0, len(rest)
        while i < n:
            c = rest[i]
            if c.isspace():
                i += 1
            elif c == '"':
                j = i + 1
                buf = ""
                while j < n and rest[j] != '"':
                    if rest[j] == "\\":
                        buf += rest[j + 1]; j += 2
                    else:
                        buf += rest[j]; j += 1
                out.append('"' + buf + '"')
                i = j + 1
            else:
                j = i
                while j < n and not rest[j].isspace():
                    j += 1
                out.append(rest[i:j])
                i = j
        return out

    @staticmethod
    def day_epoch(s):
        import calendar, datetime
        m = re.match(r"(\d{1,2})-([A-Za-z]{3})-(\d{4})", s)
        if not m:
            return 0
        mon = ["jan", "feb", "mar", "apr", "may", "jun",
               "jul", "aug", "sep", "oct", "nov", "dec"].index(m.group(2).lower()) + 1
        d = datetime.date(int(m.group(3)), mon, int(m.group(1)))
        return calendar.timegm(d.timetuple())

    # ---------- uid ----------
    @staticmethod
    def uid_range(first, hi_uid):
        uids = []
        for part in first.split(","):
            mm = re.match(r"^(\d+|\*)(?::(\d+|\*))?$", part)
            if not mm:
                continue
            a = hi_uid if mm.group(1) == "*" else int(mm.group(1))
            if mm.group(2) is None:
                uids.append(a)
            else:
                b = hi_uid if mm.group(2) == "*" else int(mm.group(2))
                uids.extend(range(min(a, b), max(a, b) + 1))
        return uids

    def cmd_uid(self, s, tag, rest):
        parts = rest.strip().split(None, 2)
        if not parts:
            s.write("%s BAD UID needs a subcommand\r\n" % tag)
            return
        sub = parts[0].upper()
        subrest = parts[1] if len(parts) > 1 else ""
        tail = parts[2] if len(parts) > 2 else ""
        if sub in ("FETCH", "STORE", "MOVE"):
            msgs = s.srv.store.messages(s.mbox) if s.mbox else []
            uid_to_seq = {r[1]: i + 1 for i, r in enumerate(msgs)}
            hi = max(uid_to_seq, default=1)
            want = self.uid_range(subrest, hi)
            seqs = sorted({uid_to_seq[u] for u in want if u in uid_to_seq})
            if not seqs:
                # A UID that does not exist means "nothing to do" (RFC 3501
                # \U). Falling back to message 1 here made UID STORE/EXPUNGE
                # act on — and delete — the wrong message.
                s.write("%s OK no messages matched\r\n" % tag)
                return
            seqexpr = ",".join(str(x) for x in seqs)
            if sub == "STORE":
                sm = re.match(r"^([+-]?FLAGS(?:\.SILENT)?)\s*\(([^)]*)\)$", tail.strip(), re.I)
                if sm:
                    self.cmd_store(s, tag, "%s %s (%s)" % (seqexpr, sm.group(1), sm.group(2)))
                else:
                    s.write("%s BAD malformed UID STORE\r\n" % tag)
                return
            if sub == "MOVE":
                self.cmd_move(s, tag, "%s %s" % (seqexpr, tail.strip()))
                return
            items = [x for x in tail.strip("() ").split() if x] or ["UID", "FLAGS"]
            itemstr = "(%s)" % " ".join(items) if len(items) > 1 else items[0]
            self.cmd_fetch(s, tag, seqexpr + " " + itemstr, reply_uid=True)
        elif sub == "SEARCH":
            self.cmd_search(s, tag, subrest + (" " + tail if tail else ""), as_uid=True)
        elif sub == "COPY":
            self.cmd_copy(s, tag, subrest + " " + tail)
        elif sub == "EXPUNGE":
            self.cmd_uid_expunge(s, tag, subrest)
        elif sub == "APPEND":
            s.write("%s BAD UID APPEND does not exist\r\n" % tag)
        else:
            s.write("%s BAD unsupported UID %s\r\n" % (tag, sub))

    # ---------- misc ----------
    def cmd_create(self, s, tag, rest):
        name = self.first_name(rest)
        if not name or name.upper() == "INBOX":
            s.write("%s BAD CREATE needs a mailbox name\r\n" % tag)
            return
        if s.mailbox(name):
            s.write("%s NO mailbox already exists\r\n" % tag)
            return
        try:
            fid = s.srv.client.create_folder(name)
            if not fid:
                # answering OK here would tell the client a folder exists that
                # Zoho never made
                s.write("%s NO create failed: Zoho returned no folderId\r\n" % tag)
                return
            s.sync_folders(force=True)
            s.srv.store.upsert_folder(name, fid)
            s.write("%s OK CREATE completed\r\n" % tag)
        except (ZohoError, OSError, sqlite3.Error) as e:
            s.write("%s NO create failed: %s\r\n" % (tag, e))

    def cmd_rename(self, s, tag, rest):
        a, b = self.two_strings(rest)
        old = s.mailbox(a)
        if not old:
            s.write("%s NO no such mailbox\r\n" % tag)
            return
        try:
            fid = s.srv.store.folder_zoho_id(old)
            s.srv.client.rename_folder(fid, unq(b))
            s.srv.store.rename_folder(old, unq(b))
            s.sync_folders(force=True)
            s.write("%s OK RENAME completed\r\n" % tag)
        except (ZohoError, OSError, sqlite3.Error) as e:
            # a PRIMARY-KEY collision here means the new name already exists
            # locally; the upstream rename may already have succeeded, so the
            # client should re-sync rather than trust either name
            try:
                s.sync_folders()
            except Exception:
                pass
            s.write("%s NO rename failed: %s\r\n" % (tag, e))

    def cmd_delete(self, s, tag, rest):
        name = self.first_name(rest)
        mname = s.mailbox(name)
        if not mname:
            s.write("%s NO no such mailbox\r\n" % tag)
            return
        fid = s.srv.store.folder_zoho_id(mname)
        try:
            s.srv.client.delete_folder(fid)
            s.srv.store.forget_folder(mname)
            s.srv._tombstones[mname] = time.time()
            s.write("%s OK DELETE completed\r\n" % tag)
        except (ZohoError, OSError) as e:
            s.write("%s NO delete failed: %s\r\n" % (tag, e))

    def cmd_subscribe(self, s, tag, rest):
        s.write("%s OK SUBSCRIBE completed\r\n" % tag)

    def cmd_unsubscribe(self, s, tag, rest):
        s.write("%s OK UNSUBSCRIBE completed\r\n" % tag)

    def cmd_listextended_removed(self, s, tag, rest):
        pass

    # ---------- parse helpers ----------
    @staticmethod
    def first_name(rest):
        """First argument of a command, honouring "quoted names with spaces".

        Using rest.split()[0] here made `SELECT "My Folder"` look for a mailbox
        called `"My`, and `CREATE "My Folder"` create one literally named `"My`.
        """
        m = re.match(r'^"((?:[^"\\]|\\.)*)"|\S+', rest.strip())
        return unq(m.group(0)) if m else ""

    @staticmethod
    def two_strings(rest):
        out = []
        i, n = 0, len(rest)
        while i < n and len(out) < 2:
            while i < n and rest[i].isspace():
                i += 1
            if i >= n:
                break
            if rest[i] == '"':
                j, buf, esc = i + 1, "", False
                while j < n:
                    c = rest[j]
                    if esc:
                        buf += c; esc = False
                    elif c == "\\":
                        esc = True
                    elif c == '"':
                        break
                    else:
                        buf += c
                    j += 1
                out.append(buf)
                i = j + 1
            else:
                j = i
                while j < n and not rest[j].isspace():
                    j += 1
                out.append(rest[i:j])
                i = j
        while len(out) < 2:
            out.append("")
        return out[0], out[1]

    def mbox_and_paren(self, rest, require_items=True):
        m = re.match(r'^"((?:[^"\\]|\\.)*)"|\S+', rest.strip())
        name = ""
        if m:
            name = unq(m.group(0))
            rest = rest.strip()[m.end():].strip()
        items = []
        pm = re.search(r"\(([^)]*)\)", rest)
        if pm:
            items = pm.group(1).split()
        elif require_items:
            items = []
        return name, items

    @staticmethod
    def seq_and_items(rest):
        """Split "1:5 (UID BODY.PEEK[HEADER.FIELDS (SUBJECT)])" into set + items.

        The old regex stopped at the first ")" and then split on whitespace, so
        any item containing a parenthesised list — which Outlook and Thunderbird
        send for header-only previews — was rejected as malformed.
        """
        rest = (rest or "").strip()
        m = re.match(r"^((?:\d|\*)[\d:,*]*)\s*", rest)
        if not m:
            return None, None
        items = split_fetch_items(rest[m.end():])
        return (m.group(1), items) if items else (None, None)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, addr, cfg, client, store, log=print, implicit_tls=False):
        super().__init__(addr, Handler)
        self.cfg = cfg
        self.log_commands = (cfg.get("local", "log_commands") or "").strip().lower() \
            in ("1", "true", "yes", "on")
        self.record_session = (cfg.get("local", "record_session") or "").strip().lower() \
            in ("1", "true", "yes", "on")
        self.client = client
        self.store = store
        self.log = log
        self.implicit_tls = implicit_tls
        self.sessions = set()
        self._full_at = {}          # folder -> when we last mirrored it completely
        self._folders_synced_at = 0.0   # folder-list cache (one Zoho API call)
        # name -> time of a local DELETE. Zoho keeps listing a folder for a
        # moment after it is deleted, so another client's sync_folders() would
        # otherwise resurrect it and the next CREATE answered "already exists"
        # without ever calling the API (observed: 0.00s / 32B refusal).
        self._tombstones = {}
        self._recon_lock = threading.Lock()
        self._folder_locks = {}       # per-folder reconcile lock (see reconcile)
        self._async_at = {}           # folder -> when a background refresh last ran
        # folder -> True when a COMPLETE pass was requested. A set could not
        # carry that, and the worker used to drop it on the floor.
        self._pending = {}
        self._queue_guard = threading.Lock()
        self._worker = None           # at most ONE background mirror at a time
        self._folder_lock_guard = threading.Lock()

    def refresh_async(self, mbox, full=False, min_interval=None):
        """Queue a background refresh. At most ONE runs at a time.

        Spawning a thread per SELECT meant sixteen folders times two clients,
        each doing paged HTTPS calls while holding the store lock — that starved
        the connection which was trying to serve data, and Apple Mail saw
        ETIMEDOUT on its socket and declared the account offline mid-sync.
        """
        fid = self.store.folder_zoho_id(mbox)
        if not fid:
            return False
        gap = min_interval
        if gap is None:
            gap = max(10, int(self.cfg.get("local", "poll_seconds") or 45))
        now = time.time()
        if now - self._async_at.get(mbox, 0) < gap:
            return False
        self._async_at[mbox] = now
        with self._queue_guard:
            # keep a pending complete pass pending: a cheap poll queued after a
            # full one must not downgrade it
            self._pending[mbox] = self._pending.get(mbox, False) or bool(full)
            if self._worker is not None and self._worker.is_alive():
                return True            # the running worker will pick it up
            t = threading.Thread(target=self._refresh_worker, daemon=True)
            self._worker = t
            t.start()
        return True

    def resync_all(self, min_interval=120):
        """Queue a COMPLETE mirror refresh of every folder, at most once per
        min_interval seconds.

        Called when an APPEND is refused because the message is not in the
        mirror. The mirror is a cache and can lag behind Zoho by the whole
        full_pass_seconds window, so a move attempted inside that window is
        refused even though it would have succeeded seconds later — the client
        retries, is refused again, and the mail ends up in Trash. Catching the
        mirror up here means the next retry finds the message.

        Clears _full_at so the per-folder throttle does not downgrade these to
        cheap polls; a cheap page would miss exactly the older messages that a
        completed move left behind.
        """
        now = time.time()
        if now - getattr(self, "_resync_at", 0.0) < min_interval:
            return False
        self._resync_at = now
        n = 0
        for entry in self.store.folders():
            mbox = entry[0]
            self._full_at[mbox] = 0.0
            if self.refresh_async(mbox, full=True, min_interval=0):
                n += 1
        self.log("refused APPEND: queued a complete mirror resync of %d folder(s)" % n)
        return True

    def _refresh_worker(self):
        """Drain the refresh queue one folder at a time."""
        while True:
            with self._queue_guard:
                if not self._pending:
                    self._worker = None
                    return
                mbox, full = self._pending.popitem()
            fid = self.store.folder_zoho_id(mbox)
            if not fid:
                continue
            try:
                self.reconcile(mbox, fid, full=full)
            except Exception as e:      # a background failure must not kill the worker
                self.log("background refresh %s failed: %s" % (mbox, e))

    def _folder_lock(self, mbox):
        with self._folder_lock_guard:
            return self._folder_locks.setdefault(mbox, threading.Lock())

    def reconcile(self, mbox, fid, session=None, full=False):
        """Mirror upstream messages into the local cache.

        The cheap poll path (full=False) fetches one newest-first page, which is
        all a client needs to notice new mail. full=True (SELECT) pages through
        the whole folder, bounded by [local] backfill_limit, and is the only case
        where locally mirrored rows that are missing upstream may be pruned —
        otherwise a truncated fetch would look like mass deletion.

        Returns the number of rows added.
        """
        _count_before = self.store.message_count(mbox)
        with self._folder_lock(mbox):
            # A full mirror is expensive (many paged calls), so throttle it: the
            # first SELECT does it, later ones within [local] full_refresh_seconds
            # fall back to the cheap newest-page fetch.
            # A complete pass is the ONLY thing that can prune a row which
            # vanished upstream, so it must keep happening — throttled, and off
            # the critical path (SELECT queues it in the background, IDLE runs
            # it attached to the session so EXPUNGE can be pushed). Dropping it
            # for already-mirrored folders looked like a pure speed win and
            # silently stopped deletions and moves from ever propagating: a
            # message deleted on the phone, or moved to another folder, stayed
            # in the mirror forever and clients showed a ghost — and after a
            # move, the message in both folders. The cheap newest-first page
            # only completes for folders of 200 or fewer, which is why small
            # folders healed and INBOX/Spam/Trash never did.
            pass_wait = int(self.cfg.get("local", "full_pass_seconds") or 900)
            if full and time.time() - self._full_at.get(mbox, 0) < pass_wait:
                full = False
            limit = 200                        # Zoho's documented maximum page size
            cap = int(self.cfg.get("local", "backfill_limit") or 5000)
            start, fetched, complete = 1, [], False
            while True:
                try:
                    msgs, _total = self.client.message_view(
                        fid, start=start, limit=limit,
                        sortorder="true" if full else "false")
                except (ZohoError, OSError) as e:
                    self.log("refresh %s failed: %s" % (mbox, e))
                    return 0
                if not msgs:
                    complete = True            # empty folder
                    break
                fetched.extend(msgs)
                if len(msgs) < limit:
                    complete = True            # short page == end of folder
                    break
                start += limit
                if not full or len(fetched) >= cap:
                    break                      # poll path: one page is enough
            if not fetched:
                return 0
            added, changed = self.store.refresh(mbox, fetched)
            if complete and full:
                if not _count_before and self.store.message_count(mbox):
                    # UID space rebuilt from nothing: force clients to re-sync
                    self.store.bump_folder(mbox)
                self._full_at[mbox] = time.time()
            if complete:
                # We have seen every upstream row, so a mirrored row that is not
                # there any more really was deleted or moved upstream.
                have = self.store.message_count(mbox)
                up_ids = {str(m.get("messageId") or m.get("id") or "") for m in fetched}
                stale = [r[0] for r in self.store.messages(mbox) if r[0] not in up_ids]
                if stale and have and len(stale) * 2 > have:
                    # A short listing that would remove more than half the mirror
                    # is far more likely a partial response than a mass delete;
                    # waiting one cycle is cheap, repopulating with fresh UIDs
                    # is not.
                    self.log("deferring prune of %d/%d rows in %s (partial listing?)"
                             % (len(stale), have, mbox))
                elif stale:
                    self.log("pruning %d stale rows in %s" % (len(stale), mbox))
                    rows = self.store.messages(mbox)
                    gone = set(stale)
                    seqs = sorted((i + 1 for i, r in enumerate(rows) if r[0] in gone),
                                  reverse=True)
                    self.store.purge(mbox, [(z,) for z in stale])
                    if session is not None and session.mbox == mbox:
                        # renumber the client's cache instead of only changing
                        # EXISTS, or its sequence numbers now point elsewhere
                        for n in seqs:
                            session.write("* %d EXPUNGE\r\n" % n)
                        session.select_count = self.store.message_count(mbox)
                        session.write("* %d EXISTS\r\n" % session.select_count)
            if session is not None and session.mbox == mbox and added:
                count = self.store.message_count(mbox)
                if count > getattr(session, "select_count", 0):
                    session.select_count = count
                    session.write("* %d EXISTS\r\n" % count)
            elif changed and session is not None and session.mbox == mbox:
                session.srv.log("%s: %d rows resynced from upstream" % (mbox, changed))
            return added


# Known-but-unsupported IMAP extensions: answer NO (not BAD) so clients degrade
# gracefully instead of treating the connection as broken.
for _name in ("sort", "sortdate", "thread", "quota", "getquota", "getquotaroot",
              "setquota", "xlist"):
    if not hasattr(Handler, "cmd_" + _name):
        setattr(Handler, "cmd_" + _name, Handler._unsupported(_name.upper()))
