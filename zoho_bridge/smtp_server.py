"""Tiny SMTP server on localhost that sends through the Zoho Mail API.

Outlook/Mac Mail will AUTH LOGIN with any password (or the configured local
password), hand us the RFC822 message, and we rebuild it as API fields:
plain/html bodies, uploaded attachments (fileIds), To/Cc/Bcc from RCPT TO.
"""
import base64
import email.policy
import email.utils
import re
import socketserver
import ssl
import socket
import traceback
from email import message_from_bytes
from email.utils import parseaddr

from zoho_bridge.localcert import make_ssl_context


def _best_body(msg):
    """Return (content, mail_format). Prefer html when present."""
    html, text = None, None
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_disposition() == "attachment":
                continue
            ct = part.get_content_type()
            if ct == "text/html" and html is None:
                try:
                    html = part.get_content()
                except Exception:
                    html = str(part.get_payload())
            elif ct == "text/plain" and text is None:
                try:
                    text = part.get_content()
                except Exception:
                    text = str(part.get_payload())
    else:
        ct = msg.get_content_type()
        try:
            body = msg.get_content()
        except Exception:
            body = str(msg.get_payload())
        if ct == "text/html":
            html = body
        else:
            text = body
    if html is not None:
        return html, "html"
    return (text or ""), "plaintext"


def _addr_of(arg):
    """'FROM:<a@b> SIZE=10' or a bare 'a@b' -> the address, or ''.

    Only matching <...> meant `RCPT TO:carol@z` (legal per RFC 5321) was
    silently dropped while the server still answered 250 OK.
    """
    arg = (arg or "").strip()
    m = re.search(r"<([^>]*)>", arg)
    if m:
        return m.group(1).strip()
    tail = re.sub(r"^[A-Za-z]+\s*[:=]\s*", "", arg)      # strip FROM:/TO:/SIZE= prefixes
    return tail.strip() or ""


def _all_addrs(value):
    """Split an address header into its individual address objects."""
    if not value:
        return []
    try:
        return [a for (_n, a) in email.utils.getaddresses([str(value)]) if a]
    except Exception:
        return [str(value)]


def _attachments(msg):
    out = []
    if not msg.is_multipart():
        return out
    for part in msg.walk():
        if part.get_content_type().startswith("message/"):
            continue                     # an attached .eml is one part, not a source of parts
        disp = part.get_content_disposition()
        # Inline images carry a filename too — Outlook signature images are
        # "Content-Disposition: inline; filename=...", and dropping them broke
        # every HTML message that had one.
        if disp == "attachment" or part.get_filename():
            try:
                blob = part.get_payload(decode=True)
                if blob is None:          # undecodable payload: never send base64 soup
                    blob = str(part.get_payload()).encode("utf-8", "replace")
            except Exception:
                blob = b""
            name = part.get_filename() or "attachment.bin"
            out.append((name, blob, disp == "inline"))
    return out


class SmtpHandler(socketserver.StreamRequestHandler):
    def setup(self):
        super().setup()
        # every line of this handler is tagged with the peer so concurrent
        # clients can be told apart in a shared log
        # a counter rather than "ip:port": the port made log readers redact the
        # whole tag as if it were a secret, which hid the very lines being read
        try:
            n = getattr(self.server, "_sid", 0) + 1
            self.server._sid = n
            self.sid = "#%d %s" % (n, self.client_address[0])
        except Exception:
            self.sid = "?"
        self.tls = False
        self.recipients = []
        self.mail_from = None
        self.auth_user = None
        self.aborted = False
        if getattr(self.server, "implicit_tls", False):
            # implicit TLS (SMTPS): the TLS handshake is the first thing on
            # the wire, so clients can just tick "Use SSL to connect".
            #
            # Look at the first bytes BEFORE wrapping. A TLS ClientHello begins
            # with the 0x16 handshake record; anything else is plaintext, and
            # "UNKNOWN_PROTOCOL" on this port almost always means the client is
            # configured for STARTTLS or plain SMTP. The peek has to happen
            # here: after a failed wrap_socket the SSLSocket has already
            # consumed the buffer, so there is nothing left to look at.
            head = b""
            try:
                self.request.settimeout(3.0)
                head = self.request.recv(8, socket.MSG_PEEK)
            except Exception:
                pass
            self._head = head
            try:
                ctx = make_ssl_context(self.server.cfg)
                self.request = ctx.wrap_socket(self.request, server_side=True)
                self.rfile = self.request.makefile("rb")
                self.wfile = self.request.makefile("wb")
                self.tls = True
            except (ssl.SSLError, OSError) as e:
                peek = getattr(self, "_head", b"")
                first = peek.split(b" ")[0].decode("ascii", "replace").upper()
                hint = ""
                if first in ("EHLO", "HELO"):
                    starttls = self.server.cfg.get("local", "smtp_port") or 1587
                    hint = (' — the client sent plaintext %s. This port requires '
                            'implicit TLS: either tick "Use SSL to connect" on %s, '
                            'or point the client at the STARTTLS port %s.'
                            % (first,
                               getattr(self.server, "server_address", ("", 0))[1],
                               starttls))
                self.server.log("SMTPS handshake failed: %s%s" % (e, hint))
                self.aborted = True

    def _log(self, msg):
        self.server.log("smtp[%s] %s" % (self.sid, msg))

    def say(self, line):
        self._log("-> %s" % str(line)[:120])
        self.wfile.write((line + "\r\n").encode())
        self.wfile.flush()

    def readline_clean(self):
        line = self.rfile.readline()
        if not line:
            return None
        return line.decode("utf-8", "replace").rstrip("\r\n")

    def handle(self):
        srv = self.server
        if getattr(self, "aborted", False):
            return
        self.say("220 zoho-bridge ESMTP")
        while True:
            try:
                line = self.readline_clean()
            except OSError:
                return
            if line is None:
                return
            if not line.strip():
                continue  # ignore blank lines between commands (as real servers do)
            verb = line.split(None, 1)[0].upper()
            arg = line.split(None, 1)[1] if " " in line else ""
            # AUTH carries credentials; the mechanism alone is worth logging
            self._log("<- %s%s" % (verb, "" if verb == "AUTH"
                                   else (" " + arg[:120]) if arg else ""))
            # RFC 5321: a transaction needs a mailbox owner. Without this the
            # listener was an open relay whenever smtp_host was not loopback.
            if verb in ("MAIL", "RCPT", "DATA", "SEND", "SOML", "SAML"):
                if srv.cfg.get("local", "password") and not self.auth_user:
                    self.say("530 5.7.0 Authentication required")
                    continue
            try:
                if verb in ("EHLO", "HELO"):
                    self.recipients = []
                    self.mail_from = None
                    caps = ["250-zoho-bridge", "250-SIZE 52428800", "250-8BITMIME"]
                    if not self.tls:
                        caps.append("250-STARTTLS")
                    caps.append("250-AUTH PLAIN LOGIN")
                    caps.append("250 HELP")
                    for c in caps[:-1]:
                        self.say(c)
                    self.say(caps[-1])
                elif verb == "STARTTLS":
                    key, crt = srv.cfg.cert_paths()
                    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                    ctx.load_cert_chain(crt, key)
                    self.say("220 Ready to start TLS")
                    self.request = ctx.wrap_socket(self.request, server_side=True)
                    self.rfile = self.request.makefile("rb")
                    self.wfile = self.request.makefile("wb")
                    self.tls = True
                    self._log("STARTTLS complete")
                elif verb == "AUTH":
                    self.do_auth(arg)
                elif verb == "MAIL":
                    # RFC 5321 4.1.1.3: MAIL FROM starts a new mail transaction
                    # and discards any previous recipients. Forgetting this
                    # leaked the previous message's recipients into the next one.
                    self.recipients = []
                    self.mail_from = _addr_of(arg)
                    self.say("250 OK")
                elif verb == "RCPT":
                    addr = _addr_of(arg)
                    if addr and addr.lower() not in [x.lower() for x in self.recipients]:
                        self.recipients.append(addr)
                    self.say("250 OK")
                elif verb == "DATA":
                    self.say("354 End data with <CR><LF>.<CR><LF>")
                    self.do_data()
                elif verb == "RSET":
                    self.recipients, self.mail_from = [], None
                    self.say("250 OK")
                elif verb == "NOOP":
                    self.say("250 OK")
                elif verb == "QUIT":
                    self.say("221 Bye")
                    return
                else:
                    self.say("500 unrecognized command")
            except ssl.SSLError:
                return
            except Exception as e:
                srv.log("smtp error while handling %s: %s: %s\n%s"
                        % (verb, type(e).__name__, e, traceback.format_exc(limit=8)))
                try:
                    self.say("451 temporary failure")
                except OSError:
                    return

    def do_auth(self, arg):
        srv = self.server
        want = srv.cfg.get("local", "password")
        parts = arg.split()
        user = pw = None
        try:
            if parts and parts[0].upper() == "PLAIN":
                initial = parts[1] if len(parts) > 1 else None
                if initial == "=":                    # RFC 4954: client cancels
                    self.say("535 authentication cancelled")
                    return
                if initial is None:
                    self.say("334 ")                  # challenge for the whole blob
                    initial = self.readline_clean() or ""
                blob = base64.b64decode(initial)
                chunks = blob.split(b"\x00")
                if len(chunks) >= 3:                 # authzid \0 user \0 pass
                    user, pw = chunks[1].decode(), chunks[2].decode()
                elif len(chunks) == 2:               # user \0 pass
                    user, pw = chunks[0].decode(), chunks[1].decode()
                else:
                    raise ValueError("malformed PLAIN")
            elif parts and parts[0].upper() == "LOGIN":
                # the initial response (username) is optional per RFC 4954
                if len(parts) > 1:
                    user = base64.b64decode(parts[1]).decode()
                else:
                    self.say("334 " + base64.b64encode(b"Username:").decode())
                    u = self.readline_clean()
                    if u is None:
                        return
                    user = base64.b64decode(u).decode()
                self.say("334 " + base64.b64encode(b"Password:").decode())
                p = self.readline_clean()
                if p is None:
                    return
                pw = base64.b64decode(p).decode()
            else:
                self.say("504 unsupported mechanism")
                return
        except Exception:
            self.say("535 malformed auth")
            return
        if want and pw != want:
            self.say("535 authentication failed")
            return
        self.auth_user = user
        self.say("235 authenticated")

    def do_data(self):
        srv = self.server
        lines = []
        while True:
            line = self.rfile.readline()
            if not line:
                self.say("421 connection lost")
                return
            if line in (b".\r\n", b".\n"):
                break
            if line.startswith(b".."):
                line = line[1:]
            lines.append(line)
        raw = b"".join(lines)
        try:
            msg = message_from_bytes(raw, policy=email.policy.default)
        except Exception as e:
            srv.log("malformed message from %s (%d bytes): %s: %s\n%s"
                    % (self.sid, len(raw), type(e).__name__, e,
                       traceback.format_exc(limit=6)))
            self.say("554 malformed message: %s" % str(e)[:100])
            return
        subject = str(msg.get("Subject") or "")
        content, fmt = _best_body(msg)
        frm = parseaddr(str(msg.get("From") or ""))[1] or srv.cfg.get("zoho", "mailbox")
        cc = str(msg.get("Cc") or "").strip() or None
        # RCPT TO carries everyone; Zoho wants To/Cc/Bcc separately, so peel the
        # Bcc header addresses out of the To list instead of showing them all.
        bcc_addrs = {parseaddr(str(a))[1].lower() for a in _all_addrs(msg.get("Bcc"))}
        cc_addrs = {parseaddr(str(a))[1].lower() for a in _all_addrs(msg.get("Cc"))}
        to_addrs = [a for a in self.recipients
                    if a.lower() not in bcc_addrs and a.lower() not in cc_addrs]
        self._log("DATA %d bytes | from=%s | rcpt-to=%s | subject=%r"
                  % (len(raw), frm, to_addrs or self.recipients, subject[:70]))
        try:
            refs = []
            items = _attachments(msg)
            if items:
                refs = srv.client.upload_attachments(items)   # raises if it fails
                if len(refs) < len(items):
                    raise Exception("uploaded %d of %d attachments" % (len(refs), len(items)))
            srv.client.send(frm, ", ".join(to_addrs) or ", ".join(self.recipients),
                            subject, content, mail_format=fmt, cc=cc,
                            bcc=", ".join(sorted(bcc_addrs)) or None,
                            attachments=refs or None)
            self._log("Zoho accepted it (%d attachment ref(s))" % len(refs))
            self.say("250 OK queued via Zoho API")
        except Exception as e:
            # fail loudly rather than send a mail that is missing its
            # attachments — and say enough for the client to show the reason
            # instead of a bare "see bridge log"
            srv.log("send failed for %s -> %s: %s: %s\n%s"
                    % (frm, to_addrs or self.recipients, type(e).__name__, e,
                       traceback.format_exc(limit=8)))
            self.say("451 send failed: %s" % str(e).replace("\r\n", " ")[:100])


class SmtpServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, addr, cfg, client, log=print, implicit_tls=False):
        super().__init__(addr, SmtpHandler)
        self.cfg = cfg
        self.client = client
        self.log = log
        self.implicit_tls = implicit_tls
