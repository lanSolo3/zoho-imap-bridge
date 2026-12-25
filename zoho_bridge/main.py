"""Entry point: runs the IMAP and SMTP bridge servers on localhost."""
import argparse
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from zoho_bridge import __version__                        # noqa: E402
from zoho_bridge.config import Config                      # noqa: E402
from zoho_bridge.api import ZohoClient, account_address    # noqa: E402
from zoho_bridge.store import Store                        # noqa: E402
from zoho_bridge.imap_server import Server                 # noqa: E402
from zoho_bridge.smtp_server import SmtpServer             # noqa: E402
from zoho_bridge.localcert import ensure_cert, macos_trust_hint  # noqa: E402


def log(msg):
    print("[%s]" % __import__("time").strftime("%H:%M:%S"), msg, flush=True)


def selftest(cfg, client):
    """Validate credentials against the live API and show the payload shapes
    the bridge parsed (helpful when a Zoho region returns different key names)."""
    accts = client.accounts()
    print("accounts: %d" % len(accts))
    for i, a in enumerate(accts):
        print("  -", account_address(a) or "(no address field found)", "accountId=",
              a.get("accountId") or a.get("id"))
        if i == 0:      # the shape Zoho actually returned, for diagnosis
            print("    keys:", sorted(a.keys()))
            print("    raw :", json.dumps(a)[:500])
    aid = client.account_id()
    print("selected accountId:", aid, "region:", client.region)
    folders = client.folders()
    print("folders: %d" % len(folders))
    for f in folders:
        print("  -", f.get("folderName") or f.get("name"), "id=",
              f.get("folderId") or f.get("id"))
    inbox = None
    for f in folders:
        if (f.get("folderName") or f.get("name") or "").upper() == "INBOX":
            inbox = str(f.get("folderId") or f.get("id"))
    if not inbox:
        print("no INBOX folder found; stopping")
        return 1
    msgs, total = client.message_view(inbox, start=1, limit=3)
    print("INBOX total=%s, sample=%d  (Zoho's List Emails API returns a bare array"
          " with no total, so the bridge pages until a short page)"
          % (total, len(msgs)))
    for m in msgs[:1]:
        print("  message keys:", sorted(m.keys()))
        print("  subject=%r from=%r date=%r size=%r" % (
            m.get("subject"), Store._addr(m, "from"),
            m.get("receivedTime") or m.get("sentDateInGMT"), m.get("size")))
        zmid = str(m.get("messageId") or m.get("id"))
        try:
            blob = client.original_message(zmid)
            print("  originalmessage: %d bytes, first line: %r"
                  % (len(blob), blob.split(b"\n", 1)[0][:70]))
        except Exception as e:
            print("  !! originalmessage failed: %s" % e)
    if "--writes" in sys.argv or WRITE_CHECK[0]:
        rc = selftest_writes(client)
        if rc:
            return rc
    print("\nSelf-test OK — run `python3 -m zoho_bridge.main` to start the bridge.")
    return 0


WRITE_CHECK = [False]


def selftest_writes(client):
    """Exercise the mutating endpoints on one throwaway draft, then remove it.

    Only touches a message this function created, so it is safe to run against
    a real mailbox: send(mode=draft) -> list -> markAsRead/markAsUnread ->
    setFlag/setFlag(flag_not_set) -> DELETE.
    """
    print("\n--- write checks (on a draft we create and delete) ---")
    drafts = None
    for f in client.folders():
        if str(f.get("folderName") or f.get("name") or "").strip().lower() in (
                "drafts", "draft"):
            drafts = str(f.get("folderId") or f.get("id"))
            break
    if not drafts:
        print("  !! no Drafts folder found; skipping write checks")
        return 0
    me = client.cfg.get("zoho", "mailbox").strip() or (
        (client.accounts()[0].get("username") or "") if client.accounts() else "me@example.com")
    subject = "zoho-bridge self-test (safe to delete)"
    try:
        res = client.send(me, me, subject, "bridge write-path check", save_draft=True)
        print("  send(mode=draft): %s" % json.dumps(res)[:160])
    except Exception as e:
        print("  !! send(mode=draft) failed: %s" % e)
        return 1
    mid = None
    for _ in range(3):                     # drafts can take a moment to appear
        msgs, _total = client.message_view(drafts, start=1, limit=50)
        for m in msgs:
            if str(m.get("subject") or "").strip() == subject:
                mid = str(m.get("messageId") or m.get("id"))
                break
        if mid:
            break
        time.sleep(2)
    if not mid:
        print("  !! draft not visible in the Drafts listing (check webmail); "
              "list keys were: %s" % (sorted(msgs[0].keys()) if msgs else "empty"))
        return 1
    print("  draft found: messageId=%s" % mid)
    for label, fn in (("markAsRead", lambda: client.mark_read([mid])),
                      ("markAsUnread", lambda: client.mark_unread([mid])),
                      ("setFlag important", lambda: client.set_flag([mid], "important")),
                      ("setFlag flag_not_set", lambda: client.set_flag([mid], "flag_not_set"))):
        try:
            fn()
            print("  %s: ok" % label)
        except Exception as e:
            print("  !! %s failed: %s" % (label, e))
            return 1
    try:
        client.delete(drafts, mid)
        print("  DELETE: ok (draft removed)")
    except Exception as e:
        print("  !! DELETE failed: %s — remove the draft manually" % e)
        return 1
    print("  write checks passed")
    return 0


def main():
    ap = argparse.ArgumentParser(description="Zoho Mail API <-> IMAP/SMTP bridge")
    ap.add_argument("--config", default=None)
    ap.add_argument("--imap-port", type=int, default=None)
    ap.add_argument("--smtp-port", type=int, default=None)
    ap.add_argument("--imaps-port", type=int, default=None)
    ap.add_argument("--smtps-port", type=int, default=None)
    ap.add_argument("--selftest", action="store_true",
                    help="check credentials/folders against the live API and exit")
    ap.add_argument("--writes", action="store_true",
                    help="with --selftest: also exercise send/flag/read/delete on "
                         "a throwaway draft")
    ap.add_argument("--version", action="version",
                    version="zoho-imap-bridge " + __version__)
    args = ap.parse_args()

    cfg = Config(args.config)
    if not cfg.get("zoho", "refresh_token") or not cfg.get("zoho", "client_id"):
        print("Missing Zoho OAuth credentials in", cfg.path)
        print("Run the bootstrap first:  python3 -m zoho_bridge.auth "
              "--client-id <id> --browser   (it asks for the client secret)")
        sys.exit(1)

    key, crt = ensure_cert(*cfg.cert_paths())
    if not args.selftest:
        print("TLS cert: %s" % crt)
        print(macos_trust_hint(crt))

    store = Store(cfg.db_path(), log=log)
    client = ZohoClient(cfg, log=log)

    if args.selftest:
        WRITE_CHECK[0] = args.writes
        sys.exit(selftest(cfg, client))

    def ports(name, flag):
        """Ports for one listener; a comma-separated config value binds several.

        That lets one protocol serve the standard port (993/465, which clients
        accept without being told) alongside a private one (1993/1465) that an
        already-configured client keeps using.
        """
        if flag is not None:
            return [int(flag)]
        out = []
        for part in str(cfg.get("local", name) or "").split(","):
            part = part.strip()
            if part.lstrip("-").isdigit():
                out.append(int(part))
        return out or [0]

    imap_ports = ports("imap_port", args.imap_port)
    smtp_ports = ports("smtp_port", args.smtp_port)
    imaps_ports = ports("imaps_port", args.imaps_port)
    smtps_ports = ports("smtps_port", args.smtps_port)
    imap_host = cfg.get("local", "imap_host")
    smtp_host = cfg.get("local", "smtp_host")

    # validate credentials once, eagerly
    try:
        for a in client.accounts():
            log("Zoho account: %s (%s)" % (account_address(a) or "(unknown)",
                                           a.get("accountId") or a.get("id")))
    except Exception as e:
        print("Could not reach the Zoho API: %s" % e)
        print("Check refresh_token/client_id and [zoho] region in %s" % cfg.path)
        sys.exit(2)

    # (label, host, port, factory, advice line) — a port set to 0 is skipped,
    # and a port already in use only costs a warning, not the whole bridge.
    wanted = []
    for label, host, prt_list, make, advice in (
            ("IMAP", imap_host, imap_ports,
             lambda a: Server(a, cfg, client, store, log=log),
             "incoming, STARTTLS (Thunderbird / Apple Mail / airmail)"),
            ("IMAPS", imap_host, imaps_ports,
             lambda a: Server(a, cfg, client, store, log=log, implicit_tls=True),
             'incoming, SSL — client server localhost, tick "Use SSL to connect"'),
            ("SMTP", smtp_host, smtp_ports,
             lambda a: SmtpServer(a, cfg, client, log=log),
             "outgoing, STARTTLS (password: [local] password, or anything)"),
            ("SMTPS", smtp_host, smtps_ports,
             lambda a: SmtpServer(a, cfg, client, log=log, implicit_tls=True),
             'outgoing, SSL — client server localhost, tick "Use SSL to connect"')):
        for prt in prt_list:
            wanted.append((label, host, prt, make, advice))
    running = []
    for label, host, prt, make, advice in wanted:
        if not prt:
            continue
        try:
            srv = make((host, prt))
        except OSError as e:
            log("could not bind %s %s:%d (%s) — skipped" % (label, host, prt, e))
            if prt < 1024:
                print("  note: ports below 1024 need root on macOS; run under sudo,")
                print("        or set [local] %s_port to an unprivileged port (e.g. %d)"
                      % (label.lower(), prt + 1000))
            continue
        running.append(srv)
        print("%-5s -> %s:%d   %s" % (label, host, prt,
                                      advice % prt if "%d" in advice else advice))
    if not running:
        print("no listeners could be bound; check the [local] ports in", cfg.path)
        sys.exit(3)

    for host, label in ((imap_host, "IMAP"), (smtp_host, "SMTP")):
        if host not in ("127.0.0.1", "localhost", "::1") and not cfg.get("local", "password"):
            print("WARNING: %s listens on %s with no [local] password — anyone who can"
                  % (label, host))
            print("         reach that interface can read and send your mail.")

    for srv in running[1:]:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        running[0].serve_forever()
    except KeyboardInterrupt:
        print("shutting down")
    finally:
        for srv in running:
            try:
                srv.shutdown()
            except Exception:
                pass
            srv.server_close()


if __name__ == "__main__":
    main()
