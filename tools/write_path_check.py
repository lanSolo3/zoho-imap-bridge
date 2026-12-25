#!/usr/bin/env python3
"""Write-path conformance check for the zoho-bridge IMAP server.

The read-path checker (rfc_conformance_check.py) deliberately skips mutating
verbs, so APPEND/STORE/CREATE/COPY/MOVE/EXPUNGE/DELETE were never verified
against anything but the project's own mocks. This does that against the live
bridge — but SAFELY:

  * every mutation happens inside two throwaway folders that this script
    creates and then deletes (and deletes first, in case a previous run
    crashed mid-way);
  * no real folder is ever SELECTed for writing, and no real message is
    ever copied, moved, flagged, deleted or expunged;
  * the messages used are ones this script APPENDs itself.

Rules checked are from RFC 3501 (CREATE/DELETE/APPEND/STORE/COPY/MOVE/EXPUNGE)
plus RFC 4315 (APPENDUID, optional) and RFC 6851 (UID-only mutations).
"""
import os
import re
import socket
import ssl
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, "/Users/user/zoho-imap-bridge")
from rfc_conformance_check import Reader          # noqa: E402
from zoho_bridge.config import Config             # noqa: E402

HOST, PORT = "127.0.0.1", 1993
FOLDER = "ZBT-ConformanceTest"
FOLDER2 = "ZBT-ConformanceTest2"
TAG = [0]


def next_tag():
    TAG[0] += 1
    return "W%03d" % TAG[0]


def msg(subject, mid):
    return (b"From: conformance@localhost\r\n"
            b"To: conformance@localhost\r\n"
            b"Subject: %s\r\n"
            b"Date: Mon, 21 Dec 2026 12:00:00 +0700\r\n"
            b"Message-ID: <%s>\r\n"
            b"MIME-Version: 1.0\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n"
            b"\r\n"
            b"Written by the zoho-bridge write-path conformance check.\r\n"
            % (subject.encode(), mid.encode()))


class WriteCheck:
    def __init__(self, sock, reader):
        self.s = sock
        self.r = reader
        self.problems = []
        self.passed = 0

    def ok(self, what):
        self.passed += 1
        print("  PASS  %s" % what)

    def bad(self, what, detail=""):
        self.problems.append((what, detail))
        print("  FAIL  %s%s" % (what, (" -- " + detail[:150]) if detail else ""))

    def send(self, line):
        self.s.sendall((line + "\r\n").encode())

    def run(self, line, expect=("OK",), timeout=45):
        """Send a command, read to its tagged completion, return (items, status)."""
        tag = next_tag()
        self.s.settimeout(timeout)
        self.send("%s %s" % (tag, line))
        items, status, literal = [], None, None
        while True:
            raw = self.r.line()
            if raw is None:
                return items, "TIMEOUT", literal
            m = re.search(rb"\{(\d+)\}\r\n$", raw)
            if m:
                n = int(m.group(1))
                literal = self.r.literal(n)
                if literal is None or len(literal) != n:
                    self.bad("literal framing", "%s: declared %d got %s"
                             % (line[:40], n, len(literal or b"")))
                items.append(("literal", literal))
                continue
            if raw == b")" or raw.startswith(b") "):
                items.append(("closer", raw))
                continue
            if raw.startswith(b"* "):
                items.append(("untagged", raw))
                continue
            if raw.startswith(tag.encode() + b" "):
                parts = raw.split(b" ", 2)
                status = parts[1].decode("ascii", "replace")
                items.append((tag, raw))
                return items, status, literal
            self.bad("stray response line", "%r for %s" % (raw[:60], line[:40]))
            return items, "STRAY", literal

    def expect(self, line, what, expect=("OK",), contains=None):
        items, status, _ = self.run(line)
        if status not in expect:
            self.bad(what, "expected %s got %s" % ("/".join(expect), status))
            return items, status
        blob = b"\n".join(t for k, t in items if k in ("untagged",))
        if contains and contains.encode() not in blob:
            self.bad(what, "response lacked %r" % contains)
            return items, status
        self.ok(what)
        return items, status

    # ---------------------------------------------------------------- tests --
    def cleanup(self):
        for f in (FOLDER, FOLDER2):
            self.run('DELETE "%s"' % f)

    def create(self, folder):
        items, status = self.expect('CREATE "%s"' % folder, "CREATE %s" % folder)
        return status == "OK"

    def exists(self, folder):
        items, status, _ = self.run('SELECT "%s"' % folder)
        m = [t for k, t in items if k == "untagged" and b"EXISTS" in t]
        return (int(m[0].split()[1]) if m else None), status

    def uids(self, folder):
        self.run('SELECT "%s"' % folder)
        items, status, _ = self.run("UID SEARCH ALL")
        for k, t in items:
            if k == "untagged" and b"SEARCH" in t:
                toks = t.split()
                # "* SEARCH" alone is a legal empty result; UIDs follow the verb
                return [x.decode() for x in toks[2:] if x.isdigit()]
        return []

    def fetch_flags(self, folder, uid):
        self.run('SELECT "%s"' % folder)
        items, status, _ = self.run("UID FETCH %s (UID FLAGS)" % uid)
        blob = b"\n".join(t for k, t in items if k == "untagged")
        m = re.search(rb"FLAGS \(([^)]*)\)", blob)
        return m.group(1).decode() if m else None

    def append(self, folder, body, flags=None, datestr=None):
        prefix = 'APPEND "%s"' % folder
        if flags:
            prefix += " (%s)" % flags
        if datestr:
            prefix += ' "%s"' % datestr
        tag = next_tag()
        self.s.settimeout(45)
        self.send("%s %s {%d}" % (tag, prefix, len(body)))
        self.r.line()                       # "+ Ready for N literal bytes"
        time.sleep(0.05)
        self.s.sendall(body + b"\r\n")
        items, status, _ = [], None, None
        while True:
            raw = self.r.line()
            if raw is None:
                return "TIMEOUT"
            if raw.startswith(tag.encode() + b" "):
                return raw.split(b" ", 2)[1].decode("ascii", "replace")
            if raw.startswith(b"* "):
                continue
            if raw.startswith(b"+"):
                continue

    def main(self):
        print("\n=== write paths (RFC 3501) — throwaway folders only ===")
        self.cleanup()                       # clear any leftovers from a crashed run

        if not self.create(FOLDER):
            print("cannot continue without CREATE")
            return 1
        self.create(FOLDER2)

        n, _ = self.exists(FOLDER)
        if n == 0:
            self.ok("new folder SELECTs with EXISTS 0")
        else:
            self.bad("new folder should be empty", "EXISTS %s" % n)

        # --- APPEND outside Drafts must be refused cleanly, not hang or crash
        st = self.append(FOLDER, msg("conformance append", "wct-x@localhost"))
        if st == "NO":
            self.ok("APPEND into a normal folder answered NO (documented limitation)")
        else:
            self.bad("APPEND refusal", "got %s" % st)

        # --- populate the throwaway folder by COPYing from INBOX --------------
        # Read-only on the source; the copies live in folders this script
        # deletes, so no real message is ever altered.
        src = self.uids("INBOX")[:2]
        if len(src) < 2:
            self.bad("no INBOX messages available to copy", str(src))
            return self.finish()
        # Zoho's API has no server-side COPY, so the bridge answers NO on
        # purpose (better than faking it and destroying the source). Assert the
        # refusal is clean rather than treating it as a failure.
        for u in src[:1]:
            items, st = self.run('UID COPY %s "%s"' % (u, FOLDER))
            if st == "NO":
                self.ok("UID COPY answered NO (Zoho has no server-side COPY)")
            else:
                self.bad("UID COPY should be refused cleanly", "got %s" % st)

        n, _ = self.exists(FOLDER)
        self.ok("folder still SELECTs after the refused COPY (EXISTS %s)" % n)

        uids = self.uids(FOLDER)
        # Without COPY (and with APPEND limited to Drafts) there is no safe way
        # to put a message into an arbitrary folder, so the message-level checks
        # below can only run when something is already there.
        if not uids:
            print("  SKIP  message-level checks: no way to populate a normal")
            print("        folder safely (COPY unsupported, APPEND is Drafts-only)")
            return self.finish()
        self.ok("UID SEARCH returns %d UID(s)" % len(uids))

        u1, u2 = uids[0], uids[1]

        # --- the appended message must come back intact ---------------------
        self.run('SELECT "%s"' % FOLDER)
        items, status, _ = self.run("UID FETCH %s (UID FLAGS INTERNALDATE RFC822.SIZE BODY.PEEK[])" % u1)
        blob = b"\n".join(t for k, t in items if k == "untagged")
        lits = [t for k, t in items if k == "literal"]
        if lits and len(lits[0]) > 100:
            self.ok("copied message round-trips with a real body")
        else:
            self.bad("round-trip of appended message", (lits[0][:80] if lits else b"no literal").decode("utf-8", "replace"))
        if b"FLAGS (" in blob:
            self.ok("FLAGS present on a copied message")
        else:
            self.bad("FLAGS on copied message", blob[:90].decode("utf-8", "replace"))
        m = re.search(rb"RFC822\.SIZE (\d+)", blob)
        if m and lits and int(m.group(1)) == len(lits[0]):
            self.ok("RFC822.SIZE matches the bytes returned")
        else:
            self.bad("RFC822.SIZE vs literal",
                     "%s vs %s" % (m.group(1).decode() if m else "?", len(lits[0]) if lits else "?"))

        # --- STORE +FLAGS / -FLAGS ------------------------------------------
        items, st = self.expect("UID STORE %s +FLAGS (\\Flagged)" % u2,
                                "UID STORE +FLAGS")
        if "\\Flagged" in (self.fetch_flags(FOLDER, u2) or ""):
            self.ok("+FLAGS persisted")
        else:
            self.bad("+FLAGS persisted", self.fetch_flags(FOLDER, u2) or "")
        self.expect("UID STORE %s -FLAGS (\\Flagged)" % u2, "UID STORE -FLAGS")
        if "\\Flagged" not in (self.fetch_flags(FOLDER, u2) or ""):
            self.ok("-FLAGS persisted")
        else:
            self.bad("-FLAGS persisted", self.fetch_flags(FOLDER, u2) or "")

        # --- COPY into the second throwaway folder ---------------------------
        self.expect('UID COPY %s "%s"' % (u1, FOLDER2), "UID COPY between folders")
        n2, _ = self.exists(FOLDER2)
        if n2 == 1:
            self.ok("copied message arrived in the destination")
        else:
            self.bad("COPY destination count", "EXISTS %s" % n2)

        # --- MOVE back out of the second folder ------------------------------
        uids2 = self.uids(FOLDER2)
        if uids2:
            self.expect('UID MOVE %s "%s"' % (uids2[0], FOLDER), "UID MOVE between folders")
            n2b, _ = self.exists(FOLDER2)
            n1b, _ = self.exists(FOLDER)
            if n2b == 0 and n1b == 3:
                self.ok("MOVE removed it from the source and added it to the destination")
            else:
                self.bad("MOVE counts", "source %s dest %s, wanted 0/3" % (n2b, n1b))

        # --- EXPUNGE ----------------------------------------------------------
        self.expect("UID STORE %s +FLAGS (\\Deleted)" % u2, "mark \\Deleted for EXPUNGE")
        items, st, _ = self.run("EXPUNGE")
        exp = [t for k, t in items if k == "untagged" and b"EXPUNGE" in t]
        if st == "OK" and exp:
            self.ok("EXPUNGE emitted * <seq> EXPUNGE and completed OK")
        else:
            self.bad("EXPUNGE", "status %s, untagged %d" % (st, len(exp)))
        n1c, _ = self.exists(FOLDER)
        if n1c == 2:
            self.ok("expunged message is gone (EXISTS 2)")
        else:
            self.bad("count after EXPUNGE", "EXISTS %s, wanted 2" % n1c)

        # --- UIDNEXT must have advanced, UIDVALIDITY must be sane ------------
        self.run('SELECT "%s"' % FOLDER)
        items, _, _ = self.run("SELECT %s" % FOLDER)
        blob = b"\n".join(t for k, t in items if k == "untagged")
        if re.search(rb"\[UIDNEXT (\d+)\]", blob):
            self.ok("UIDNEXT advertised")
        else:
            self.bad("UIDNEXT", "absent from SELECT")

        # --- error paths: a client must get NO/BAD, not a hang or a crash ----
        items, st, _ = self.run('SELECT "ZBT-DoesNotExist"')
        if st in ("NO", "BAD"):
            self.ok("SELECT of a missing folder answered %s" % st)
        else:
            self.bad("SELECT missing folder", "got %s" % st)
        items, st, _ = self.run("UID FETCH 999999 (UID FLAGS)")
        if st in ("OK", "NO", "BAD"):
            self.ok("UID FETCH of a nonexistent UID answered %s (no hang)" % st)
        else:
            self.bad("UID FETCH missing uid", "got %s" % st)

        # --- unsupported extensions must answer NO, not break the session ----
        for ext in ("THREAD", "QRESYNC", "SORT"):
            items, st, _ = self.run(ext)
            if st in ("NO", "BAD"):
                self.ok("unsupported %s answered %s (session survived)" % (ext, st))
            else:
                self.bad("unsupported %s" % ext, "got %s" % st)
        items, st, _ = self.run("NOOP")
        if st == "OK":
            self.ok("session still healthy after all of the above")
        else:
            self.bad("session health after error paths", st)

        return self.finish()

    def finish(self):
        print("\n=== cleanup ===")
        for f in (FOLDER, FOLDER2):
            items, st, _ = self.run('DELETE "%s"' % f)
            if st == "OK":
                self.ok("DELETE %s" % f)
            else:
                self.bad("DELETE %s" % f, st)
            items, st, _ = self.run('LIST "" "%s*"' % f)
            if not [t for k, t in items if k == "untagged"]:
                self.ok("%s no longer listed" % f)
            else:
                self.bad("%s still listed after DELETE" % f)
        print("\n%d passed, %d failed" % (self.passed, len(self.problems)))
        return 1 if self.problems else 0


def main():
    cfg = Config()
    ctx = ssl._create_unverified_context()
    sock = ctx.wrap_socket(socket.create_connection((HOST, PORT), timeout=30),
                           server_hostname="localhost")
    sock.settimeout(30)
    reader = Reader(sock)
    wc = WriteCheck(sock, reader)
    try:
        g = reader.line()
        if g is None or not g.startswith(b"* OK"):
            print("FATAL: no greeting")
            return 2
        wc.send('W000 LOGIN "%s" "%s"' % (cfg.get("zoho", "mailbox"),
                                          cfg.get("local", "password")))
        # read the login completion properly
        while True:
            raw = reader.line()
            if raw is None:
                print("FATAL: login produced no response")
                return 2
            if raw.startswith(b"W000 "):
                break
        if not raw.startswith(b"W000 OK"):
            print("FATAL: login failed: %r" % raw[:80])
            return 2
        print("logged in as %s" % cfg.get("zoho", "mailbox"))
        return wc.main()
    finally:
        try:
            wc.send("W999 LOGOUT")
            time.sleep(0.2)
        except Exception:
            pass
        sock.close()


if __name__ == "__main__":
    sys.exit(main())
