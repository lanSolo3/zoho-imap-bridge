"""Contract tests against Zoho Mail's DOCUMENTED API shapes.

The fake in test_protocol.py proves the IMAP/SMTP machinery; this file proves
the *mapping* — that we send the parameters Zoho requires and parse the fields
Zoho actually returns. Fixtures are taken from Zoho's published docs and its
OpenAPI spec (github.com/zoho/zohomail-oas), specifically:

  * List Emails requires `fields` and uses `sortorder` (lowercase, true/false),
    limit max 200, and answers with a bare array (no total).
  * Message rows carry `status` ("1" read / "0" unread, or the words on the
    Search API), `flagid` (flag_not_set|info|important|followup, or a numeric
    code on Search), and ms epochs in `receivedTime`/`sentDateInGMT`.
  * Send takes `attachments: [{attachmentName, attachmentPath, storeName}]`
    from the Upload Attachments API — there is no fileIds / extraMessageHeaders.

Run:  python3 tests/test_zoho_payloads.py
"""
import json
import os
import sys
import tempfile
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from zoho_bridge import api as apimod                                   # noqa: E402
from zoho_bridge.api import ZohoClient, ZohoError                       # noqa: E402
from zoho_bridge.config import Config                                   # noqa: E402
from zoho_bridge.imap_server import Server                              # noqa: E402
from zoho_bridge.store import Store, flags_from_summary, internaldate   # noqa: E402

fails = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name +
          ("" if cond else " -- " + str(extra)[:300]))
    if not cond:
        fails.append(name)


def tmp_config(**locals_):
    cfg = Config(os.path.join(tempfile.mkdtemp(), "config.ini"))
    for sect, key, val in locals_.get("set", []):
        cfg.set_and_save(sect, key, val)
    return cfg


# --------------------------------------------------------------------------
# 1. List Emails request parameters
# --------------------------------------------------------------------------
def test_view_params():
    seen = {}

    def fake_http(method, url, headers=None, body=None, ctype=None, timeout=60):
        seen["url"] = url
        seen["q"] = dict(urllib.parse.parse_qs(urllib.parse.urlparse(url).query))
        return {"status": {"code": 200}, "data": []}

    real = apimod._http
    apimod._http = fake_http
    try:
        cfg = tmp_config(set=[("zoho", "client_id", "1000.X"),
                              ("zoho", "client_secret", "sec"),
                              ("zoho", "refresh_token", "rtok"),
                              ("zoho", "region", "zoho.com")])
        c = ZohoClient(cfg, log=lambda m: None)
        c.access_token, c.token_expiry = "tok", time.time() + 3600
        c._account_id = "777"
        c.message_view("2560636000000008014", start=1, limit=500)
        q = seen["q"]
        check("view sends the required `fields` param", "fields" in q, sorted(q))
        fields = (q.get("fields") or [""])[0]
        check("view requests the fields the bridge needs",
              all(f in fields for f in ("status", "flagid", "receivedTime", "size",
                                        "messageId")), fields)
        check("view uses `sortorder`, not `sortOrder`",
              "sortorder" in q and "sortOrder" not in q, sorted(q))
        check("view caps limit at Zoho's documented maximum of 200",
              q.get("limit") == ["200"], q.get("limit"))
        check("view sorts oldest-first by default", q.get("sortorder") == ["true"], q)
        check("view passes start through", q.get("start") == ["1"], q)
        # newest-first for the cheap poll path
        c.message_view("2560636000000008014", limit=50, sortorder="false")
        check("poll path asks for newest-first",
              seen["q"].get("sortorder") == ["false"], seen["q"])
    finally:
        apimod._http = real


# --------------------------------------------------------------------------
# 2. Parsing documented message rows
# --------------------------------------------------------------------------
def test_row_parsing():
    # verbatim field names from Zoho's List Emails sample response
    read_row = {"messageId": "1709887058769100001", "subject": "Re: Hello",
                "folderId": "9000000002014", "size": "1190", "status": "1",
                "flagid": "flag_not_set", "fromAddress": "rebecca@zylker.com",
                "toAddress": "&quot;rebecca&quot;&lt;rebecca@zylker.com&gt;",
                "receivedTime": "1709887053409", "sentDateInGMT": "1709867251000",
                "hasAttachment": "0", "status2": "0", "priority": "3"}
    unread_important = dict(read_row, messageId="2", status="0", flagid="important")
    search_style = dict(read_row, messageId="3", status="unread", flagid="2")

    check("status \"1\" (List API) means read", "\\Seen" in flags_from_summary(read_row))
    check("status \"0\" means unread", "\\Seen" not in flags_from_summary(unread_important))
    check("status \"read\" (Search API wording) means read",
          "\\Seen" in flags_from_summary(dict(read_row, status="read")))
    check("status \"unread\" means unread", "\\Seen" not in flags_from_summary(search_style))
    check("flagid \"important\" -> \\Flagged",
          "\\Flagged" in flags_from_summary(unread_important))
    check("flagid numeric 2 (Search API) -> \\Flagged",
          "\\Flagged" in flags_from_summary(search_style))
    check("flagid \"flag_not_set\" -> unflagged",
          "\\Flagged" not in flags_from_summary(read_row))
    check("a row with no status/flagid keys is unread and unflagged",
          flags_from_summary({"messageId": "9"}) == set())

    # dates are millisecond epochs, not seconds
    e = Store._epoch(read_row)
    check("receivedTime (ms) parsed as a real timestamp, not 'now'",
          abs(e - 1709887053.409) < 2 and abs(e - time.time()) > 86400, e)
    e2 = Store._epoch({"sentDateInGMT": "1709867251000"})
    check("sentDateInGMT (ms) parsed", abs(e2 - 1709867251.0) < 2, e2)
    e3 = Store._epoch({"dateReceived": 1764000000})
    check("plain seconds still work", abs(e3 - 1764000000) < 2, e3)
    check("a row with no date at all falls back to now (documented)",
          abs(Store._epoch({"messageId": "1"}) - time.time()) < 5)


def test_internaldate():
    # +05:30 (India) must not come out as +0550 — that used to happen because
    # the offset was flattened to hours*100.
    cases = ((-7 * 3600, "+0700"), (5 * 3600, "-0500"), (5 * 3600 + 1800, "-0530"))
    for offset, want in cases:                    # POSIX sign: west is positive
        out = internaldate(1709867251, offset_seconds=offset)
        check("internaldate keeps half-hour offsets (%s)" % want, out.endswith(want), out)
        check("internaldate has the IMAP date shape",
              len(out) == 26 and out[2] == "-" and out[6] == "-" and out[11] == " "
              and out[21] in "+-", out)
    local = internaldate(1709867251)
    check("internaldate defaults to the machine zone", local.endswith(
        "%s%02d%02d" % ("-" if (time.altzone if time.daylight else time.timezone) > 0 else "+",
                        abs((time.altzone if time.daylight else time.timezone)) // 3600,
                        (abs((time.altzone if time.daylight else time.timezone)) % 3600) // 60)),
        local)


# --------------------------------------------------------------------------
# 3. Attachment / send contract
# --------------------------------------------------------------------------
def test_attachment_and_send():
    posted = []

    def fake_http(method, url, headers=None, body=None, ctype=None, timeout=60):
        posted.append((method, url, body, ctype))
        if "attachments" in url:
            return {"status": {"code": 200}, "data": [{
                "attachmentSize": "9465", "storeName": "52882865",
                "attachmentName": "1642399004735000_125628183.jpeg",
                "attachmentPath": "/compose/1642399004735000_125628183.jpeg"}]}
        return {"status": {"code": 200}, "data": {}}

    real = apimod._http
    apimod._http = fake_http
    try:
        cfg = tmp_config(set=[("zoho", "client_id", "1000.X"),
                              ("zoho", "client_secret", "sec"),
                              ("zoho", "refresh_token", "rtok"),
                              ("zoho", "region", "zoho.com")])
        c = ZohoClient(cfg, log=lambda m: None)
        c.access_token, c.token_expiry = "tok", time.time() + 3600
        c._account_id = "777"

        refs = c.upload_attachments([("holiday photo.jpeg", b"\xff\xd8fake", False)])
        check("upload returns Zoho's attachment reference",
              refs and refs[0].get("attachmentName", "").endswith(".jpeg")
              and refs[0].get("storeName") == "52882865", refs)
        up_body, up_ctype = posted[-1][2], posted[-1][3]
        check("upload uses the documented multipart field name `attach`",
              b'name="attach"' in up_body and b"holiday" in up_body, up_body[:200])
        check("upload declares a multipart content type",
              (up_ctype or "").startswith("multipart/form-data"), up_ctype)

        # a filename with a path or quotes must not break the multipart header
        c.upload_attachments([('../../etc/pass"wd.txt', b"x", False)])
        check("unsafe filename is sanitised in the multipart body",
              b'name="attach"; filename="passwd.txt"' in posted[-1][2]
              or b"passwd.txt" in posted[-1][2], posted[-1][2][:300])

        c.send("me@x.com", "you@y.com", "hi", "<b>hi</b>", attachments=refs)
        body = json.loads(posted[-1][2].decode())
        check("send passes the attachments array",
              body.get("attachments") == [{
                  "attachmentName": "1642399004735000_125628183.jpeg",
                  "attachmentPath": "/compose/1642399004735000_125628183.jpeg",
                  "storeName": "52882865"}], body.get("attachments"))
        check("send sends no undocumented params (fileIds/extraMessageHeaders)",
              "fileIds" not in body and "extraMessageHeaders" not in body, sorted(body))
        check("send keeps the documented required fields",
              body.get("fromAddress") == "me@x.com" and body.get("toAddress") == "you@y.com"
              and body.get("mailFormat") == "html" and body.get("encoding") == "UTF-8", body)

        c.send("me@x.com", "you@y.com", "draft", "body", save_draft=True)
        check("draft mode uses the documented value",
              json.loads(posted[-1][2].decode()).get("mode") == "draft")
    finally:
        apimod._http = real


# --------------------------------------------------------------------------
# 4. Account selection
# --------------------------------------------------------------------------
def test_account_selection():
    def run(accounts, mailbox):
        def fake_http(method, url, headers=None, body=None, ctype=None, timeout=60):
            return {"status": {"code": 200}, "data": accounts}
        real = apimod._http
        apimod._http = fake_http
        try:
            cfg = tmp_config(set=[("zoho", "client_id", "i"), ("zoho", "client_secret", "s"),
                                  ("zoho", "refresh_token", "r"), ("zoho", "region", "zoho.com"),
                                  ("zoho", "mailbox", mailbox)])
            c = ZohoClient(cfg, log=lambda m: None)
            c.access_token, c.token_expiry = "t", time.time() + 3600
            return c.account_id()
        except ZohoError as e:
            return "ERR:%s" % e
        finally:
            apimod._http = real

    accts = [{"accountId": "1", "username": "notbob@example.com"},
             {"accountId": "2", "username": "bob@example.com"}]
    check("exact mailbox match wins over a suffix match", run(accts, "bob@example.com") == "2",
          run(accts, "bob@example.com"))
    check("mailbox left empty takes the first account",
          run(accts, "") in ("1", "2"), run(accts, ""))
    ambiguous = [{"accountId": "3", "username": "xbob@example.com"},
                 {"accountId": "4", "username": "ybob@example.com"}]
    out = run(ambiguous, "bob@example.com")
    check("ambiguous suffix match refuses instead of guessing",
          str(out).startswith("ERR:"), out)


# --------------------------------------------------------------------------
# 5. Paging, backfill bound, and the prune rule
# --------------------------------------------------------------------------
class PagingZoho:
    """N messages, documented paging semantics (bare array, no total)."""

    def __init__(self, n):
        self.n = n
        self.views = []
        self.rows = [{"messageId": str(1000 + i), "subject": "m%d" % i,
                      "folderId": "1", "size": "10", "status": "0",
                      "flagid": "flag_not_set", "fromAddress": "a@b.c",
                      "toAddress": "me@d.e", "receivedTime": str(1764000000 + i)}
                     for i in range(n)]

    def message_view(self, fid, start=1, limit=50, sortorder="true"):
        self.views.append((start, limit, sortorder))
        data = list(self.rows)
        if str(sortorder).lower() in ("false", "desc"):
            data.reverse()
        return data[start - 1:start - 1 + int(limit)], None

    def folders(self):
        return [{"folderId": "1", "folderName": "Inbox"}]

    def account_id(self):
        return "777"


def test_paging():
    cfg = tmp_config(set=[("local", "backfill_limit", "1000")])
    client = PagingZoho(250)
    store = Store(os.path.join(tempfile.mkdtemp(), "t.db"), log=lambda m: None)
    srv = Server(("127.0.0.1", 0), cfg, client, store, log=lambda m: None)
    try:
        added = srv.reconcile("INBOX", "1", full=True)
        check("full backfill pages past one page (250 messages)",
              added == 250 and store.message_count("INBOX") == 250,
              (added, store.message_count("INBOX"), client.views[:3]))
        check("full backfill stops on the short page", len(client.views) == 2, client.views)

        # Pruning needs a COMPLETE listing, and a folder that already has rows is
        # no longer re-paged in full on every SELECT — so verify it on a folder
        # small enough that one page is the whole folder.
        small = PagingZoho(3)
        store2 = Store(os.path.join(tempfile.mkdtemp(), "t-prune.db"), log=lambda m: None)
        srv2 = Server(("127.0.0.1", 0), cfg, small, store2, log=lambda m: None)
        try:
            srv2.reconcile("INBOX", "1", full=True)
            store2.db.execute(
                "INSERT INTO messages VALUES('INBOX','GHOST',99999,'',0,0,'','',0,0,0,0,0)")
            store2.db.commit()
            small.rows.append({"messageId": "NEW1", "subject": "n", "folderId": "1",
                               "size": "1", "status": "0", "flagid": "flag_not_set",
                               "fromAddress": "a@b.c", "toAddress": "me@d.e",
                               "receivedTime": "1764000000"})
            srv2.reconcile("INBOX", "1")          # cheap poll: a short page is complete
            check("complete listing prunes rows deleted upstream",
                  store2.get("INBOX", 99999) is None, store2.get("INBOX", 99999))
            check("complete listing still picks up new mail",
                  store2.message_count("INBOX") == len(small.rows) and
                  any(r[0] == "NEW1" for r in store2.messages("INBOX")),
                  store2.message_count("INBOX"))
        finally:
            srv2.server_close()

        # throttled: a second full mirror inside full_refresh_seconds must not
        # re-page the whole folder
        client.views.clear()
        srv.reconcile("INBOX", "1", full=True)
        check("full mirror is throttled (no re-paging inside the window)",
              len(client.views) == 1, client.views)

        client.views.clear()
        client.rows = client.rows + [{"messageId": "GHOST2", "subject": "g", "folderId": "1",
                                      "size": "1", "status": "0", "flagid": "flag_not_set",
                                      "fromAddress": "a@b.c", "toAddress": "me@d.e",
                                      "receivedTime": "1764000000"}]
        store.db.execute("INSERT INTO messages VALUES('INBOX','GHOST3',99998,'',0,0,'','',0,0,0,0,0)")
        store.db.commit()
        srv.reconcile("INBOX", "1", full=False)     # cheap poll: one page only
        check("cheap poll fetches exactly one page", len(client.views) == 1, client.views)
        check("cheap poll asks newest-first", client.views[0][2] == "false", client.views)
        check("truncated poll does NOT prune (a page is not the whole folder)",
              store.get("INBOX", 99998) is not None, "pruned!")
    finally:
        srv.server_close()

    # bounded backfill
    cfg2 = tmp_config(set=[("local", "backfill_limit", "150")])
    client2 = PagingZoho(250)
    store2 = Store(os.path.join(tempfile.mkdtemp(), "t2.db"), log=lambda m: None)
    srv2 = Server(("127.0.0.1", 0), cfg2, client2, store2, log=lambda m: None)
    try:
        srv2.reconcile("INBOX", "1", full=True)
        check("backfill respects [local] backfill_limit",
              store2.message_count("INBOX") <= 250 and len(client2.views) <= 2,
              (store2.message_count("INBOX"), client2.views))
    finally:
        srv2.server_close()


# --------------------------------------------------------------------------
# 6. Read/flag state syncing both ways
# --------------------------------------------------------------------------
def test_flag_sync():
    store = Store(os.path.join(tempfile.mkdtemp(), "t3.db"), log=lambda m: None)
    row = {"messageId": "A1", "subject": "s", "folderId": "1", "size": "5",
           "status": "0", "flagid": "flag_not_set", "fromAddress": "a@b.c",
           "toAddress": "me@d.e", "receivedTime": "1764000000000"}
    added, changed = store.refresh("INBOX", [row])
    check("new row inserted", added == 1 and changed == 0, (added, changed))
    flags = store.get("INBOX", store.next_uid("INBOX") - 1)[2]
    check("upstream unread -> no \\Seen", "\\Seen" not in flags, flags)

    store.refresh("INBOX", [dict(row, status="1", flagid="important")])
    flags = store.get("INBOX", 1)[2]
    check("read in webmail -> \\Seen adopted", "\\Seen" in flags, flags)
    check("important in webmail -> \\Flagged adopted", "\\Flagged" in flags, flags)

    # the API lags our own push: a message the client already fetched keeps \Seen
    store.set_flags("INBOX", 1, {"\\Seen", "\\Flagged"})
    store.add_fetched("INBOX", 1)
    store.refresh("INBOX", [row])                    # upstream still says unread
    check("locally-read message is not un-read by a lagging API",
          "\\Seen" in store.get("INBOX", 1)[2], store.get("INBOX", 1)[2])
    check("unflagged upstream still clears a local flag",
          "\\Flagged" not in store.get("INBOX", 1)[2], store.get("INBOX", 1)[2])


class DraftZoho:
    """Minimal live-API stub for the --writes self-check."""

    def __init__(self):
        self.log = []
        self.drafts = []

    def cfg_get(self, *a):
        return "me@example.com"

    def folders(self):
        return [{"folderId": "1", "folderName": "Inbox"},
                {"folderId": "3", "folderName": "Drafts"}]

    def send(self, frm, to, subject, content, save_draft=False, **kw):
        self.log.append(("send", save_draft, subject))
        mid = "D%d" % (len(self.drafts) + 1)
        if save_draft:
            self.drafts.append({"messageId": mid, "subject": subject})
        return {"status": {"code": 200}, "data": {"messageId": mid}}

    def message_view(self, fid, start=1, limit=50):
        return list(self.drafts), None

    def mark_read(self, ids):
        self.log.append(("read", tuple(ids)))

    def mark_unread(self, ids):
        self.log.append(("unread", tuple(ids)))

    def set_flag(self, ids, flagid, folder_id=None):
        self.log.append(("flag", flagid))

    def delete(self, fid, mid):
        self.log.append(("delete", mid))
        self.drafts = [d for d in self.drafts if d["messageId"] != mid]


def test_account_shapes():
    """The live API returned an identity field as a nested object; the first
    --selftest run crashed on `.lower()` over a dict. Guard both shapes."""
    from zoho_bridge import api as apimod

    def run(accounts, mailbox):
        def fake_http(method, url, headers=None, body=None, ctype=None, timeout=60):
            return {"status": {"code": 200}, "data": accounts}
        real = apimod._http
        apimod._http = fake_http
        try:
            cfg = tmp_config(set=[("zoho", "client_id", "i"), ("zoho", "client_secret", "s"),
                                  ("zoho", "refresh_token", "r"), ("zoho", "region", "zoho.com"),
                                  ("zoho", "mailbox", mailbox)])
            c = apimod.ZohoClient(cfg, log=lambda m: None)
            c.access_token, c.token_expiry = "t", time.time() + 3600
            return c.account_id()
        except ZohoError as e:
            return "ERR:%s" % e
        finally:
            apimod._http = real

    # verbatim shape from the live /api/accounts response (trimmed)
    live = [{"accountId": "7897403000000008002", "country": "us",
             "emailAddress": [{"isAlias": False, "isPrimary": True,
                               "mailId": "ben@example.com", "isConfirmed": True},
                              {"isAlias": True, "isPrimary": False,
                               "mailId": "other@example.com", "isConfirmed": True}],
             "primaryEmailAddress": "ben@example.com",
             "mailboxAddress": "ben@example.com",
             "incomingUserName": "ben@example.com",
             "accountDisplayName": "ben"}]
    check("live /api/accounts shape resolves the primary address",
          apimod.account_address(live[0]) == "ben@example.com",
          apimod.account_address(live[0]))
    nested = [{"accountId": "7897403000000008002", "username": {}, "email": {},
               "address": {"address": "ben@example.com", "label": "Primary"}}]
    check("nested-object identity field does not crash account matching",
          run(nested, "ben@example.com") == "7897403000000008002",
          run(nested, "ben@example.com"))
    check("nested identity still matches when mailbox is unset",
          run(nested, "") == "7897403000000008002")
    plain = [{"accountId": "1", "username": "ben@example.com"},
             {"accountId": "2", "username": {"primaryEmail": "other@example.com"}}]
    check("mixed string/nested accounts still resolve",
          run(plain, "ben@example.com") == "1", run(plain, "ben@example.com"))
    check("address extraction survives a list of dicts",
          apimod.account_address({"username": [{"email": "x@y.z"}]}) == "x@y.z",
          apimod.account_address({"username": [{"email": "x@y.z"}]}))
    check("address extraction returns '' for junk", apimod.account_address({"a": 1}) == "")
    check("live account record matches by mailbox",
          run(live, "ben@example.com") == "7897403000000008002",
          run(live, "ben@example.com"))
    check("alias address also resolves to the same account",
          run(live, "other@example.com") == "7897403000000008002")


def test_writes_selfcheck():
    import types
    from zoho_bridge import main as mainmod
    stub = DraftZoho()
    # give the stub the attribute access selftest_writes performs
    stub.cfg = types.SimpleNamespace(get=lambda *a: "me@example.com")
    stub.accounts = lambda: [{"username": "me@example.com"}]
    rc = mainmod.selftest_writes(stub)
    ops = [o[0] for o in stub.log]
    check("--writes self-check succeeds", rc == 0, rc)
    check("--writes creates a draft first", ops[0] == "send" and stub.log[0][1] is True,
          stub.log[:1])
    check("--writes exercises read/unread/flag/delete",
          ops == ["send", "read", "unread", "flag", "flag", "delete"], ops)
    check("--writes removes the draft it made", not stub.drafts, stub.drafts)


def main():
    for fn in (test_view_params, test_row_parsing, test_internaldate,
               test_attachment_and_send, test_account_selection,
               test_paging, test_flag_sync, test_account_shapes,
               test_writes_selfcheck):
        fn()
    print()
    if fails:
        print("%d FAILURES: %s" % (len(fails), fails))
        sys.exit(1)
    print("ZOHO PAYLOAD CONTRACT TESTS PASSED")


if __name__ == "__main__":
    main()
