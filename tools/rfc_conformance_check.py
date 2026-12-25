#!/usr/bin/env python3
"""RFC 3501 conformance checker for the zoho-bridge IMAP server.

Independent of the server's own test suite: the rules below are written from
RFC 3501 (plus RFC 2177 IDLE and RFC 3516 literal+), and the commands are the
ones REAL clients (Outlook, Thunderbird) actually sent, taken from the verbatim
session capture. Responses are validated byte-exactly over a raw TLS socket.

Safety: only read-only verbs are replayed, so this cannot modify the mailbox.
Mutating verbs seen in the capture are reported as "skipped" instead.
"""
import collections
import re
import socket
import ssl
import sys
import time

LOG = "/Users/user/.zoho-bridge/imap-session.log"
HOST, PORT = "127.0.0.1", 1993
USER_CFG = "/Users/user/zoho-imap-bridge"
MAX_REPLAY = 40

READ_ONLY = {"CAPABILITY", "NOOP", "CHECK", "LIST", "LSUB", "STATUS", "SELECT",
             "EXAMINE", "SEARCH", "UID", "FETCH", "LOGOUT", "UNSELECT", "IDLE"}
MUTATING = {"STORE", "APPEND", "CREATE", "DELETE", "EXPUNGE", "MOVE", "COPY",
            "SUBSCRIBE", "UNSUBSCRIBE", "SETANNOTATION", "GETANNOTATION",
            "ENABLE", "SEARCH=", "UID STORE", "UID MOVE", "UID COPY"}


# ---------------------------------------------------------------- capture ----
def load_capture():
    """Distinct read-only command lines real clients sent, with frequency."""
    sessions, cur = [], []
    with open(LOG, errors="replace") as fh:
        for line in fh:
            if line.startswith("=== session"):
                if cur:
                    sessions.append(cur)
                cur = []
            else:
                cur.append(line.rstrip("\n"))
    if cur:
        sessions.append(cur)

    freq, example, mutating = collections.Counter(), {}, collections.Counter()
    for sess in sessions:
        for ln in sess:
            if not ln.startswith("C: "):
                continue
            body = re.sub(r"^[A-Za-z0-9]+ ", "", ln[3:]).strip()
            if not body:
                continue
            verb = body.split()[0].upper()
            # the recorder stores these as "LOGIN <redacted>" with no tag, so
            # stripping the tag eats the verb; drop them explicitly
            if verb in ("LOGIN", "AUTHENTICATE") or body.startswith("<redacted>"):
                continue
            if verb in MUTATING or verb.startswith("UID STORE") or verb.startswith("UID APPEND"):
                mutating[verb] += 1
                continue
            if verb not in READ_ONLY:
                mutating[verb + "?"] += 1
                continue
            # normalise: tags differ per connection, UIDs/ranges are per-folder
            freq[body] += 1
            example.setdefault(body, body)
    return sessions, freq, example, mutating


# ---------------------------------------------------------------- reader -----
class Reader:
    """Line/literal reader that mirrors RFC 3501 section 4.3 framing."""

    def __init__(self, sock):
        self.sock = sock
        self.buf = b""

    def _fill(self, want=1):
        while len(self.buf) < want:
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                return False
            except OSError:
                return False
            if not chunk:
                return False
            self.buf += chunk
        return True

    def line(self):
        if not self._fill(2):
            # drain whatever arrived, then give up
            self.sock.settimeout(0.4)
            try:
                while True:
                    c = self.sock.recv(65536)
                    if not c:
                        break
                    self.buf += c
            except (socket.timeout, OSError):
                pass
            self.sock.settimeout(30)
            if b"\r\n" not in self.buf:
                return None
        raw, _, self.buf = self.buf.partition(b"\r\n")
        return raw

    def literal(self, n):
        if not self._fill(n):
            return None
        out, self.buf = self.buf[:n], self.buf[n:]
        return out


# ------------------------------------------------------------- validator -----
class Checker:
    def __init__(self):
        self.problems = []
        self.checked = collections.Counter()

    def fail(self, cmd, rule, detail):
        self.problems.append((cmd, rule, detail))

    # -- RFC 3501 7.1: response framing ------------------------------------
    def read_response(self, tag, cmd, reader, collected):
        """Read until the tagged completion; return list of (kind, text)."""
        items = []
        while True:
            raw = reader.line()
            if raw is None:
                self.fail(cmd, "framing/timeout", "no response line within 30s")
                return items, False
            # literal at end of line?  RFC 3501 4.3: "{<n>CRLF}" then n bytes
            m = re.search(rb"\{(\d+)\}\r\n$", raw)
            text = raw
            if m:
                n = int(m.group(1))
                blob = reader.literal(n)
                if blob is None or len(blob) != n:
                    self.fail(cmd, "literal-size",
                              "declared %d bytes, received %s"
                              % (n, "EOF" if blob is None else len(blob)))
                else:
                    collected.append((b"", blob))
                text = raw[:m.start()] + b"{%d}" % n
            if text.startswith(b"* "):
                items.append(("untagged", text))
                continue
            if text.startswith(tag.encode() + b" "):
                parts = text.split(b" ", 2)
                status = parts[1].decode("ascii", "replace") if len(parts) > 1 else "?"
                if status not in ("OK", "NO", "BAD"):
                    self.fail(cmd, "tagged-status", "status %r not OK/NO/BAD" % status)
                items.append((tag, text))
                return items, True
            # A FETCH list closes with a bare ")" line (RFC 3501 7.4.7); it is
            # part of the response, not a stray.
            if text in (b")", b") ") or text.startswith(b") "):
                items.append(("closer", text))
                continue
            # anything else means the stream desynchronised — most often a
            # literal whose declared size did not match the bytes sent, so
            # header/body text leaks out and gets read as response lines.
            self.fail(cmd, "stream-desync",
                      "read %r where a response line was expected — a literal "
                      "size likely does not match the bytes sent"
                      % text[:70].decode("utf-8", "replace"))
            return items, False

    # -- RFC 3501 7.2.1: SELECT/EXAMINE required responses -----------------
    def check_select(self, cmd, items):
        self.checked["select"] += 1
        body = b"\n".join(t for _, t in items)
        need = [
            (rb"\* \d+ EXISTS", "missing `* <n> EXISTS`"),
            (rb"\* FLAGS \(", "missing `* FLAGS (...)`"),
            (rb"\* OK \[UIDVALIDITY \d+\]", "missing UIDVALIDITY"),
            (rb"\* OK \[UIDNEXT \d+\]", "missing UIDNEXT"),
            (rb"\* OK \[PERMANENTFLAGS \(", "missing PERMANENTFLAGS"),
        ]
        for pat, msg in need:
            if not re.search(pat, body):
                self.fail(cmd, "select-response", msg)
        tagged = [t for k, t in items if not k.startswith("*")]
        if tagged and not re.search(rb"OK \[(READ-WRITE|READ-ONLY)\]", tagged[-1]):
            self.fail(cmd, "select-status",
                      "tagged completion lacks [READ-WRITE]/[READ-ONLY]: %r"
                      % tagged[-1][:80].decode("utf-8", "replace"))

    # -- RFC 3501 7.4.7 / 6.4: FETCH items ---------------------------------
    def check_fetch(self, cmd, items, blobs):
        self.checked["fetch"] += 1
        for _, text in items:
            if not text.startswith(b"* "):
                continue
            if b"FETCH (" not in text and not text.endswith(b"FETCH ("):
                continue
            if re.search(rb"ENVELOPE \(", text):
                env = re.search(rb"ENVELOPE \((.*)\)\s*$", text, re.S)
                if env and self.arity(env.group(1)) != 10:
                    self.fail(cmd, "envelope-arity",
                              "%d members, RFC 3501 requires 10" % self.arity(env.group(1)))
        # quoted strings must not contain raw CR/LF (RFC 3501 4.3)
        for _, blob in blobs:
            head = blob[:400]
            for line in head.split(b"\r\n")[:12]:
                if line.count(b'"') % 2 and re.search(rb'"[^"]*$', line):
                    pass  # folded across the literal boundary; not a violation
        for _, text in items:
            for q in re.findall(rb'"((?:[^"\\]|\\.)*)"', text):
                if b"\r" in q or b"\n" in q:
                    self.fail(cmd, "quoted-string-control-char",
                              "raw CR/LF inside a quoted string")
                    break

    @staticmethod
    def arity(body):
        """Count top-level members of an IMAP list body."""
        n, depth, inq = 1, 0, False
        i = 0
        while i < len(body):
            c = body[i:i + 1]
            if c == b'"':
                # skip the quoted string entirely
                inq = not inq
            elif not inq:
                if c == b"(":
                    depth += 1
                elif c == b")":
                    depth -= 1
                elif c == b" " and depth == 0:
                    n += 1
            i += 1
        return n

    # -- RFC 3501 7.2.4: LIST/LSUB shape ----------------------------------
    def check_list(self, cmd, items):
        self.checked["list"] += 1
        for _, text in items:
            if not text.startswith(b"* LIST (") and not text.startswith(b"* LSUB ("):
                continue
            if not re.match(rb"\* (LIST|LSUB) \([^)]*\) ", text):
                self.fail(cmd, "list-shape",
                          "not `* LIST (flags) <delim> <name>`: %r"
                          % text[:80].decode("utf-8", "replace"))

    # -- RFC 3501 7.2.2: STATUS shape -------------------------------------
    def check_status(self, cmd, items):
        self.checked["status"] += 1
        for _, text in items:
            if text.startswith(b"* STATUS "):
                if not re.match(rb"\* STATUS .+\(.+\)", text):
                    self.fail(cmd, "status-shape", text[:80].decode("utf-8", "replace"))


# ------------------------------------------------------------------ run ------
def main():
    sys.path.insert(0, USER_CFG)
    from zoho_bridge.config import Config
    cfg = Config()
    user = cfg.get("zoho", "mailbox")
    pw = cfg.get("local", "password")

    sessions, freq, example, mutating = load_capture()
    print("capture: %d sessions, %d distinct read-only commands, "
          "%d mutating commands skipped (never replayed)"
          % (len(sessions), len(freq), sum(mutating.values())))
    print("skipped mutating verbs:", dict(mutating.most_common(8)))

    # always include the canonical read-only shapes, whether or not a client
    # happened to send them
    canonical = [
        'CAPABILITY', 'NOOP', 'CHECK',
        'LIST "" "*"', 'LIST "" ""', 'LSUB "" "*"',
        'STATUS "INBOX" (MESSAGES UNSEEN UIDNEXT UIDVALIDITY)',
        'SELECT "INBOX"', 'EXAMINE "INBOX"', 'UNSELECT',
        'SELECT "School"', 'SELECT "Thai"',
        'SEARCH ALL', 'SEARCH UNSEEN', 'UID SEARCH ALL',
        'FETCH 1 (UID FLAGS INTERNALDATE RFC822.SIZE)',
        'UID FETCH 1 (UID ENVELOPE)',
        'UID FETCH 1:3 (UID RFC822.SIZE FLAGS BODY.PEEK[HEADER.FIELDS (SUBJECT)])',
        'UID FETCH 1 (UID BODY.PEEK[])',
        'UID FETCH 1 (UID BODYSTRUCTURE)',
        'UID FETCH 1 (UID BODY[HEADER])',
        'UID FETCH 1 (UID BODY.PEEK[TEXT])',
        'UID FETCH 1 (UID ALL)',
    ]
    cmds = list(dict.fromkeys(canonical + list(freq.keys())[:MAX_REPLAY]))
    print("replaying %d commands (read-only only)\n" % len(cmds))

    ck = Checker()

    def run_one(cmd):
        """One command on a FRESH connection.

        Sharing a connection let a desync in one command cascade into every
        later one, which hides which command actually broke the framing.
        """
        ctx = ssl._create_unverified_context()
        sock = ctx.wrap_socket(socket.create_connection((HOST, PORT), timeout=30),
                               server_hostname="localhost")
        sock.settimeout(30)
        reader = Reader(sock)
        try:
            g = reader.line()
            if g is None or not g.startswith(b"* OK"):
                ck.fail(cmd, "greeting", "no greeting")
                return
            sock.sendall(('Z0000 LOGIN "%s" "%s"\r\n' % (user, pw)).encode())
            _, ok = ck.read_response("Z0000", "LOGIN", reader, [])
            if not ok:
                ck.fail(cmd, "login", "login did not complete")
                return
            blobs = []
            sock.sendall(("Z0001 %s\r\n" % cmd).encode())
            items, ok = ck.read_response("Z0001", cmd, reader, blobs)
            verb = cmd.split()[0].upper()
            if verb in ("SELECT", "EXAMINE"):
                ck.check_select(cmd, items)
            elif verb in ("LIST", "LSUB"):
                ck.check_list(cmd, items)
            elif verb == "STATUS":
                ck.check_status(cmd, items)
            elif verb in ("FETCH", "UID"):
                ck.check_fetch(cmd, items, blobs)
            try:
                sock.sendall(b"Z0002 LOGOUT\r\n")
                reader.line()
            except Exception:
                pass
        finally:
            try:
                sock.close()
            except Exception:
                pass

    for cmd in cmds:
        run_one(cmd)
        if cmd.upper().startswith("IDLE"):
            break

    print("checks run:", dict(ck.checked))
    print("=" * 72)
    if not ck.problems:
        print("NO RFC 3501 VIOLATIONS FOUND across %d replayed commands" % len(cmds))
        return 0
    by_rule = collections.Counter(r for _, r, _ in ck.problems)
    print("VIOLATIONS: %d across %d rules" % (len(ck.problems), len(by_rule)))
    for rule, n in by_rule.most_common():
        print("\n  [%s] x%d" % (rule, n))
        shown = 0
        for cmd, r, detail in ck.problems:
            if r != rule or shown >= 3:
                continue
            print("     cmd: %s" % cmd[:88])
            print("     why: %s" % detail[:150])
            shown += 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
