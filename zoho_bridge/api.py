"""Thin client over the documented Zoho Mail REST API (stdlib only).

Endpoints (all under https://mail.zoho<region>/api):
  GET    /accounts                                   list mail accounts
  GET    /accounts/{id}/folders                      list folders
  GET    /accounts/{id}/messages/view?folderId=...   list messages in a folder
  GET    /accounts/{id}/messages/{mid}/originalmessage   RFC822 MIME
  PUT    /accounts/{id}/updatemessage                markAsRead/Unread, move, setFlag
  DELETE /accounts/{id}/folders/{fid}/messages/{mid} delete
  POST   /accounts/{id}/messages                     send / save draft
  POST   /accounts/{id}/messages/attachments         upload attachment -> fileId
"""
import json
import mimetypes
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from zoho_bridge.config import Config  # noqa: E402


class ZohoError(Exception):
    pass


class ApiError(ZohoError):
    def __init__(self, status, payload):
        super().__init__("HTTP %s: %s" % (status, json.dumps(payload)[:400]
                                          if isinstance(payload, (dict, list)) else payload))
        self.status = status
        self.payload = payload


def _http(method, url, headers=None, body=None, ctype="application/json", timeout=60):
    req = urllib.request.Request(url, data=body, method=method)
    if ctype:
        req.add_header("Content-Type", ctype)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            raise ApiError(e.code, json.loads(raw.decode("utf-8", "replace")))
        except ValueError:
            raise ApiError(e.code, raw[:300].decode("utf-8", "replace"))
    ct = ""
    try:
        ct = r.headers.get("Content-Type", "")
    except Exception:
        pass
    if "json" in ct or (raw[:1] in (b"{", b"[")):
        return json.loads(raw.decode("utf-8", "replace"))
    return raw


def safe_name(name):
    """Keep multipart filenames boring: no quotes, no path, no control chars."""
    name = os.path.basename(str(name or "")).replace('"', "").replace("\r", "").replace("\n", "")
    name = re.sub(r"[^A-Za-z0-9._ +()\[\]-]", "_", name).strip() or "attachment.bin"
    return name[:200]


def _multipart(fields, files):
    """fields: {name: value}; files: [(field, filename, bytes)] -> (body, content_type)"""
    boundary = uuid.uuid4().hex
    out = []
    for name, value in fields.items():
        out.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                    % (boundary, name, value)).encode())
    for field, filename, blob in files:
        ctype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        out.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\n"
                    "Content-Type: %s\r\n\r\n" % (boundary, field, filename, ctype)).encode())
        out.append(blob + b"\r\n")
    out.append(("--%s--\r\n" % boundary).encode())
    return b"".join(out), "multipart/form-data; boundary=" + boundary


# Key names observed in the live /api/accounts response, most specific first.
ACCOUNT_ADDRESS_KEYS = ("primaryEmailAddress", "emailAddress", "mailboxAddress",
                        "incomingUserName", "address", "email", "username",
                        "primaryEmail", "mailAddress")
# ...and inside those: emailAddress is a LIST of {"mailId": ..., "isPrimary": ...}
ADDRESS_INNER_KEYS = ("mailId", "address", "email", "username", "primaryEmail",
                      "displayValue", "name", "label", "value")


def addr_text(value):
    """Best-effort string from a Zoho identity field.

    /api/accounts returns these as nested structures — `emailAddress` is a list
    of {"mailId": ...} objects and `address`/`username` can be dicts (that is
    what made the first live --selftest crash on `.lower()` over a dict) — so
    walk the structure instead of assuming a string.
    """
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in ADDRESS_INNER_KEYS:
            got = value.get(key)
            if isinstance(got, str) and got.strip():
                return got.strip()
        for sub in value.values():
            got = addr_text(sub)
            if got:
                return got
    elif isinstance(value, (list, tuple)):
        for sub in value:
            got = addr_text(sub)
            if got:
                return got
    return ""


def _collect_addresses(value, out):
    """Walk a Zoho identity structure collecting anything that looks like an
    address (Zoho lists aliases under emailAddress[].mailId)."""
    if isinstance(value, str):
        v = value.strip()
        if "@" in v and v not in out:
            out.append(v)
    elif isinstance(value, dict):
        for sub in value.values():
            _collect_addresses(sub, out)
    elif isinstance(value, (list, tuple)):
        for sub in value:
            _collect_addresses(sub, out)


def account_address(a):
    """The account's primary address, from whichever key Zoho used for it."""
    for key in ACCOUNT_ADDRESS_KEYS:
        got = addr_text(a.get(key))
        if got:
            return got
    return ""


def account_addresses(a):
    """Every address on the record, primary first.

    A user may well configure [zoho] mailbox with an alias rather than the
    primary address, and Zoho keeps aliases in emailAddress[].mailId — matching
    against the primary alone would reject a perfectly valid configuration.
    """
    out = []
    primary = account_address(a)
    if primary:
        out.append(primary)
    for key in ACCOUNT_ADDRESS_KEYS:
        _collect_addresses(a.get(key), out)
    return out


class ZohoClient:
    """Lazy client: nothing hits the network until the first API call."""

    def __init__(self, cfg, log=print):
        self.cfg = cfg
        self.log = log
        self.region = None          # resolved on first successful call
        self.access_token = ""
        self.token_expiry = 0.0
        self._account_id = None
        # the IMAP server and the SMTP server run in different threads and both
        # drive this client; without a lock two of them can race a token refresh
        self.lock = threading.RLock()

    # ---------- auth -------------------------------------------------------
    def _refresh(self):
        # A refresh token is data-centre specific: try the resolved region
        # first, then the others, so first-run credential checks self-heal.
        with self.lock:
            self._refresh_locked()

    def _refresh_locked(self):
        order = ([self.region] if self.region else []) + [
            r for r in self.cfg.regions() if r != self.region]
        last = None
        for region in order:
            try:
                self._refresh_at(region)
                self.region = region
                return
            except (ApiError, ZohoError, OSError) as e:
                last = e
                self.log("token refresh on %s failed: %s" % (region, e))
        raise last

    def _refresh_at(self, region):
        base = self.cfg.oauth_base(region)
        body = urllib.parse.urlencode({
            "refresh_token": self.cfg.get("zoho", "refresh_token"),
            "client_id": self.cfg.get("zoho", "client_id"),
            "client_secret": self.cfg.get("zoho", "client_secret"),
            "grant_type": "refresh_token",
        }).encode()
        res = _http("POST", base + "/oauth/v2/token", body=body, ctype="application/x-www-form-urlencoded")
        if "access_token" not in res:
            raise ZohoError("token refresh failed: %s" % json.dumps(res)[:300])
        self.access_token = res["access_token"]
        try:
            ttl = int(float(res.get("expires_in") or 3000))
        except (TypeError, ValueError):
            ttl = 3000
        self.token_expiry = time.time() + max(60, ttl) - 60

    def _auth_header(self):
        with self.lock:
            if not self.access_token or time.time() > self.token_expiry:
                self._refresh()
            return {"Authorization": "Zoho-oauthtoken " + self.access_token}

    def _api(self, method, path, query=None, body=None, raw_body=None, ctype="application/json"):
        regions = [self.region] if self.region else self.cfg.regions()
        resolving = self.region is None
        last = None
        for want_region in regions:
            # token refresh may have discovered the real data centre mid-loop
            region = self.region or want_region
            url = self.cfg.mail_base(region) + path
            if query:
                url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
            data = raw_body if raw_body is not None else (
                json.dumps(body).encode() if body is not None else None)
            try:
                res = _http(method, url, headers=self._auth_header(), body=data, ctype=ctype)
                self.region = region
                return res
            except ApiError as e:
                self.log("API %s %s -> %s" % (method, url.split("/api")[-1][:60], e))
                # wrong data center answers with 401/invalid-token style errors
                if resolving and e.status in (400, 401, 403) and want_region != regions[-1]:
                    self.access_token = ""      # region-specific token
                    last = e
                    continue
                if e.status == 401 and self.region:  # token revoked/expired server-side
                    self.access_token = ""
                    if not self.cfg.get("zoho", "refresh_token"):
                        raise
                    try:
                        return _http(method, url, headers=self._auth_header(),
                                     body=data, ctype=ctype)
                    except (ApiError, ZohoError) as e2:
                        # a refresh that used to work and now cannot: Zoho kills
                        # refresh tokens on password change, new MFA setup, or the
                        # 20-per-client cap — all fixed by re-running the bootstrap.
                        raise ZohoError("%s — Zoho rejected this call. INVALID_OAUTHSCOPE means the token lacks that scope: add it to the client in the API console, then re-run the bootstrap. Otherwise the refresh token was revoked by "
                                        "Zoho (password change, 2FA setup, or the "
                                        "20-tokens-per-client cap). Re-run: "
                                        "python3 -m zoho_bridge.auth --client-id ... "
                                        "--browser" % e2)
                raise
        raise last or ZohoError("no region responded")

    # ---------- accounts / folders -----------------------------------------
    def accounts(self):
        res = self._api("GET", "/accounts")
        return res.get("data") or []

    def account_id(self):
        with self.lock:
            if self._account_id:
                return self._account_id
            want = self.cfg.get("zoho", "mailbox").strip().lower()
            acct = self.cfg.get("zoho", "access_id").strip()
            if acct:
                self._account_id = acct
                return acct
            rows = self.accounts()
            exact, loose = None, []
            for a in rows:
                addrs = [x.lower() for x in account_addresses(a)]
                addr = addrs[0] if addrs else ""
                aid = str(a.get("accountId") or a.get("id") or "")
                if not aid:
                    continue
                if not want:
                    exact = exact or aid          # nothing configured: take the first
                elif want in addrs:
                    exact = aid
                    break
                elif any(want.endswith("@" + x) or x.endswith("@" + want)
                         for x in addrs):
                    loose.append(aid)             # suffix match is a guess: last resort
            if exact:
                self._account_id = exact
                return exact
            if len(set(loose)) == 1:
                self._account_id = loose[0]
                return loose[0]
            shapes = [sorted(a.keys()) for a in rows[:1]]
            raise ZohoError("no mail account matched %r (%d suffix guesses); "
                            "set [zoho] mailbox or access_id in the config. "
                            "Account record keys Zoho returned: %s"
                            % (want, len(loose), shapes))

    def folders(self):
        res = self._api("GET", "/accounts/%s/folders" % self.account_id())
        data = res.get("data") or []
        out = []
        for f in data:
            if isinstance(f, dict):
                out.append(f)
            elif isinstance(f, list):  # some regions nest categories
                out.extend(x for x in f if isinstance(x, dict))
        return out

    def create_folder(self, name, parent_id=None):
        body = {"folderName": name}
        if parent_id:
            body["parentFolderId"] = str(parent_id)
        res = self._api("POST", "/accounts/%s/folders" % self.account_id(), body=body)
        d = res.get("data") or {}
        return str(d.get("folderId") or "")

    def rename_folder(self, folder_id, name):
        # documented as PUT /accounts/{accountId}/folders/{folderIdToRename}
        return self._api("PUT", "/accounts/%s/folders/%s" % (self.account_id(), folder_id),
                         body={"folderName": name})

    def delete_folder(self, folder_id):
        return self._api("DELETE", "/accounts/%s/folders/%s" % (self.account_id(), folder_id))

    # ---------- messages -----------------------------------------------------
    # Zoho's List Emails API requires an explicit `fields` list; its documented
    # default omits status/flagid/size, which the bridge needs. Names below are
    # exactly the ones Zoho's own OpenAPI spec (zohomail-oas/v1/messages.json) allows.
    FIELDS = ("subject,messageId,folderId,fromAddress,toAddress,ccAddress,sender,"
              "receivedTime,sentDateInGMT,size,status,flagid,hasAttachment,summary,threadId")

    def message_view(self, folder_id, start=1, limit=50, sortorder="true"):
        """One page of a folder listing.

        Returns (messages, count) where count is only meaningful when the API
        supplies a total; the documented response is a bare array, so callers
        must page until they get a short page. `sortorder=true` is oldest-first,
        `false` is newest-first (Zoho's default).
        """
        query = {"folderId": folder_id, "start": start,
                 "limit": max(1, min(int(limit), 200)),   # API max is 200
                 "sortBy": "date", "sortorder": str(sortorder).lower(),
                 "fields": self.FIELDS}
        try:
            res = self._api("GET", "/accounts/%s/messages/view" % self.account_id(),
                            query=query)
        except ApiError as e:
            if e.status != 400:
                raise
            # `fields` is required per Zoho's OpenAPI, but older tenants reject
            # unknown/extra values — retry once without it rather than dying.
            query.pop("fields", None)
            res = self._api("GET", "/accounts/%s/messages/view" % self.account_id(),
                            query=query)
        data = res.get("data")
        if isinstance(data, dict):
            msgs = data.get("messages") or []
            total = data.get("messageCount")
            try:
                return msgs, (int(total) if total not in (None, "") else None)
            except (TypeError, ValueError):
                return msgs, None
        return (data or []), None

    def original_message(self, message_id):
        res = self._api("GET", "/accounts/%s/messages/%s/originalmessage"
                        % (self.account_id(), message_id))
        if isinstance(res, (bytes, bytearray)):
            return bytes(res)
        if isinstance(res, dict):
            d = res.get("data")
            if isinstance(d, str):
                return d.replace("\r\n", "\n").encode("utf-8", "replace")
            if isinstance(d, dict):
                for k in ("content", "rfc822", "message", "mailContent"):
                    if isinstance(d.get(k), str):
                        return d[k].replace("\r\n", "\n").encode("utf-8", "replace")
        raise ZohoError("unexpected originalmessage payload: %r" % str(res)[:200])

    def update(self, mode, message_ids, **extra):
        body = {"mode": mode, "messageId": [str(m) for m in message_ids]}
        body.update(extra)
        return self._api("PUT", "/accounts/%s/updatemessage" % self.account_id(), body=body)

    def mark_read(self, ids):    return self.update("markAsRead", ids)
    def mark_unread(self, ids):  return self.update("markAsUnread", ids)
    def set_flag(self, ids, flagid, folder_id=None):
        extra = {"flagid": flagid}
        if folder_id:
            extra.update({"isFolderSpecific": True, "folderId": str(folder_id)})
        return self.update("setFlag", ids, **extra)
    def move(self, ids, dest_folder_id, src_folder_id=None):
        extra = {"destfolderId": str(dest_folder_id)}
        if src_folder_id:
            extra.update({"isFolderSpecific": True, "folderId": str(src_folder_id)})
        return self.update("moveMessage", ids, **extra)

    def delete(self, folder_id, message_id):
        return self._api("DELETE", "/accounts/%s/folders/%s/messages/%s"
                         % (self.account_id(), folder_id, message_id))

    def send(self, from_addr, to_addr, subject, content, mail_format="html",
             cc=None, bcc=None, attachments=None, file_ids=None, save_draft=False):
        """Send (or draft). Body keys are exactly Zoho's SendEmailRequest schema:
        fromAddress/toAddress/ccAddress/bccAddress/subject/content/mailFormat/
        encoding/attachments/mode. Zoho has no fileIds or extraMessageHeaders
        parameter, so client Message-IDs cannot be carried across."""
        body = {
            "fromAddress": from_addr,
            "toAddress": to_addr or "",
            "subject": subject or "",
            "content": content or "",
            "mailFormat": mail_format,
            "encoding": "UTF-8",
        }
        if cc: body["ccAddress"] = cc
        if bcc: body["bccAddress"] = bcc
        if attachments:
            body["attachments"] = [a for a in attachments if isinstance(a, dict)]
        elif file_ids:
            body["attachments"] = [{"attachmentName": "file", "attachmentPath": f,
                                    "storeName": ""} for f in file_ids]
        if save_draft:
            # documented values for this endpoint are "draft" | "template";
            # there is no folderId parameter, so drafts always land in Drafts.
            body["mode"] = "draft"
        return self._api("POST", "/accounts/%s/messages" % self.account_id(), body=body)

    def upload_attachment(self, filename, blob, is_inline=False):
        """Upload one file; returns {attachmentName, attachmentPath, storeName}.

        Zoho's documented response for a single raw upload is that object, and
        for the multipart form-data method it is a list of them.
        """
        refs = self.upload_attachments([(filename, blob, is_inline)])
        if not refs:
            raise ZohoError("attachment upload returned nothing usable")
        return refs[0]

    def upload_attachments(self, items):
        """items: [(filename, bytes, is_inline)] -> [attachment refs].

        One request per isInline group, using the documented multipart method
        (repeated `attach` fields), so inline and normal attachments are not
        mixed. Missing filename/blocked names are skipped, never fatal.
        """
        items = list(items)
        if not items:
            # Nothing to upload is not an error. An attachment-less draft is an
            # ordinary draft; raising here made EVERY APPEND of a plain message
            # fail with "attachment upload returned no attachment reference",
            # so saving a draft from a mail client never worked.
            return []
        out = []
        for inline in (False, True):
            batch = [(n, b) for (n, b, i) in items if bool(i) == inline]
            if not batch:
                continue
            body, ctype = _multipart({}, [("attach", safe_name(n), b) for n, b in batch])
            res = self._api("POST", "/accounts/%s/messages/attachments" % self.account_id(),
                            query={"uploadType": "multipart",
                                   "isInline": "true" if inline else "false"},
                            raw_body=body, ctype=ctype)
            data = res.get("data") if isinstance(res, dict) else None
            rows = data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])
            for row in rows:
                if not isinstance(row, dict):
                    continue
                ref = {k: str(row[k]) for k in ("attachmentName", "attachmentPath",
                                                 "storeName") if row.get(k)}
                if ref:
                    out.append(ref)
                elif row.get("fileId"):                     # older/other response shape
                    out.append({"fileId": str(row["fileId"])})
        if not out:
            raise ZohoError("attachment upload returned no attachment reference")
        return out
