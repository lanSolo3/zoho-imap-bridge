"""Turn a Zoho authorization into a refresh token and save it in the config.

Two-factor authentication is handled entirely by Zoho's own web login in the
browser — this script never sees your password, your TOTP code, or a push
approval. It only ever receives the OAuth *code*, and then a long-lived
refresh token, which is what the bridge uses forever after.

Flow (recommended, `--browser`):
  1. https://api-console.zoho.com -> Self Client (or OAuth Client) -> scopes:
       ZohoMail.accounts.READ, ZohoMail.folders.READ, ZohoMail.folders.CREATE,
       ZohoMail.messages.READ, ZohoMail.messages.CREATE,
       ZohoMail.messages.UPDATE, ZohoMail.messages.DELETE
  2. Set that client's Redirect URI / Callback URL to
       http://127.0.0.1:8989/callback      (must match --callback-port)
  3. python3 -m zoho_bridge.auth --client-id X --client-secret *** --browser
     Your browser opens Zoho's login page -> sign in, answer the 2FA
     challenge -> Allow -> this script catches the redirect, exchanges the
     code, and stores the refresh token.

Alternative (no callback configured — Self Client's "Generate Code" button):
  python3 -m zoho_bridge.auth --client-id X --client-secret *** [--grant CODE]

Region: the authorize page lives on your data centre's accounts host
(zoho.com / .eu / .in / .com.au / .com.cn) — pass --region if you are not on
US. The token exchange itself tries every region until one accepts.
"""
import argparse
import getpass
import json
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from zoho_bridge.config import Config, REGION_ORDER  # noqa: E402

DEFAULT_SCOPES = ",".join([
    "ZohoMail.accounts.READ",
    "ZohoMail.folders.READ",
    "ZohoMail.folders.CREATE",
    "ZohoMail.folders.UPDATE",      # rename / reparent a mailbox
    "ZohoMail.folders.DELETE",      # DELETE a mailbox — without this Zoho
                                    # answers 401 INVALID_OAUTHSCOPE
    "ZohoMail.messages.READ",
    "ZohoMail.messages.CREATE",
    "ZohoMail.messages.UPDATE",
    "ZohoMail.messages.DELETE",
])

DONE_HTML = (b"<!doctype html><meta charset=utf-8><title>Zoho bridge</title>"
             b"<body style='font-family:system-ui;padding:3em'>"
             b"<h3>Zoho bridge authorized</h3>"
             b"<p>You can close this tab and return to the terminal.</p>")
ERR_HTML = (b"<!doctype html><meta charset=utf-8><title>Zoho bridge</title>"
            b"<body style='font-family:system-ui;padding:3em'>"
            b"<h3>Authorization failed</h3><p>See the terminal for the error.</p>")


def authorize_url(region, client_id, redirect_uri, scopes, state):
    """Zoho's consent page. access_type=offline is what earns a refresh token,
    and prompt=consent is needed again on any re-authorization."""
    q = urllib.parse.urlencode({
        "scope": scopes,
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    })
    return "https://accounts.%s/oauth/v2/auth?%s" % (region, q)


def exchange(region, client_id, client_secret, code, redirect_uri=None):
    """Exchange a one-time code for tokens. Tries the v2 endpoint, then the
    older Self Client endpoint, since both appear in Zoho's docs."""
    fields = {"client_id": client_id, "client_secret": client_secret, "code": code}
    if redirect_uri:
        fields["redirect_uri"] = redirect_uri      # must match the grant exactly
    body = urllib.parse.urlencode(fields).encode()
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    errors = []
    for path in ("/oauth/v2/token?grant_type=authorization_code",
                 "/oauth/oauthtoken?grant_type=authorization_code"):
        url = "https://accounts.%s%s" % (region, path)
        req = urllib.request.Request(url, data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                res = json.loads(r.read().decode())
            if "refresh_token" in res:
                return res
            errors.append("%s -> %s" % (path, json.dumps(res)[:200]))
        except Exception as e:
            errors.append("%s -> %s" % (path, e))
    raise RuntimeError("; ".join(errors))


def exchange_all_regions(client_id, client_secret, code, redirect_uri=None):
    """Tokens are per data centre, so try each until one accepts the code."""
    last = None
    for region in REGION_ORDER:
        try:
            res = exchange(region, client_id, client_secret, code, redirect_uri)
        except Exception as e:
            last = e
            print("  region %s: %s" % (region, str(e)[:160]))
            continue
        if "refresh_token" in res:
            return region, res
        last = res
        print("  region %s: no refresh token in %s" % (region, json.dumps(res)[:160]))
    if last is not None and "invalid_client" in str(last):
        raise SystemExit(
            "\nFAILED: Zoho answered invalid_client on every data centre, which means it\n"
            "did not accept the client_id / client_secret PAIR (a bad or spent code would\n"
            "be invalid_grant, wrong scopes invalid_scope). Check, in this order:\n"
            "  1. copy BOTH values from the same client page in the API console — mixing\n"
            "     one client's ID with another's secret, or a secret from before a\n"
            "     rotation, produces exactly this error;\n"
            "  2. the console's organisation switcher: the client must belong to the same\n"
            "     org (and data centre) as the mailbox;\n"
            "  3. generate a FRESH code — Self Client codes are single-use;\n"
            "  4. confirm the secret has no stray spaces (paste, don't retype).")
    raise SystemExit("FAILED to exchange the code: %s" % last)


class _Capture(BaseHTTPRequestHandler):
    """One-shot receiver for Zoho's redirect back to 127.0.0.1."""
    got = None

    def do_GET(self):
        cls = type(self)
        cls.got = {k: v[0] for k, v in urllib.parse.parse_qs(
            urllib.parse.urlparse(self.path).query).items()}
        ok = "code" in cls.got
        page = DONE_HTML if ok else ERR_HTML
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        self.wfile.write(page)

    def log_message(self, fmt, *args):    # keep the terminal quiet
        pass


def wait_for_code(port, expect_state, timeout=300, open_browser=True, url=None):
    """Listen on 127.0.0.1:port for the redirect and return the code."""
    _Capture.got = None
    try:
        httpd = HTTPServer(("127.0.0.1", port), _Capture)
    except OSError as e:
        raise SystemExit("cannot listen on 127.0.0.1:%d (%s) — pass "
                         "--callback-port with a free port" % (port, e))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        if open_browser and url:
            try:
                webbrowser.open(url)
            except Exception:
                pass
        deadline = time.time() + timeout
        while time.time() < deadline and _Capture.got is None:
            time.sleep(0.2)
    finally:
        httpd.shutdown()
        httpd.server_close()

    if _Capture.got is None:
        raise SystemExit("timed out waiting for the browser redirect")
    got = _Capture.got
    if "code" not in got:
        raise SystemExit("Zoho returned an error: %s" % json.dumps(got)[:300])
    if expect_state and got.get("state") != expect_state:
        raise SystemExit("state mismatch (possible CSRF) — aborting")
    return got["code"]


def save(cfg, region, res, client_id=None, client_secret=None):
    for key, val in (("client_id", client_id), ("client_secret", client_secret),
                     ("refresh_token", res.get("refresh_token")), ("region", region)):
        if val:
            cfg.set_and_save("zoho", key, val)
    print("OK — refresh token saved to %s (region %s)" % (cfg.path, region))
    print("Next: set [zoho] mailbox if the org has several accounts, then")
    print("      python3 -m zoho_bridge.main --selftest")


def check_pair(client_id, client_secret, region="auto"):
    """Probe the client_id/client_secret pair with a deliberately fake code.

    Zoho answers invalid_client when the PAIR is unknown/rejected and
    invalid_grant when the pair is fine but the code is not. That isolates the
    variable instead of chasing it with real (single-use) codes.
    """
    regions = REGION_ORDER if region in (None, "", "auto") else [region]
    for reg in regions:
        try:
            res = exchange(reg, client_id, client_secret, "probe-not-a-real-code")
        except Exception as e:
            msg = str(e)
            print("  %-12s -> %s" % (reg, msg[:150]))
            low = msg.lower()
            if "invalid_client" in low:
                return reg, "invalid_client"
            if "invalid_grant" in low or "invalid_code" in low or "expired" in low:
                return reg, "pair-ok"
            continue
        # a 2xx with a token would mean the fake code was accepted — impossible,
        # but treat it as "the pair works"
        if isinstance(res, dict) and res.get("access_token"):
            return reg, "pair-ok"
        print("  %-12s -> %s" % (reg, json.dumps(res)[:150]))
    return None, "unknown"


def main():
    ap = argparse.ArgumentParser(description="Zoho OAuth bootstrap for the bridge")
    ap.add_argument("--client-id", required=True)
    ap.add_argument("--client-secret", default=None,
                    help="omit it to type the secret at the prompt (keeps it out "
                         "of your shell history and `ps`)")
    ap.add_argument("--region", default="zoho.com",
                    help="your accounts data centre: " + " | ".join(REGION_ORDER))
    ap.add_argument("--scopes", default=DEFAULT_SCOPES)
    ap.add_argument("--browser", action="store_true",
                    help="open Zoho's login page (your 2FA happens there) and "
                         "catch the redirect on localhost")
    ap.add_argument("--callback-port", type=int, default=8989,
                    help="must match the Redirect URI configured on the client")
    ap.add_argument("--grant", help="paste a Self Client 'Generate Code' value")
    ap.add_argument("--check", action="store_true",
                    help="probe just the client_id/client_secret pair with a fake "
                         "code (consumes no code) and report what is wrong")
    ap.add_argument("--no-open", action="store_true", help="print the URL, don't launch a browser")
    ap.add_argument("--config", default=None)
    args = ap.parse_args()
    if not args.client_secret:
        args.client_secret = getpass.getpass("Client secret: ").strip()
    cfg = Config(args.config)
    if args.region not in REGION_ORDER:
        raise SystemExit("--region must be one of " + " | ".join(REGION_ORDER))

    if args.check:
        print("Probing the client pair with a deliberately fake code (none is consumed):")
        reg, verdict = check_pair(args.client_id, args.client_secret, "auto")
        if verdict == "pair-ok":
            print("\nGOOD: Zoho accepted this client_id/client_secret pair and rejected"
                  "\nonly the fake code%s." % (" (%s)" % reg if reg else ""))
            print("So your credentials are fine — the failure is the CODE. Generate a")
            print("fresh one and re-run this command without --check.")
            return
        if verdict == "invalid_client":
            print("\nBAD: Zoho rejected the client_id/client_secret PAIR. Both values must")
            print("come from the same client page, and that client must belong to the")
            print("same organisation/data centre as the mailbox.")
            raise SystemExit(1)
        print("\nINCONCLUSIVE — read the responses above.")
        raise SystemExit(1)

    if args.browser:
        # Self Client IDs look like 1000.<32 hex>.<32 hex> and carry no redirect
        # URI, so Zoho rejects --browser with "Redirect URI passed does not
        # match". Recognise that shape and say so before opening a browser.
        if re.match(r"^1000\.[0-9a-f]{16,}\.[0-9a-f]{16,}$", args.client_id, re.I):
            print("note: that looks like a Self Client ID, which has no Redirect URI —")
            print("      Zoho will reject the browser flow. Use the code route instead:")
            print("        python3 -m zoho_bridge.auth --client-id %s" % args.client_id)
            print("      (press GENERATE CODE on the client's page in the API console,")
            print("       then paste the code here; it is single-use and short-lived)")
            if not args.grant and sys.stdin.isatty():
                answer = input("      continue with the browser flow anyway? [y/N] ").strip()
                if answer.lower() not in ("y", "yes"):
                    raise SystemExit(0)
        redirect = "http://127.0.0.1:%d/callback" % args.callback_port
        state = uuid.uuid4().hex
        url = authorize_url(args.region, args.client_id, redirect, args.scopes, state)
        print("1. In Zoho's API console, set this client's Redirect URI to:\n     %s" % redirect)
        print("2. Sign in below. Your password and your 2FA code go only to Zoho —")
        print("   this script only ever sees the resulting code:\n\n   %s\n" % url)
        code = wait_for_code(args.callback_port, state,
                             open_browser=not args.no_open, url=url)
        print("   got the code, exchanging for a refresh token...")
        region, res = exchange_all_regions(args.client_id, args.client_secret,
                                           code, redirect)
    else:
        grant = args.grant or getpass.getpass("Self Client one-time code: ").strip()
        region, res = exchange_all_regions(args.client_id, args.client_secret, grant)

    if not res.get("refresh_token"):
        raise SystemExit("no refresh token in response: %s" % json.dumps(res)[:300])
    save(cfg, region, res, args.client_id, args.client_secret)
    print("\n2FA note: you used 2FA once, in the browser. The bridge now authenticates")
    print("with the refresh token alone — no password, no code, nothing to re-enter")
    print("when you rotate your password... except that rotating it DOES revoke the")
    print("token, so re-run this command if the bridge starts failing with 401s.")


if __name__ == "__main__":
    main()
