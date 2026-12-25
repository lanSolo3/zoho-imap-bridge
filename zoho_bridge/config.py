"""Configuration for the Zoho Mail API <-> IMAP/SMTP bridge.

Config file (default ~/.zoho-bridge/config.ini):

    [zoho]
    client_id = <from Zoho API Console Self Client>
    client_secret = <secret>
    refresh_token = <filled in by `python -m zoho_bridge.auth`>
    region = auto            ; auto | zoho.com | zoho.eu | zoho.in | zoho.com.au | zoho.com.cn
    mailbox = you@example.com   ; optional when the org has one mail account

    [local]
    imap_host = 127.0.0.1
    imap_port = 1143        ; STARTTLS (Thunderbird, Apple Mail, airmail)
    smtp_host = 127.0.0.1
    smtp_port = 1587        ; STARTTLS
    imaps_port = 993        ; implicit TLS -- what Outlook for Mac wants
    smtps_port = 465        ; implicit TLS; set either to 0 to disable it
    password =               ; optional local password; empty = accept any
    poll_seconds = 45
    backfill_limit = 5000   ; max messages mirrored per folder on SELECT
    full_refresh_seconds = 300   ; minimum gap between full folder mirrors
    full_pass_seconds = 900      ; minimum gap between COMPLETE passes (the only ones that prune rows deleted or moved upstream)

    [cert]
    key = ~/.zoho-bridge/certs/localhost-key.pem
    cert = ~/.zoho-bridge/certs/localhost.pem
"""
import configparser
import os

DEFAULT_PATH = os.path.expanduser("~/.zoho-bridge/config.ini")

_REGIONS = {
    "zoho.com":    {"mail": "https://mail.zoho.com/api",    "oauth": "https://accounts.zoho.com"},
    "zoho.eu":     {"mail": "https://mail.zoho.eu/api",     "oauth": "https://accounts.zoho.eu"},
    "zoho.in":     {"mail": "https://mail.zoho.in/api",     "oauth": "https://accounts.zoho.in"},
    "zoho.com.au": {"mail": "https://mail.zoho.com.au/api", "oauth": "https://accounts.zoho.com.au"},
    "zoho.com.cn": {"mail": "https://mail.zoho.com.cn/api", "oauth": "https://accounts.zoho.com.cn"},
}
REGION_ORDER = ["zoho.com", "zoho.eu", "zoho.in", "zoho.com.au", "zoho.com.cn"]

DEFAULTS = {
    "zoho": {"client_id": "", "client_secret": "", "refresh_token": "",
             "region": "auto", "mailbox": "", "access_id": ""},
    "local": {"imap_host": "127.0.0.1", "imap_port": "1143",
              "smtp_host": "127.0.0.1", "smtp_port": "1587",
              # SSL-on-connect ports. NOT 993/465: macOS (like all BSDs) refuses
              # to bind ports below 1024 without root, so the defaults would
              # silently never start. Use 993/465 only under sudo/launchd-as-root.
              "imaps_port": "1993", "smtps_port": "1465",
              "password": "", "poll_seconds": "45",
              "backfill_limit": "5000",
              "full_refresh_seconds": "300",
              # A COMPLETE pass is the only thing that prunes rows deleted or
              # moved upstream; the cheap newest-first page only completes for
              # folders of <=200 messages.
              "full_pass_seconds": "900",
              "log_commands": "0",    # 1 = log every IMAP command (diagnostics)
              "record_session": "0",  # 1 = dump the verbatim IMAP conversation
              "record_file": ""},     # default ~/.zoho-bridge/imap-session.log
    "cert": {"key": "~/.zoho-bridge/certs/localhost-key.pem",
             "cert": "~/.zoho-bridge/certs/localhost.pem"},
}


class Config:
    def __init__(self, path=None):
        # main.py passes --config default=None; never hand None to expanduser
        self.path = os.path.expanduser(path) if path else DEFAULT_PATH
        self.cp = configparser.ConfigParser(interpolation=None)
        for sect, vals in DEFAULTS.items():
            self.cp[sect] = dict(vals)
        if os.path.exists(self.path):
            self.cp.read(self.path)

    def get(self, sect, key, fallback=""):
        return self.cp.get(sect, key, fallback=DEFAULTS.get(sect, {}).get(key, fallback))

    def set_and_save(self, sect, key, value):
        if not self.cp.has_section(sect):
            self.cp.add_section(sect)
        self.cp.set(sect, key, value)
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w") as f:
            self.cp.write(f)
        os.chmod(self.path, 0o600)

    # ---- derived helpers -------------------------------------------------
    def regions(self):
        r = self.get("zoho", "region").strip().lower()
        if r and r != "auto":
            r = r if r in _REGIONS else "zoho." + r.replace("zoho.", "")
            return [r]
        return list(REGION_ORDER)

    def mail_base(self, region):
        return _REGIONS[region]["mail"]

    def oauth_base(self, region):
        return _REGIONS[region]["oauth"]

    def cert_paths(self):
        return (os.path.expanduser(self.get("cert", "key")),
                os.path.expanduser(self.get("cert", "cert")))

    def db_path(self):
        d = os.path.dirname(self.path)
        return os.path.join(d, "bridge.db")
