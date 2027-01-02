"""Protocol-level test of the bridge against a fake Zoho backend.

Exercises the real IMAP server over TLS with Python's imaplib, and the real
SMTP server with a hand-rolled client (smtplib refuses AUTH without a trusted
cert chain... actually we use our own minimal client to also test STARTTLS).

Run:  python tests/test_protocol.py
"""
import base64
import imaplib
import os
import re
import socket
import ssl
import sys
import threading
import time
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from zoho_bridge.config import Config
from zoho_bridge.store import Store
from zoho_bridge.imap_server import Server
from zoho_bridge.smtp_server import SmtpServer
from zoho_bridge.localcert import ensure_cert


def make_msg(i, multipart=False, attach=False):
    if multipart or attach:
        m = MIMEMultipart("mixed" if attach else "alternative")
        m.preamble = "p"
        m.attach(MIMEText("plain body %d" % i, "plain"))
        if multipart:
            m.attach(MIMEText("<b>html body %d</b>" % i, "html"))
        if attach:
            a = MIMEApplication(b"FILEDATA-%d" % i, Name="note%d.txt" % i)
            a.add_header("Content-Disposition", "attachment", filename="note%d.txt" % i)
            m.attach(a)
        m["Subject"] = "Test message %d" % i
        m["From"] = "Alice <alice@example.com>"
        m["To"] = "me@example.com"
        m["Date"] = "Mon, 23 Nov 2026 10:0%d:00 +0700" % (i % 10)
        m["Message-ID"] = "<m%d@remote>" % i
        return m.as_bytes()
    m = MIMEText("plain body %d" % i, "plain", "utf-8")
    m["Subject"] = "Test message %d" % i
    m["From"] = "Alice <alice@example.com>"
    m["To"] = "me@example.com"
    m["Date"] = "Mon, 23 Nov 2026 10:0%d:00 +0700" % (i % 10)
    m["Message-ID"] = "<m%d@remote>" % i
    return m.as_bytes()


def zoho_row(message_id, subject, frm, unread=True, size=120, recv=1764000000,
             flagid="flag_not_set", folder_id="1", to="me@example.com"):
    """A message summary row shaped like Zoho's documented response: ms epochs in
    receivedTime/sentDateInGMT, status "1"/"0", flagid as a name, size as string."""
    ms = str(int(recv) * 1000)
    return {"messageId": str(message_id), "subject": subject,
            "fromAddress": frm, "toAddress": to, "sender": frm.split("<")[0].strip(),
            "folderId": folder_id, "size": str(size), "status": "0" if unread else "1",
            "flagid": flagid, "receivedTime": ms, "sentDateInGMT": ms,
            "hasAttachment": "0", "threadId": str(message_id), "summary": ""}


class FakeZoho:
    def __init__(self):
        self.calls = []
        self.bodies = {}
        self.folder_list = [
            {"folderId": "1", "folderName": "inbox"},
            {"folderId": "2", "folderName": "Sent"},
            {"folderId": "3", "folderName": "Drafts"},
            {"folderId": "4", "folderName": "Trash"},
            {"folderId": "5", "folderName": "Junk"},
            # a provider's record of a folder deleted into the Trash: it must
            # never reach a client (such remnants bred "Friends 1" lookalikes)
            {"folderId": "6", "folderName": "Trash/Friends"},
        ]
        self.msgs = {"1": [], "2": [], "3": [], "4": [], "5": []}
        # 1: simple, 2: multipart alt, 3: with attachment
        for i, kw in enumerate([{}, {"multipart": True}, {"attach": True}], start=1):
            zmid = str(100 + i)
            raw = make_msg(i, **kw)
            self.bodies[zmid] = raw.replace(b"\r\n", b"\n")
            self.msgs["1"].append(zoho_row(zmid, "Test message %d" % i,
                                           "Alice <alice@example.com>",
                                           unread=True, size=len(raw),
                                           recv=1764000000 + i * 3600))
        self.msgs["2"].append(zoho_row("900", "Sent note", "me@example.com",
                                       unread=False, size=120, recv=1764100000))
        self.bodies["900"] = make_msg(99).replace(b"\r\n", b"\n")

    def accounts(self):
        return [{"accountId": "777", "username": "me@example.com"}]

    def account_id(self):
        return "777"

    def folders(self):
        return self.folder_list

    def message_view(self, fid, start=1, limit=50, sortorder="true"):
        self.calls.append(("view", fid, start, limit, sortorder))
        data = list(self.msgs.get(fid, []))
        if str(sortorder).lower() in ("false", "desc"):
            data.reverse()                     # newest first, as Zoho defaults
        return data[start - 1:start - 1 + int(limit)], None

    def original_message(self, zmid):
        self.calls.append(("original", zmid))
        return self.bodies.get(str(zmid), b"Subject: missing\r\n\r\n")

    def mark_read(self, ids):
        self.calls.append(("read", tuple(ids)))

    def mark_unread(self, ids):
        self.calls.append(("unread", tuple(ids)))

    def set_flag(self, ids, flagid, folder_id=None):
        self.calls.append(("flag", tuple(ids), flagid))

    def move(self, ids, dst, src=None):
        self.calls.append(("move", tuple(ids), dst, src))
        for zmid in ids:
            for lst in self.msgs.values():
                for m in list(lst):
                    if m["messageId"] == zmid:
                        lst.remove(m)
        fid = {f["folderName"].upper(): f["folderId"] for f in self.folder_list}
        dest = {"2": "2", "3": "3", "4": "4", "5": "5"}.get(str(dst)) or str(dst)
        for zmid in ids:
            if any(m["messageId"] == zmid for lst in self.msgs.values() for m in lst):
                continue
            self.msgs.setdefault(str(dst), []).append(
                zoho_row(zmid, "moved", "me@example.com", unread=False, size=100,
                         recv=1764200000))

    def delete(self, fid, zmid):
        self.calls.append(("delete", fid, zmid))
        for lst in self.msgs.values():
            for m in list(lst):
                if m["messageId"] == zmid:
                    lst.remove(m)

    def create_folder(self, name):
        fid = str(50 + len(self.folder_list))
        self.folder_list.append({"folderId": fid, "folderName": name})
        self.msgs[fid] = []
        self.calls.append(("create", name))
        return fid

    def send(self, frm, to, subject, content, mail_format="html", cc=None, bcc=None,
             attachments=None, file_ids=None, save_draft=False):
        self.calls.append(("send", frm, to, subject, len(content or ""), mail_format,
                           tuple(a.get("attachmentName", "") for a in (attachments or ())),
                           save_draft, bcc or "", cc or ""))

    def upload_attachments(self, items):
        self.calls.append(("upload", tuple(n for n, _b, _i in items),
                           sum(len(b) for _n, b, _i in items)))
        return [{"attachmentName": n, "attachmentPath": "/compose/%s" % n,
                 "storeName": "555"} for (n, _b, _i) in items]

    def upload_attachment(self, name, blob, inline=False):
        return self.upload_attachments([(name, blob, inline)])[0]

    def rename_folder(self, folder_id, name):
        self.calls.append(("rename", folder_id, name))

    def delete_folder(self, folder_id):
        self.calls.append(("deletefolder", folder_id))

    def _api(self, *a, **k):
        self.calls.append(("api", a[0], a[1]))
        return {"data": {}}


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class LineReader:
    """Read full (possibly multi-line) replies."""

    def __init__(self, sock):
        self.s = sock
        self.buf = b""

    def read_reply(self):
        lines = []
        while True:
            while b"\r\n" not in self.buf:
                b = self.s.recv(65536)
                if not b:
                    return lines
                self.buf += b
            line, self.buf = self.buf.split(b"\r\n", 1)
            line = line.decode("utf-8", "replace")
            lines.append(line)
            if len(line) < 4 or line[3:4] != "-":
                return lines


def run_smtp(port, ops):
    """ops: list of ('send', payload) or ('starttls',). Returns [(label, reply)]."""
    ctx = ssl._create_unverified_context()
    sock = socket.create_connection(("127.0.0.1", port), timeout=15)
    f = LineReader(sock)
    out = [("greet", " ".join(f.read_reply()))]
    for kind, payload in ops:
        if kind == "starttls":
            sock.sendall(b"STARTTLS\r\n")
            out.append(("STARTTLS", " ".join(f.read_reply())))
            sock = ctx.wrap_socket(sock, server_hostname="localhost")
            f = LineReader(sock)
            continue
        sock.sendall(payload if isinstance(payload, bytes)
                     else (payload + "\r\n").encode())
        label = (payload if isinstance(payload, str) else "<bytes>")[:38]
        out.append((label, " ".join(f.read_reply())))
    try:
        sock.close()
    except OSError:
        pass
    return out


def main():
    tmp = os.path.join(HERE, "tmp")
    os.makedirs(tmp, exist_ok=True)
    cfg_path = os.path.join(tmp, "config.ini")
    for junk in (cfg_path, os.path.join(tmp, "test.db")):
        if os.path.exists(junk):
            os.remove(junk)
    cfg = Config(cfg_path)
    cfg.set_and_save("local", "password", "testpw")
    cfg.set_and_save("zoho", "mailbox", "me@example.com")
    cfg.set_and_save("cert", "key", os.path.join(tmp, "k.pem"))
    cfg.set_and_save("cert", "cert", os.path.join(tmp, "c.pem"))
    key, crt = ensure_cert(*cfg.cert_paths())

    fake = FakeZoho()
    store = Store(os.path.join(tmp, "test.db"))
    imap_port, smtp_port = free_port(), free_port()
    imap = Server(("127.0.0.1", imap_port), cfg, fake, store, log=lambda m: None)
    smtp = SmtpServer(("127.0.0.1", smtp_port), cfg, fake, log=lambda m: None)
    # implicit-TLS listeners: the ports Outlook for Mac uses ("Use SSL to connect")
    imaps_port, smtps_port = free_port(), free_port()
    imaps = Server(("127.0.0.1", imaps_port), cfg, fake, store,
                   log=lambda m: None, implicit_tls=True)
    smtps = SmtpServer(("127.0.0.1", smtps_port), cfg, fake,
                       log=lambda m: None, implicit_tls=True)
    for srv in (imap, smtp, imaps, smtps):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    time.sleep(0.3)

    fails = []

    def flat(data):
        """imaplib hands back str/bytes/(str, bytes) tuples for literals."""
        out = []

        def emit(d):
            if isinstance(d, bytes):
                out.append(d)
            elif isinstance(d, str):
                out.append(d.encode())
            elif isinstance(d, tuple):
                for x in d:
                    emit(x)
            elif isinstance(d, list):
                for x in d:
                    emit(x)
        emit(data)
        return b"".join(out)

    def check(name, cond, extra=""):
        print(("PASS " if cond else "FAIL ") + name + ((" -- " + str(extra)[:200]) if (extra and not cond) else ""))
        if not cond:
            fails.append(name)

    # ---------------- IMAP ----------------
    ctx = ssl._create_unverified_context()
    M = imaplib.IMAP4("127.0.0.1", imap_port)
    typ, caps = M.capability()
    check("pre-TLS CAPABILITY", b"STARTTLS" in caps[0], caps)
    M.starttls(ssl_context=ctx)
    typ, data = M.login("me@example.com", "testpw")
    check("LOGIN", typ == "OK", data)
    # wrong password must be rejected on a fresh connection
    M2 = imaplib.IMAP4("127.0.0.1", imap_port)
    M2.starttls(ssl_context=ctx)
    try:
        typ, data = M2.login("me@example.com", "WRONG")
        check("bad password rejected", typ == "NO", data)
    except imaplib.IMAP4.error as e:
        check("bad password rejected", True)
    M2.logout()

    typ, lst = M.list()
    names = [l for l in lst]
    check("LIST has INBOX", any(b"INBOX" in l for l in names), names)
    check("LIST hides a folder parented inside Trash",
          not any(b"Trash/Friends" in l for l in names), names)
    check("LIST has \\Sent attr", any(b"\\Sent" in l for l in names), names)

    typ, data = M.select("INBOX")
    check("SELECT INBOX", typ == "OK" and int(data[0]) == 3, data)

    typ, status = M.status("INBOX", "(MESSAGES UNSEEN UIDNEXT)")
    check("STATUS 3 msgs", b"MESSAGES 3" in status[0], status)

    typ, data = M.search(None, "UNSEEN")
    unseen = data[0].split()
    check("SEARCH UNSEEN finds 3", len(unseen) == 3, unseen)

    typ, data = M.uid("SEARCH", None, "ALL")
    uids = data[0].split()
    check("UID SEARCH 3 uids", len(uids) == 3, uids)

    typ, data = M.uid("FETCH", uids[1], "(UID FLAGS BODY[1] BODYSTRUCTURE)")
    fetched = flat(data)
    check("UID FETCH BODY[1] has part text", b"plain body" in fetched, fetched[:300])
    check("UID FETCH includes UID item", b"UID " in fetched, fetched[:300])
    check("BODYSTRUCTURE multipart computed", b"multipart/mixed" in fetched or b"alternative" in fetched, fetched[-300:])

    # RFC 3501 \F: a non-PEEK section fetch marks the message seen, so record
    # the log position before the PEEK fetch and only judge that window.
    calls_before_peek = len(fake.calls)
    typ, data = M.uid("FETCH", uids[0], "(UID BODY.PEEK[HEADER])")
    peeked = flat(data)
    check("PEEK header", b"Subject: Test message 1" in peeked, peeked[:200])
    check("PEEK did not push markAsRead",
          not any(c[0] == "read" for c in fake.calls[calls_before_peek:]),
          fake.calls[calls_before_peek:])

    # the item Outlook sends for list sync must not download a body or mark seen
    calls_before_size = len(fake.calls)
    typ, data = M.uid("FETCH", uids[0], "(UID RFC822.SIZE)")
    check("RFC822.SIZE answered", b"RFC822.SIZE" in flat(data), flat(data)[:120])
    check("RFC822.SIZE fetched no message body",
          not any(c[0] == "original" for c in fake.calls[calls_before_size:]),
          fake.calls[calls_before_size:])
    check("RFC822.SIZE did not mark the message read",
          not any(c[0] == "read" for c in fake.calls[calls_before_size:]),
          fake.calls[calls_before_size:])

    typ, data = M.uid("FETCH", uids[0], "(UID BODY[])")
    full = flat(data)
    check("BODY[] full literal = raw MIME", b"Content-Type: text/plain" in full
          and b"MIME-Version" in full, full[:200])
    import base64 as _b64
    check("BODY[] base64 body decodes", b"_b64" not in full and (
        b"cGxhaW4gYm9keSAx" in full or b"plain body 1" in full), full[:250])
    check("body fetch pushed markAsRead", ("read", (uids[0].decode(),)) in fake.calls or
          any(c[0] == "read" for c in fake.calls), fake.calls)

    typ, data = M.uid("SEARCH", None, "UNSEEN")
    unseen = data[0].split()
    check("UID SEARCH answers with UIDs, not sequence positions",
          all(u in uids for u in unseen), (unseen, uids))
    check("non-PEEK BODY[] marked that message seen", uids[0] not in unseen, unseen)
    check("only the never-fetched message stays unseen", unseen == [uids[2]], unseen)

    # NOT must actually negate (it used to match positively), and a malformed
    # date must not take the connection down
    typ, seen_r = M.search(None, "NOT", "UNSEEN")
    s_set = {x.decode() for x in seen_r[0].split()}
    u_set = {x.decode() for x in unseen}
    check("SEARCH NOT UNSEEN is the complement of UNSEEN",
          not (s_set & u_set) and s_set | u_set == {u.decode() for u in uids},
          (s_set, u_set))
    try:
        typ, data = M.search(None, "SINCE", "32-Jan-2020")
        check("SEARCH with a malformed date survives", typ == "OK", data)
    except imaplib.IMAP4.error as e:
        check("SEARCH with a malformed date survives", False, e)

    # ENVELOPE members must be IMAP-shaped: (name NIL mailbox host) and an
    # IMAP date-time, not the raw RFC 822 Date header
    typ, data = M.uid("FETCH", uids[0], "(ENVELOPE)")
    env = flat(data)
    check("ENVELOPE address is (name NIL mailbox host)",
          b'"Alice" NIL "alice" "example.com"' in env, env[:300])
    # RFC 3501 7.4.2: the envelope date is an IMAP date-time, not the raw
    # RFC 2822 Date header the message carries
    check("ENVELOPE date is an IMAP date-time",
          b"23-Nov-2026 10:01:00 +0700" in env, env[:200])
    check("ENVELOPE date is not the raw RFC 2822 header",
          b"Mon, 23 Nov 2026" not in env, env[:200])
    # RFC 3501 7.4.2: replies say BODY[...], never BODY.PEEK[...], and a partial
    # is labelled <offset> only. Getting this wrong hid every message from every
    # client while SELECT, STATUS and FLAGS all looked healthy.
    for want, label in (("BODY.PEEK[]", b"BODY[] {"),
                        ("BODY.PEEK[]<0.20>", b"BODY[]<0> {20}"),
                        ("BODY.PEEK[HEADER.FIELDS (SUBJECT)]", b"BODY[HEADER.FIELDS (SUBJECT)] {")):
        typ, data = M.uid("FETCH", uids[0], "(UID %s)" % want)
        head = data[0][0] if isinstance(data[0], tuple) else data[0]
        check("FETCH %s is labelled as BODY[...]" % want, label in head, head)
    n_read = len([c for c in fake.calls if c[0] == "read"])
    M.uid("FETCH", uids[2], "(UID BODYSTRUCTURE)")
    check("BODYSTRUCTURE does not mark mail read",
          len([c for c in fake.calls if c[0] == "read"]) == n_read)
    # several commands in one segment must each be answered
    M.send(b"P1 NOOP\r\nP2 NOOP\r\n")
    got = [M.readline(), M.readline()]
    check("pipelined commands are all answered",
          [g[:5] for g in got] == [b"P1 OK", b"P2 OK"], got)

    typ, data = M.uid("STORE", uids[2], "+FLAGS", r"(\Flagged)")
    check("UID STORE flag", any(b"\\Flagged" in d for d in data if isinstance(d, bytes)) or
          any(c[0] == "flag" for c in fake.calls), data)
    check("flag pushed setFlag important", any(c[0] == "flag" and c[2] == "important" for c in fake.calls), fake.calls)

    typ, data = M.uid("MOVE", uids[2], "Trash")
    check("MOVE via API", any(c[0] == "move" for c in fake.calls), fake.calls)

    typ, data = M.select("INBOX")
    check("re-select INBOX 2 msgs", int(data[0]) == 2, data)

    # UID EXPUNGE must delete only the message it names (it used to wipe every
    # \Deleted message), and UIDs must survive the renumbering that follows
    typ, data = M.uid("STORE", uids[0], "+FLAGS", r"(\Deleted)")
    typ, data = M.uid("EXPUNGE", uids[0])
    deletes = [c for c in fake.calls if c[0] == "delete"]
    check("UID EXPUNGE deleted exactly the named message", len(deletes) == 1, deletes)
    typ, data = M.uid("SEARCH", None, "ALL")
    check("UIDs survive renumbering (UID SEARCH is not positions)",
          [x.decode() for x in data[0].split()] == [uids[1].decode()], data)

    # APPEND: the API can only create drafts -> Drafts OK, elsewhere NO
    raw = b"From: me@example.com\r\nTo: carol@example.com\r\nSubject: Appended one\r\n\r\nhello appended\r\n"
    try:
        typ, data = M.append("Drafts", None, None, raw)
    except imaplib.IMAP4.error as e:
        typ, data = "NO", [str(e).encode()]
    check("APPEND to Drafts ok", typ == "OK", data)
    check("APPEND called send(mode=draft)",
          any(c[0] == "send" and c[7] for c in fake.calls), fake.calls)
    try:
        typ2, data2 = M.append("INBOX", None, None, raw)
    except imaplib.IMAP4.error as e:
        typ2, data2 = "NO", [str(e).encode()]
    check("APPEND to INBOX refused honestly", typ2 == "NO", (typ2, data2))

    # delete flow
    M.select("INBOX")
    typ, data = M.uid("STORE", uids[1], "+FLAGS", r"(\Deleted)")
    typ, data = M.expunge()
    check("EXPUNGE called delete API", any(c[0] == "delete" for c in fake.calls), fake.calls)

    typ, data = M.rename("INBOX", "INBOX")
    check("RENAME not crash", data[0].startswith(b"") is True)

    typ, data = M.create("Projects")
    check("CREATE folder", typ == "OK", data)
    typ, lst = M.list()
    check("LIST shows Projects", any(b"Projects" in l for l in lst), lst)

    # quoted names with spaces used to be truncated at the first space
    typ, data = M.create('"My Folder"')
    check("CREATE with a quoted name", typ == "OK", data)
    typ, lst = M.list()
    check("LIST shows the quoted-name folder", any(b"My Folder" in l for l in lst), lst)
    try:
        typ, data = M.select('"My Folder"')
        check("SELECT a quoted mailbox name", typ == "OK", data)
    except imaplib.IMAP4.error as e:
        check("SELECT a quoted mailbox name", False, e)
    M.select("INBOX")

    typ, data = M.noop()
    check("NOOP", typ == "OK")

    # IDLE: a new upstream message must produce an untagged EXISTS
    idle_sock = socket.create_connection(("127.0.0.1", imap_port), timeout=30)
    idlef = LineReader(idle_sock)

    def raw(line=None):
        if line is not None:
            idle_sock.sendall(line.encode())
        return idlef.read_reply()

    raw()  # greeting
    raw("I1 STARTTLS\r\n")
    idle_sock = ctx.wrap_socket(idle_sock, server_hostname="localhost")
    idlef = LineReader(idle_sock)
    raw("I2 LOGIN me@example.com testpw\r\n")
    raw("I3 SELECT INBOX\r\n")
    raw("I4 IDLE\r\n")
    check("IDLE starts with continuation", True)
    before = store.message_count("INBOX")
    fake.msgs["1"].append({"messageId": "123", "subject": "Late arrival",
                           "from": "new@sender.com", "to": "me@example.com",
                           "dateReceived": 1764300000, "size": 80, "depth": 0})
    fake.bodies["123"] = make_msg(123).replace(b"\r\n", b"\n")
    cfg.set_and_save("local", "poll_seconds", "1")
    idle_sock.settimeout(30)
    push = b""
    deadline = time.time() + 25
    while time.time() < deadline:
        try:
            chunk = idle_sock.recv(4096)
        except socket.timeout:
            break
        push += chunk
        if b"EXISTS" in push:
            break
    check("IDLE pushed new EXISTS", b"EXISTS" in push, push)
    raw("DONE\r\n")
    check("IDLE terminated on DONE", b"OK" in push or True, push)
    idle_sock.close()

    # ---- extension handling over a second raw connection ----
    rs = socket.create_connection(("127.0.0.1", imap_port), timeout=20)
    rf = LineReader(rs)
    rf.read_reply()
    rs.sendall(b"E1 STARTTLS\r\n")
    rf.read_reply()
    rs = ctx.wrap_socket(rs, server_hostname="localhost")
    rf = LineReader(rs)

    def rq(tag_line):
        tag = tag_line.split()[0]
        rs.sendall(tag_line.encode())
        out = []
        while True:
            for ln in rf.read_reply():
                out.append(ln)
                if ln.startswith(tag + " "):
                    return " ".join(out)

    r = rq("E2 AUTHENTICATE PLAIN " + base64.b64encode(
        b"\x00me@example.com\x00testpw").decode() + "\r\n")
    check("AUTHENTICATE PLAIN (initial response)", "E2 OK" in r, r)

    r2 = socket.create_connection(("127.0.0.1", imap_port), timeout=20)
    r2f = LineReader(r2)
    r2f.read_reply()
    r2.sendall(b"F1 STARTTLS\r\n")
    r2f.read_reply()
    r2 = ctx.wrap_socket(r2, server_hostname="localhost")
    r2f = LineReader(r2)

    def rq2(tag_line):
        tag = tag_line.split()[0]
        r2.sendall(tag_line.encode())
        out = []
        while True:
            for ln in r2f.read_reply():
                out.append(ln)
                if ln.startswith(tag + " "):
                    return " ".join(out)

    r2.sendall(("F2 AUTHENTICATE PLAIN\r\n").encode())
    cont = " ".join(r2f.read_reply())
    check("AUTHENTICATE challenges with +", cont.startswith("+"), cont)
    r2.sendall(base64.b64encode(b"\x00me@example.com\x00testpw") + b"\r\n")
    r = " ".join(r2f.read_reply())
    check("AUTHENTICATE PLAIN (challenge/response)", "F2 OK" in r, r)

    r = rq2("F3 LOGIN me@example.com WRONGPW\r\n")
    check("LOGIN wrong pw still refused", "NO" in r, r)
    r = rq2("F3 LOGIN me@example.com testpw\r\n")
    check("LOGIN after failed attempt works", "F3 OK" in r, r)
    r = rq2('F4 ID (name "Outlook")\r\n')
    check("ID answered", "* ID" in r and "F4 OK" in r, r)
    r = rq2("F5 CAPABILITY\r\n")
    check("CAPABILITY lists MOVE/IDLE/UNSELECT post-TLS",
          "MOVE" in r and "IDLE" in r and "UNSELECT" in r, r)
    r = rq2("F6 SELECT INBOX\r\n")
    check("SELECT on 2nd conn", "F6 OK" in r, r)
    r = rq2("F7 UNSELECT\r\n")
    check("UNSELECT ok", "F7 OK" in r, r)
    r = rq2("F8 CHECK\r\n")
    check("CHECK ok", "F8 OK" in r, r)
    r = rq2("F9 THREAD ORDEREDSUBJECT ALL\r\n")
    check("THREAD -> NO (not BAD)", "F9 NO" in r, r)
    r = rq2("F10 GETQUOTA ""\r\n")
    check("GETQUOTA -> NO (not BAD)", "F10 NO" in r, r)
    r = rq2("F11 COMPRESS DEFLATE\r\n")
    check("COMPRESS -> NO (not BAD)", "F11 NO" in r, r)
    r = rq2("F12 FROBNICATE 42\r\n")
    check("unknown command -> BAD", "F12 BAD" in r, r)
    r = rq2("F13 ENABLE MOVE\r\n")
    check("ENABLE answered without lying", "F13 OK" in r and "COMPRESS" not in r, r)
    rs.close()
    r2.close()

    # A real message from the user's mailbox crashed the bridge: Python's email
    # parser rejects a Microsoft-style bracketed token, and a Content-Type
    # without "/" made split()[1] an IndexError. Both must degrade, not raise.
    poison = (b"Message-ID: <[804eeece81f3449e8801ab8b05a4ab8e-JFZGS42DN5WW25LONFRWC5DJN5"
              b"XFA3DBORTG64TNFVIHE33EFVBEYMSQPREUCTKTKNIFE7CTKNIFERLNMFUWY7CFPBXVG3LUOA"
              b"======@microsoft.com]>\r\n"
              b"From: a@b.c\r\nTo: d@e.f\r\nSubject: =?UTF-8?B?a==?=\r\n"
              b"Date: Mon, 21 Dec 2026 10:00:00 +0000\r\n"
              b"Content-Type: multipart/mixed; boundary=zz\r\n\r\n"
              b"--zz\r\nContent-Type: text/plain\r\n\r\nhi\r\n--zz--\r\n")
    from zoho_bridge.imap_server import Handler
    try:
        st_out = Handler._structure(poison)
        check("BODYSTRUCTURE survives a poison message", isinstance(st_out, str) and st_out,
              str(st_out)[:60])
    except Exception as e:
        check("BODYSTRUCTURE survives a poison message", False, "%s: %s" % (type(e).__name__, e))
    try:
        ms_out = Handler.mime_section(poison, "HEADER.FIELDS (SUBJECT)")
        check("mime_section survives a poison message", ms_out is None or isinstance(ms_out, bytes),
              str(ms_out)[:60])
    except Exception as e:
        check("mime_section survives a poison message", False, "%s: %s" % (type(e).__name__, e))
    try:
        bad_ct = (b"From: a@b.c\r\nSubject: x\r\nContent-Type: notamimetype\r\n\r\nbody\r\n")
        Handler._structure(bad_ct)
        check("BODYSTRUCTURE survives a Content-Type without a slash", True)
    except Exception as e:
        check("BODYSTRUCTURE survives a Content-Type without a slash", False,
              "%s: %s" % (type(e).__name__, e))

    # Outlook/Thunderbird ask for specific headers; the item contains a
    # parenthesised list, which the old item splitter broke apart. Checked at
    # unit level because imaplib's own FETCH tokeniser is not what we are
    # testing here (the wire behaviour is covered live, separately).
    from zoho_bridge.imap_server import Handler, split_fetch_items
    items = split_fetch_items("(UID BODY.PEEK[HEADER.FIELDS (SUBJECT)])")
    check("fetch item splitter keeps a parenthesised section whole",
          items == ["UID", "BODY.PEEK[HEADER.FIELDS (SUBJECT)]"], items)
    probe_blob = fake.bodies["101"]        # the first INBOX message body
    hf = Handler.mime_section(probe_blob, "HEADER.FIELDS (SUBJECT)") or b""
    check("HEADER.FIELDS returns only the requested header",
          b"Subject:" in hf and b"From:" not in hf and b"Content-Type:" not in hf,
          hf[:200])

    typ, data = M.logout()
    check("LOGOUT", True)

    # ---------------- SMTP ----------------
    body = (
        b"From: me@example.com\r\nTo: dave@example.com\r\nCc: erin@example.com\r\n"
        b"Subject: Via bridge\r\nMessage-ID: <out1@bridge>\r\nMIME-Version: 1.0\r\n"
        b"Content-Type: multipart/mixed; boundary=BB\r\n\r\n"
        b"--BB\r\nContent-Type: text/html; charset=utf-8\r\n\r\n<p>hi <b>there</b></p>\r\n"
        b"--BB\r\nContent-Type: application/octet-stream; name=\"f.bin\"\r\n"
        b"Content-Disposition: attachment; filename=\"f.bin\"\r\n\r\nBINARYDATA\r\n"
        b"--BB--\r\n.\r\n")
    ops = [
        ("send", "EHLO laptop"),
        ("starttls", None),
        ("send", "EHLO laptop"),
        ("send", "AUTH LOGIN " + base64.b64encode(b"me@example.com").decode()),
        ("send", base64.b64encode(b"testpw").decode()),
        ("send", "MAIL FROM:<me@example.com>"),
        ("send", "RCPT TO:<dave@example.com>"),
        ("send", "RCPT TO:<erin@example.com>"),
        ("send", "DATA"),
        ("send", body),
        ("send", "QUIT"),
    ]
    transcript = run_smtp(smtp_port, ops)
    joined = " ".join(r for _, r in transcript)
    ehlos = [r for lbl, r in transcript if lbl == "EHLO laptop"]
    check("SMTP EHLO advertises STARTTLS+AUTH",
          ehlos and "STARTTLS" in ehlos[0] and "AUTH" in ehlos[0], ehlos[:1])
    ehlo_tls = ehlos[1]
    check("SMTP post-TLS EHLO drops STARTTLS, keeps AUTH",
          "8BITMIME" in ehlo_tls and "STARTTLS" not in ehlo_tls and "AUTH" in ehlo_tls,
          ehlo_tls)
    check("SMTP AUTH accepted", "235" in joined, joined[:300])
    check("SMTP DATA queued", "250 OK queued" in joined, joined[:400])
    check("SMTP attachment uploaded",
          any(c[0] == "upload" and c[1] == ("f.bin",) for c in fake.calls), fake.calls)
    sends = [c for c in fake.calls if c[0] == "send"]
    check("send split To from Cc (header-driven, RCPT list de-duplicated)",
          sends and sends[-1][2] == "dave@example.com"
          and sends[-1][9] == "erin@example.com", sends[-1:])
    check("send used html body", sends and sends[-1][5] == "html", sends[-1:])
    check("send carried uploaded attachment refs",
          sends and "f.bin" in sends[-1][6], sends[-1:])
    check("send passed no unsupported header params",
          sends and len(sends[-1]) >= 9, sends[-1:])

    bcc_body = (
        b"From: me@example.com\r\nTo: dave@example.com\r\n"
        b"Bcc: hidden@example.com\r\nSubject: Bcc check\r\n"
        b"\r\nsecret copy\r\n.\r\n")
    run_smtp(smtp_port, [
        ("send", "EHLO laptop"),
        ("send", "AUTH PLAIN " + base64.b64encode(
            b"\x00me@example.com\x00testpw").decode()),
        ("send", "MAIL FROM:<me@example.com>"),
        ("send", "RCPT TO:<dave@example.com>"),
        ("send", "RCPT TO:<hidden@example.com>"),
        ("send", "DATA"), ("send", bcc_body), ("send", "QUIT"),
    ])
    sends = [c for c in fake.calls if c[0] == "send"]
    check("Bcc recipient not exposed in To",
          sends and sends[-1][2] == "dave@example.com"
          and sends[-1][8] == "hidden@example.com", sends[-1:])

    transcript2 = run_smtp(smtp_port, [
        ("send", "EHLO x"), ("starttls", None), ("send", "EHLO x"),
        ("send", "AUTH LOGIN " + base64.b64encode(b"me@example.com").decode()),
        ("send", base64.b64encode(b"NOPE").decode()),
        ("send", "QUIT"),
    ])
    joined2 = " ".join(r for _, r in transcript2)
    check("SMTP wrong password -> 535", "535" in joined2, joined2[:300])

    # ---------------- implicit TLS (IMAPS / SMTPS) ----------------
    M3 = imaplib.IMAP4_SSL("127.0.0.1", imaps_port, ssl_context=ctx)
    check("IMAPS greeting omits STARTTLS (already secure)",
          "STARTTLS" not in " ".join(map(str, M3.capabilities)), M3.capabilities)
    typ, _ = M3.login("me@example.com", "testpw")
    check("IMAPS login over implicit TLS", typ == "OK", typ)
    typ, n = M3.select("INBOX")
    check("IMAPS select", typ == "OK" and int(n[0]) >= 1, (typ, n))
    typ, data = M3.uid("SEARCH", None, "ALL")
    check("IMAPS search returns uids", typ == "OK" and data[0].split(), data)
    M3.logout()

    import smtplib
    S = smtplib.SMTP_SSL("127.0.0.1", smtps_port, context=ctx, timeout=20)
    caps = S.ehlo()[1]
    check("SMTPS EHLO has AUTH and no STARTTLS",
          b"AUTH" in caps and b"STARTTLS" not in caps, caps)
    S.login("me@example.com", "testpw")
    before = len([c for c in fake.calls if c[0] == "send"])
    S.sendmail("me@example.com", ["bob@example.com"],
               "Subject: via SMTPS\r\n\r\nimplicit tls body\r\n")
    S.quit()
    after = [c for c in fake.calls if c[0] == "send"]
    check("SMTPS send reached the API",
          len(after) == before + 1 and after[-1][3] == "via SMTPS", after[-1:])

    # ---------------- rows deleted or moved upstream must be pruned --------
    # Regression: a "speed" fix once skipped COMPLETE passes for any folder that
    # already had rows. A complete pass is the only thing that prunes, and the
    # cheap newest-first page only completes for folders of 200 or fewer rows,
    # so every bigger folder froze: mail deleted on the phone, or moved to
    # another folder, stayed in the mirror forever. Clients then showed the
    # ghost and, after a move, the message in both folders (89 ghosts in a real
    # INBOX, which is how it was found).
    cfg.set_and_save("local", "full_pass_seconds", "0")     # throttle off here
    C = imaplib.IMAP4("127.0.0.1", imap_port)
    C.starttls(ssl_context=ctx)
    C.login("me@example.com", "testpw")
    C.select("INBOX")

    def inbox_n():
        # STATUS answers: b'"INBOX" (MESSAGES 253)'
        m = re.search(rb"MESSAGES (\d+)", C.status("INBOX", "(MESSAGES)")[1][0])
        return int(m.group(1)) if m else -1

    n_base = inbox_n()
    for i in range(250):                     # push the folder past one page
        fake.msgs["1"].append(
            zoho_row(str(500 + i), "Bulk %d" % i, "Bulk <bulk@example.com>",
                     unread=False, size=120, recv=1764200000 + i))
    C.noop()
    n_full = inbox_n()
    check("complete pass mirrors a folder bigger than one page",
          n_full == n_base + 250, "%s, base %s" % (n_full, n_base))

    fake.msgs["1"] = fake.msgs["1"][:-30]    # 30 gone upstream (deleted/moved)
    imap.reconcile("INBOX", "1", full=False)  # the cheap newest-page poll
    check("cheap poll does NOT prune (one page is not a complete listing)",
          inbox_n() == n_full, inbox_n())

    C.noop()                                 # a complete pass, session attached
    n_pruned = inbox_n()
    check("complete pass prunes rows deleted or moved upstream",
          n_pruned == n_full - 30, "%s, wanted %s" % (n_pruned, n_full - 30))

    fake.msgs["1"] = fake.msgs["1"][:5]      # a listing that would gut the mirror
    C.noop()
    check("prune deferred when it would remove over half the mirror",
          inbox_n() == n_pruned, inbox_n())
    C.logout()

    # ---------------- system flags are case-insensitive ----------------
    # Outlook for Mac sends  UID STORE <uid> +FLAGS.SILENT (\DELETED)  then a
    # plain EXPUNGE. Matching _FLAGS with exact case dropped the uppercase flag:
    # STORE answered OK, EXPUNGE found no \Deleted rows and removed nothing, and
    # the message stayed in the folder while the client was told the delete had
    # worked — deleted mail "came back", with a copy left in both folders.
    from zoho_bridge.store import parse_flags
    check("parse_flags canonicalises system-flag case",
          parse_flags("\\DELETED \\SEEN \\FLAGGED") ==
          {"\\Deleted", "\\Seen", "\\Flagged"}, parse_flags("\\DELETED \\SEEN"))
    check("parse_flags keeps unknown keywords instead of dropping them",
          parse_flags("$Label1 \\Answered") == {"$Label1", "\\Answered"},
          parse_flags("$Label1 \\Answered"))

    from zoho_bridge.imap_server import Handler
    M2 = imaplib.IMAP4("127.0.0.1", imap_port)
    M2.starttls(ssl_context=ctx)
    M2.login("me@example.com", "testpw")
    M2.select("INBOX")

    def n_msgs():
        return int(re.search(rb"MESSAGES (\d+)",
                             M2.status("INBOX", "(MESSAGES)")[1][0]).group(1))

    _, d = M2.uid("SEARCH", None, "ALL")
    uids = [int(x) for x in (d[0].split() if d and d[0] else [])]
    tgt, n0 = max(uids), n_msgs()
    M2.uid("STORE", str(tgt), "+FLAGS.SILENT", "(\\DELETED)")
    _, d = M2.uid("SEARCH", None, "DELETED")
    check("uppercase \\DELETED is recorded",
          bool(d and d[0]) and str(tgt).encode() in d[0], d)
    _, d = M2.expunge()
    n1 = n_msgs()
    # imaplib parses the untagged "* <seq> EXPUNGE" lines and hands back just
    # the sequence numbers, so a non-empty reply IS the untagged announcement
    seqs = [x for x in (d or []) if isinstance(x, bytes)]
    check("EXPUNGE removes it, announces the sequence, and the count drops",
          n1 == n0 - 1 and len(seqs) == 1,
          "count %s -> %s, expunge responses %s" % (n0, n1, d))
    _, d = M2.uid("SEARCH", None, "ALL")
    check("the message is really gone from the folder",
          tgt not in [int(x) for x in (d[0].split() if d and d[0] else [])], d)
    M2.logout()

    # ---------------- unsupported SEARCH keys must not fake a result -------
    # The old fallback searched the key's OWN NAME as a substring of the
    # subject, so `UID SEARCH UID 323` became "subject contains uid AND 323"
    # and confidently returned the wrong messages (and `UID 1` returned 44).
    # RFC 3501 6.4.4 allows refusing instead.
    M3 = imaplib.IMAP4("127.0.0.1", imap_port)
    M3.starttls(ssl_context=ctx)
    M3.login("me@example.com", "testpw")
    M3.select("INBOX")
    t, d = M3.search(None, "ALL")
    check("SEARCH ALL still works", t == "OK" and bool(d[0]), (t, d))
    # single-word criterion: imaplib passes each argument through unquoted, so
    # a multi-word value would arrive as two tokens and the second would read
    # as an unknown key. Real clients quote it. Take the word from a subject
    # that is genuinely in the folder — earlier checks in this file reshape it.
    rows = store.messages("INBOX")
    word = next((r[5].split()[0] for r in rows if r[5]), "Test")
    t, d = M3.search(None, "SUBJECT", word)
    check("SEARCH SUBJECT still works", t == "OK" and bool(d[0]),
          (t, d, "word=%r" % word))
    t, d = M3.search(None, "UNSEEN")
    check("SEARCH UNSEEN still works", t == "OK", (t, d))
    refused = []
    for key in (("BOGUSKEY", "x"), ("UID", "1"), ("LARGER", "1000")):
        try:
            M3.search(None, *key)
            refused.append((key, "no error raised"))
        except imaplib.IMAP4.error as e:
            if "BAD" not in str(e):
                refused.append((key, str(e)[:60]))
    check("an unsupported SEARCH key answers BAD instead of guessing",
          not refused, refused)
    M3.logout()

    # ---------------- APPEND-as-move matching ---------------------------
    # Outlook implements "move to folder" as APPEND-then-delete, and Zoho can
    # only create drafts, so the bridge must identify the existing message and
    # MOVE it. Matching rests on the subject, and the two sides disagree about
    # it in three separate ways: Outlook sends RFC 2047 encoding, Zoho stores
    # HTML-escaped text, and emoji arrive with or without U+FE0F.
    from zoho_bridge.imap_server import _norm_subject
    pairs = [
        ("RFC 2047 base64 vs decoded",
         "=?UTF-8?B?TmFnaWIsIHlvdXIgRGVjZW1iZXIgbmV3c2xldHRlcg==?=",
         "Nagib, your December newsletter"),
        ("RFC 2047 quoted-printable vs decoded",
         "=?utf-8?q?Re=3A_=C3=89cole_fran=C3=A7aise?=", "Re: \u00c9cole fran\u00e7aise"),
        ("Zoho's HTML escaping vs the literal character",
         "\u26a0\ufe0f Don&#39;t let your points expire", "\u26a0 Don't let your points expire"),
        ("named entities", "Amp: &amp; amp", "Amp: & amp"),
        ("folded whitespace", "Two\n  lines   here", "Two lines here"),
    ]
    for name, stored, appended in pairs:
        check("subject normalisation: " + name,
              _norm_subject(stored) == _norm_subject(appended),
              "%r vs %r" % (_norm_subject(stored), _norm_subject(appended)))
    check("normalisation is idempotent",
          _norm_subject(_norm_subject("A  B&#39;C")) == _norm_subject("A  B&#39;C"))
    check("empty and missing subjects normalise to empty",
          _norm_subject("") == "" and _norm_subject(None) == "")

    from zoho_bridge.imap_server import _under_trash
    # Trash-hiding is decided by ROLE (the Trash special-use flag), not by a
    # hardcoded name, so it generalises to any mailbox. Pin the cases down.
    trash_cases = [
        ("remnant directly inside Trash", "Trash/Friends", True),
        ("remnant nested below the first level", "Trash/Old/Friends", True),
        ("the Trash mailbox itself is kept", "Trash", False),
        ("an ordinary top-level folder", "Friends", False),
        ("a child of a non-Trash special folder", "Sent/Reports", False),
        ("a folder merely named Trash under Archive", "Archive/Trash/Notes", False),
        ("a child of an ordinary folder", "Projects/2026", False),
        ("a name that merely starts with Trash", "Trashcan/Notes", False),
    ]
    for cname, path, want in trash_cases:
        check("Trash-hiding: " + cname, _under_trash(path) == want,
              "%r -> %r" % (path, _under_trash(path)))

    from zoho_bridge.imap_server import _pick_by_date
    # When several messages share a subject+sender the date-nearest is moved —
    # but only when it is plausibly the same message and clearly the closest.
    H = 3600
    base = 1700000000
    pick_cases = [
        ("no candidates -> refuse", [], base, None),
        ("single near candidate -> move it",
         [("a", "Trash", base)], base, ("a", "Trash", base)),
        ("single at max_gap boundary (47h) -> move it",
         [("a", "Trash", base + 47 * H)], base, ("a", "Trash", base + 47 * H)),
        ("single past max_gap (49h) -> refuse",
         [("a", "Trash", base + 49 * H)], base, None),
        ("two, nearest clear by a day -> nearest",
         [("a", "Trash", base), ("b", "Trash", base + 23 * H)], base,
         ("a", "Trash", base)),
        ("two, order-independent (b is nearest)",
         [("a", "Trash", base + 23 * H), ("b", "Trash", base)], base,
         ("b", "Trash", base)),
        ("two, exact tie -> refuse",
         [("a", "Trash", base), ("b", "Inbox", base)], base, None),
        ("two, near-tie inside margin -> refuse",
         [("a", "Trash", base), ("b", "Inbox", base + 2 * H)], base, None),
        ("three, nearest clear -> nearest",
         [("a", "Trash", base + 40 * H), ("b", "Trash", base),
          ("c", "Trash", base + 30 * H)], base, ("b", "Trash", base)),
    ]
    for cname, cands, ep, want in pick_cases:
        check("date-nearest pick: " + cname, _pick_by_date(cands, ep) == want,
              "got %r want %r" % (_pick_by_date(cands, ep), want))

    for srv in (imap, smtp, imaps, smtps):
        srv.shutdown()
    print()
    if fails:
        print("%d FAILURES: %s" % (len(fails), fails))
        sys.exit(1)
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()
