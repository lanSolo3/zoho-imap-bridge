"""End-to-end smoke test of the CLI entry point with a stubbed Zoho client.

Proves the real `python -m zoho_bridge.main` path works: config load, cert
generation, account validation, both servers binding, and a client doing
IMAP SELECT/FETCH + an SMTP send round-trip.
"""
import base64
import os
import shutil
import socket
import ssl
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from zoho_bridge.config import Config

exec(open(os.path.join(HERE, "test_protocol.py")).read().split("def main():")[0])


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def main():
    tmp = os.path.join(HERE, "tmp-smoke")
    os.makedirs(tmp, exist_ok=True)
    cfg_path = os.path.join(tmp, "config.ini")
    for junk in (cfg_path, os.path.join(tmp, "bridge.db")):
        if os.path.exists(junk):
            os.remove(junk)
    cfg = Config(cfg_path)
    cfg.set_and_save("zoho", "client_id", "stub")
    cfg.set_and_save("zoho", "client_secret", "stub")
    cfg.set_and_save("zoho", "refresh_token", "stub")
    cfg.set_and_save("zoho", "mailbox", "me@example.com")
    cfg.set_and_save("local", "password", "smtppw")
    cfg.set_and_save("cert", "key", os.path.join(tmp, "k.pem"))
    cfg.set_and_save("cert", "cert", os.path.join(tmp, "c.pem"))
    imap_port, smtp_port = free_port(), free_port()
    imaps_port, smtps_port = free_port(), free_port()
    cfg.set_and_save("local", "imap_port", str(imap_port))
    cfg.set_and_save("local", "smtp_port", str(smtp_port))
    cfg.set_and_save("local", "imaps_port", str(imaps_port))
    cfg.set_and_save("local", "smtps_port", str(smtps_port))

    ctx = ssl._create_unverified_context()
    fake = FakeZoho()
    import zoho_bridge.main as M
    M.ZohoClient = lambda cfg, log=None: fake

    argv = sys.argv
    sys.argv = ["main", "--config", cfg_path]
    thread = threading.Thread(target=M.main, daemon=True)
    thread.start()

    # wait for both listeners
    deadline = time.time() + 20
    up = False
    while time.time() < deadline:
        try:
            for p, tls in ((imap_port, False), (smtp_port, False),
                           (imaps_port, True), (smtps_port, True)):
                s = socket.create_connection(("127.0.0.1", p), timeout=2)
                if tls:      # plain probe would just log a failed TLS handshake
                    s = ctx.wrap_socket(s, server_hostname="localhost")
                s.close()
            up = True
            break
        except OSError:
            time.sleep(0.3)
    sys.argv = argv
    assert up, "bridge servers never came up"

    import imaplib
    M2 = imaplib.IMAP4("127.0.0.1", imap_port)
    M2.starttls(ssl_context=ctx)
    typ, _ = M2.login("me@example.com", "smtppw")
    assert typ == "OK", typ
    typ, n = M2.select("INBOX")
    assert typ == "OK" and int(n[0]) == 3, (typ, n)
    typ, data = M2.uid("SEARCH", None, "ALL")
    uids = data[0].split()
    typ, data = M2.uid("FETCH", uids[0], "(UID BODY.PEEK[HEADER])")
    blob = b"".join(x if isinstance(x, bytes) else b"".join(x) for x in data
                    if not isinstance(x, str))
    assert b"Subject" in blob, blob[:120]
    M2.logout()

    # SMTP via the real listener
    sock = socket.create_connection(("127.0.0.1", smtp_port), timeout=15)
    f = LineReader(sock)
    f.read_reply()
    sock.sendall(b"EHLO x\r\n")
    f.read_reply()
    sock.sendall(b"STARTTLS\r\n")
    f.read_reply()
    sock = ctx.wrap_socket(sock, server_hostname="localhost")
    f = LineReader(sock)
    sock.sendall(b"EHLO x\r\n")
    f.read_reply()
    sock.sendall(("AUTH PLAIN " + base64.b64encode(
        b"\0me@example.com\0smtppw").decode() + "\r\n").encode())
    reply = " ".join(f.read_reply())
    assert "235" in reply, reply
    for cmd in (b"MAIL FROM:<me@example.com>\r\n", b"RCPT TO:<who@example.com>\r\n"):
        sock.sendall(cmd)
        f.read_reply()
    sock.sendall(b"DATA\r\n")
    f.read_reply()
    sock.sendall(b"From: me@example.com\r\nTo: who@example.com\r\nSubject: smoke\r\n"
                 b"\r\nhello from the CLI smoke test\r\n.\r\n")
    reply = " ".join(f.read_reply())
    assert "250" in reply, reply
    sock.sendall(b"QUIT\r\n")
    sent = [c for c in fake.calls if c[0] == "send"]
    assert sent and sent[-1][3] == "smoke", sent

    # implicit TLS path (what Outlook for Mac uses)
    M3 = imaplib.IMAP4_SSL("127.0.0.1", imaps_port, ssl_context=ctx)
    M3.login("me@example.com", "smtppw")
    typ, n = M3.select("INBOX")
    assert typ == "OK" and int(n[0]) == 3, (typ, n)
    assert "STARTTLS" not in " ".join(str(c) for c in M3.capabilities), M3.capabilities
    M3.logout()

    import smtplib
    S = smtplib.SMTP_SSL("127.0.0.1", smtps_port, context=ctx, timeout=15)
    assert b"AUTH" in S.ehlo()[1]
    S.login("me@example.com", "smtppw")
    n_before = len([c for c in fake.calls if c[0] == "send"])
    S.sendmail("me@example.com", ["who@example.com"],
               "Subject: via SMTPS\r\n\r\nbody\r\n")
    S.quit()
    sent = [c for c in fake.calls if c[0] == "send"]
    assert len(sent) == n_before + 1 and sent[-1][3] == "via SMTPS", sent[-1:]

    print("CLI SMOKE TEST PASSED — IMAP+IMAPS read, SMTP+SMTPS send through "
          "python -m zoho_bridge.main (%d/%d/%d/%d)"
          % (imap_port, smtp_port, imaps_port, smtps_port))


def test_first_run_without_credentials():
    """A fresh Mac has no ~/.zoho-bridge yet: `python -m zoho_bridge.main` must
    explain what to do, not dump a traceback."""
    import subprocess, tempfile
    home = tempfile.mkdtemp(prefix="fresh-home-")
    env = dict(os.environ, HOME=home)
    r = subprocess.run([sys.executable, "-m", "zoho_bridge.main"], cwd=ROOT,
                       capture_output=True, text=True, env=env, timeout=60)
    out = r.stdout + r.stderr
    assert r.returncode == 1, (r.returncode, out[:400])
    assert "Traceback" not in out, out[:400]
    assert "Missing Zoho OAuth credentials" in out, out[:400]
    assert "zoho_bridge.auth" in out, out[:400]
    print("FIRST-RUN UX OK — no traceback, prints the bootstrap command")
    shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    test_first_run_without_credentials()
    main()
