"""Verify the 2FA-friendly bootstrap plumbing (no Zoho network calls).

Checks the authorize URL carries the parameters that make a refresh token
possible, and that the localhost callback capture works — including the state
(CSRF) check and Zoho's error redirect. The token *exchange* itself cannot be
tested offline, so it is not claimed here.
"""
import os
import socket
import sys
import threading
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from zoho_bridge import auth  # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name +
          ("" if cond else " -- " + str(extra)[:220]))
    if not cond:
        fails.append(name)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def hit(port, query):
    url = "http://127.0.0.1:%d/callback?%s" % (port, query)
    with urllib.request.urlopen(url, timeout=10) as r:
        return r.status, r.read()


def main():
    # ---- authorize URL ----
    url = auth.authorize_url("zoho.eu", "1000.ABC", "http://127.0.0.1:8989/callback",
                            auth.DEFAULT_SCOPES, "xyz123")
    q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).items()}
    check("authorize URL uses the region's accounts host",
          url.startswith("https://accounts.zoho.eu/oauth/v2/auth"), url[:60])
    check("access_type=offline (else no refresh token)", q.get("access_type") == "offline", q)
    check("prompt=consent (else a re-grant silently has no refresh token)",
          q.get("prompt") == "consent", q)
    check("response_type=code", q.get("response_type") == "code", q)
    check("redirect_uri echoed exactly", q.get("redirect_uri") ==
          "http://127.0.0.1:8989/callback", q.get("redirect_uri"))
    check("state passed through", q.get("state") == "xyz123", q)
    check("mail scopes present, incl. messages.UPDATE",
          "ZohoMail.messages.UPDATE" in q.get("scope", "") and
          "ZohoMail.messages.DELETE" in q.get("scope", "") and
          "ZohoMail.folders.CREATE" in q.get("scope", ""), q.get("scope"))

    # ---- callback capture: success path ----
    port = free_port()
    box = {}

    def serve():
        try:
            box["code"] = auth.wait_for_code(port, "STATE1", timeout=20,
                                             open_browser=False)
        except SystemExit as e:
            box["exit"] = str(e)

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    import time
    time.sleep(0.4)
    status, body = hit(port, urllib.parse.urlencode(
        {"code": "GRT-abc", "state": "STATE1", "zs": "extra-param"}))
    t.join(10)
    check("callback returns a friendly page", status == 200 and b"authorized" in body, body[:80])
    check("code captured from the redirect", box.get("code") == "GRT-abc", box)

    # ---- callback capture: state mismatch must abort ----
    port2 = free_port()
    box2 = {}

    def serve2():
        try:
            box2["code"] = auth.wait_for_code(port2, "EXPECTED", timeout=20,
                                              open_browser=False)
        except SystemExit as e:
            box2["exit"] = str(e)

    t2 = threading.Thread(target=serve2, daemon=True)
    t2.start()
    time.sleep(0.4)
    hit(port2, urllib.parse.urlencode({"code": "steal", "state": "ATTACKER"}))
    t2.join(10)
    check("state mismatch aborts instead of returning the code",
          "code" not in box2 and "mismatch" in box2.get("exit", ""), box2)

    # ---- callback capture: Zoho error redirect ----
    port3 = free_port()
    box3 = {}

    def serve3():
        try:
            box3["code"] = auth.wait_for_code(port3, "S3", timeout=20,
                                              open_browser=False)
        except SystemExit as e:
            box3["exit"] = str(e)

    t3 = threading.Thread(target=serve3, daemon=True)
    t3.start()
    time.sleep(0.4)
    hit(port3, urllib.parse.urlencode({"error": "access_denied", "state": "S3"}))
    t3.join(10)
    check("denied authorization reported, not swallowed",
          "access_denied" in box3.get("exit", ""), box3)

    # ---- revoked refresh token must produce an actionable error ----
    from zoho_bridge import api
    from zoho_bridge.config import Config
    import tempfile
    cfgp = os.path.join(tempfile.mkdtemp(), "config.ini")
    cfg = Config(cfgp)
    for k, v in (("client_id", "1000.X"), ("client_secret", "sec"),
                 ("refresh_token", "rtok"), ("mailbox", "me@example.com")):
        cfg.set_and_save("zoho", k, v)

    calls = []

    def fake_http(method, url, headers=None, body=None, ctype=None, timeout=60):
        calls.append(url)
        if "/oauth/" in url:
            return {"access_token": "tok", "expires_in": 3600}
        raise api.ApiError(401, {"error": "invalid_grant"})

    real_http = api._http
    api._http = fake_http
    try:
        c = api.ZohoClient(cfg, log=lambda m: None)
        c.region = "zoho.com"          # as if a previous call had resolved it
        try:
            c.accounts()
            check("revoked refresh token raises", False, "no exception raised")
        except api.ZohoError as e:
            msg = str(e)
            # assert the substance, not one phrasing: the message must name the
            # cause (scope problem vs revoked token) AND the recovery command
            check("revoked/scope 401 says how to recover",
                  ("revoked" in msg or "INVALID_OAUTHSCOPE" in msg)
                  and "zoho_bridge.auth" in msg, msg)
            check("it did retry with a fresh token before giving up",
                  sum(1 for u in calls if "/oauth/" in u) >= 2, calls)
    finally:
        api._http = real_http

    print()
    if fails:
        print("%d FAILURES: %s" % (len(fails), fails))
        sys.exit(1)
    print("AUTH FLOW TESTS PASSED (token exchange against live Zoho is not covered here)")


if __name__ == "__main__":
    main()
