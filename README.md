# zoho-imap-bridge

> [!WARNING]
> **EXPERIMENTAL SOFTWARE: This project may delete or destroy email.** Use it
> only with test accounts or mailboxes you can safely recover. Back up important
> mail before using the bridge.

Talks to **Zoho Mail's documented REST API** (the protocol Zoho webmail itself
uses) and exposes an ordinary **IMAP + SMTP server on localhost**, so Outlook —
or any IMAP client — can use a Zoho mailbox **without enabling IMAP/POP in
Zoho** and without an app password.

```
Outlook ──IMAPS─> 127.0.0.1:993 ──┐        (SSL on connect — Outlook for Mac)
Outlook ──SMTPS─> 127.0.0.1:465 ──┤
                                  ├─ Python (stdlib only) ──HTTPS──> mail.zoho.<region>/api
other clients ──IMAP/SMTP + STARTTLS: 1143 / 1587                   (OAuth 2.0 refresh token)
```

No third-party Python packages. Tested on Python 3.9 (macOS system Python).

## Status — what is verified and what is not

| Layer | State |
|---|---|
| IMAP server protocol behaviour (STARTTLS, `LOGIN` **and** `AUTHENTICATE PLAIN` incl. SASL-IR, LIST/LSUB, SELECT/EXAMINE/UNSELECT, STATUS, FETCH incl. literals/`BODY[n]`/BODYSTRUCTURE/ENVELOPE, STORE flag sync both ways, MOVE, EXPUNGE/CLOSE, APPEND, SEARCH, IDLE push, UID variants, CREATE/RENAME/DELETE, NAMESPACE, ID/CHECK/ENABLE, `NO` (not `BAD`) for unsupported extensions like THREAD/QUOTA/COMPRESS, NOOP/LOGOUT) | **Verified** — 65 checks in `tests/test_protocol.py` against a stub backend using Python's own `imaplib` plus raw TLS sockets |
| SMTP server (STARTTLS, `AUTH PLAIN`/`LOGIN` incl. initial response, MAIL/RCPT/DATA, MIME rebuild, attachment upload, header preservation) | **Verified** — same suite + `tests/test_main_smoke.py` driving the real `python -m zoho_bridge.main` entry point |
| Implicit TLS listeners (IMAPS 993 / SMTPS 465, i.e. Outlook for Mac's "Use SSL to connect"; greeting/EHLO correctly stop offering STARTTLS there) | **Verified** — `IMAP4_SSL`/`SMTP_SSL` checks in both suites |
| Mapping onto the **Zoho API** (parameter names, request bodies, response field meanings) | **Verified against Zoho's published docs and its own OpenAPI spec** (`zohomail-oas/v1/messages.json` + `folders.json`), locked in by `tests/test_zoho_payloads.py` — see "API contract" below. **Still not run against a real mailbox**: `--selftest` (and `--selftest --writes`) does that in one command. |

## Moving it to another Mac

The bundle is self-contained and contains **no credentials** — no refresh
token, no client secret, no private key, no mail cache (the build script
refuses to emit if it finds anything credential-shaped):

```
zoho-imap-bridge-1.0.0/
  setup.sh            checks python + openssl, makes the cert, prints next steps
  run_tests.sh        runs all three offline suites
  make_bundle.sh      rebuilds the bundle (with the credential gate)
  com.zohobridge.plist launchd template
  README.md
  zoho_bridge/        9 modules, stdlib only
  tests/              3 suites
```

On the new Mac:

```bash
shasum -a 256 -c SHA256SUMS        # optional: verify the download
unzip zoho-imap-bridge-1.0.0.zip
cd zoho-imap-bridge-1.0.0
sh setup.sh                        # python/openssl check + local cert
sh run_tests.sh                    # all offline, no credentials needed
sh setup.sh --client-id <id>       # authorize: browser + your 2FA at Zoho
python3 -m zoho_bridge.main --selftest
sudo security add-trusted-cert -d -r trustRoot \
  -k /Library/Keychains/System.keychain ~/.zoho-bridge/certs/localhost.pem
python3 -m zoho_bridge.main
```

Requirements: macOS with Python 3.9+ (the system `python3` is fine) and
`openssl` (`/usr/bin/openssl` on macOS is enough; `mkcert` also works).
Nothing else — no pip installs, no venv.

Two ways to authorize the new machine:

* **Re-run the bootstrap there** (recommended): you get a second refresh token;
  Zoho allows 20 per client, and you can revoke the old one under Connected Apps.
* **Copy `~/.zoho-bridge/config.ini`** from the first Mac — a refresh token is
  not machine-bound. Then also copy `certs/` and re-run the `add-trusted-cert`
  command on the new Mac, since cert trust is per machine.

Ports 993/465/1143/1587 are per-machine, so Outlook on each Mac talks to the
bridge on that same Mac. Run one bridge per mailbox.

## API contract (what the code is built on)

Verified against Zoho's docs and OpenAPI spec, not guessed:

| Thing | Zoho's documented behaviour | Where it matters |
|---|---|---|
| List Emails | `GET /accounts/{id}/messages/view` **requires** a `fields` param; sort param is `sortorder` (`true` = oldest first); `limit` max **200**; the answer is a bare array with **no total**, so callers page until a short page | `api.message_view`, `Server.reconcile` |
| Message rows | `status` = `"1"` read / `"0"` unread (the Search API uses the words `read`/`unread`); `flagid` = `flag_not_set`\|`info`\|`important`\|`followup` (Search uses numbers); dates are **ms epochs** in `receivedTime`/`sentDateInGMT`; `size` is a string | `store.flags_from_summary`, `store._epoch` |
| Updatemessage | `PUT /accounts/{id}/updatemessage` with `mode` + `messageId[]`; `moveMessage` needs `destfolderId`; `setFlag` needs `flagid` | `api.update/move/set_flag` |
| Delete message | `DELETE /accounts/{id}/folders/{folderId}/messages/{messageId}` | `api.delete`, EXPUNGE |
| Send | `POST /accounts/{id}/messages`; attachments are an `attachments: [{attachmentName, attachmentPath, storeName}]` array from the Upload Attachments API — **there is no `fileIds` and no `extraMessageHeaders`**, so a client Message-ID cannot be carried across | `smtp_server.do_data`, `api.send` |
| Folders | `POST /folders {folderName[, parentFolderId]}`, `PUT /folders/{id}` (rename), `DELETE /folders/{id}`; Zoho names its junk folder **Spam** | `api.*_folder`, `sync_folders` |

Consequences you should know about: sent mail gets Zoho's own headers (Outlook
threading of *sent* items is server-side), and a folder bigger than
`[local] backfill_limit` (default 5000) is only mirrored up to that bound.
Full folder mirrors are throttled by `[local] full_refresh_seconds` (default
300) so repeatedly opening a folder doesn't re-page it; new mail still arrives
on the cheap newest-first poll, which is what IDLE/NOOP use.

## 1. Get Zoho OAuth credentials

**The Client ID is not your email or your Zoho account number** — it is the
identifier Zoho's API console issues for an application you register there
(shaped like `1000.xxxxxxxxxxxx…`). Zoho's docs: "After registration, Zoho
issues the following credentials for your application: Client ID … Client
Secret", and both are permanent.

1. Open <https://api-console.zoho.com> signed in to the same Zoho organization
   as your mailbox → **GET STARTED** (or **ADD CLIENT**, top right) → choose the
   client type. Two options work:
   * **Self Client** — "for personal scripts and automation tools", needs *no
     additional details* (no redirect URI). Recommended for this bridge.
   * **Server-based Application** — needs Client Name, Homepage URL and
     Authorized Redirect URIs; set the redirect to
     `http://127.0.0.1:8989/callback` if you want the `--browser` flow.
2. Add the scopes below, then copy the **Client ID** (and keep the **Client
   Secret** handy — the bootstrap prompts for it so it never lands in your shell
   history):
   ```
   # reading and mirroring
   ZohoMail.accounts.READ, ZohoMail.folders.READ, ZohoMail.messages.READ,
   # writing mail: move, flag, read/unread, drafts
   ZohoMail.messages.CREATE, ZohoMail.messages.UPDATE, ZohoMail.messages.DELETE,
   # writing mailboxes: create, rename, delete
   ZohoMail.folders.CREATE, ZohoMail.folders.UPDATE, ZohoMail.folders.DELETE
   ```
   That is exactly what `zoho_bridge.auth` requests by default (`DEFAULT_SCOPES`
   in `zoho_bridge/auth.py`), so keep the two lists in step.

   **The two folder-write scopes are easy to miss and they are not optional.**
   Without `ZohoMail.folders.UPDATE` and `ZohoMail.folders.DELETE`, Zoho answers
   folder rename and delete with `401 INVALID_OAUTHSCOPE` — which looks exactly
   like a revoked refresh token until you read the errorCode. The bridge now
   says so explicitly instead.

   **Scopes are granted by the client's configuration in the console, not by the
   authorize URL.** Adding a scope to `DEFAULT_SCOPES` and re-running the
   bootstrap grants nothing on its own: edit the client's scope list in the API
   console, save, then press **Generate Code** for a fresh one-time code and
   exchange that.
3. Authorize, either way:
   ```bash
   cd zoho-imap-bridge
   # (a) Self Client: press "Generate Code" in the console and paste it here.
   #     2FA already happened when you signed in to the console.
   python3 -m zoho_bridge.auth --client-id <client_id> [--grant <code>]

   # (b) Server-based app with the redirect URI above: the browser does the 2FA.
   python3 -m zoho_bridge.auth --client-id <client_id> --browser
   ```
   The Self Client route needs no registered URL, so prefer it unless Zoho
   accepts your `http://127.0.0.1` callback — if it doesn't, use (a). If your
   mailbox is outside the US data centre, create the client in the matching
   console (`api-console.zoho.eu`, `.in`, `.com.au`, `.com.cn`) and add
   `--region zoho.eu` etc.

   Route (b) opens Zoho's own login page: sign in and answer whatever 2FA you
   use (OneAuth, TOTP app, SMS, security key) — **that is the only place your
   password or a code is ever entered.** The script catches the redirect on
   `127.0.0.1:8989`, checks the `state` parameter, and stores the resulting
   long-lived refresh token. `--no-open` just prints the URL.
4. Set your mailbox address if the org has several:
   ```bash
   # edit ~/.zoho-bridge/config.ini
   [zoho]
   mailbox = you@example.com
   ```
5. Verify against the live API before configuring Outlook:
   ```bash
   python3 -m zoho_bridge.main --selftest
   ```
   It prints accounts, folders, a sample INBOX record (including the raw key
   names Zoho returned) and fetches one full message. Add `--writes` to also
   exercise the mutating endpoints on one throwaway draft — it creates it,
   marks it read/unread, flags and unflags it, then deletes it, so nothing
   else in the mailbox is touched.

## 2FA / MFA: how it interacts

* **2FA happens once, in the browser, at Zoho.** The bridge never handles your
  password, TOTP seed, or push prompt — it holds an OAuth refresh token scoped
  to those mail permissions.
* **Nothing to do day to day.** Access tokens last an hour and the bridge
  refreshes them itself. Zoho refresh tokens do not expire by age.
* **What *does* revoke the token** (Zoho's documented behaviour): changing your
  Zoho password, **turning 2FA on or re-configuring it**, revoking the app
  under [Connected Apps](https://accounts.zoho.com/u/home#/security), or
  issuing a 21st refresh token for the same client (Zoho caps 20 per user per
  client and silently drops the oldest). The bridge then logs
  `the refresh token was likely revoked by Zoho … Re-run: python3 -m
  zoho_bridge.auth` — re-run that one command, approve in the browser, restart
  the bridge. Mail keeps flowing in the meantime? No — it 401s until you re-run.
* **Comparison with the IMAP route you're avoiding:** with 2FA enabled, Zoho
  requires an *application-specific password* for IMAP — a 12-character
  credential that never expires, grants the whole mailbox with no scopes, and
  is easy to forget about. The OAuth token here is scoped, revocable in one
  click, and visible in your account's authorized-apps list.
* **Your local Outlook password is separate.** Whatever you put in
  `[local] password` (please set one) only gates the localhost listeners; it is
  never sent to Zoho.

## 2. Run the bridge

```bash
python3 -m zoho_bridge.main
```

First run generates a self-signed cert for `localhost`
(`~/.zoho-bridge/certs/`) and prints the one-time macOS trust command:

```bash
sudo security add-trusted-cert -d -r trustRoot \
  -k /Library/Keychains/System.keychain ~/.zoho-bridge/certs/localhost.pem
```

Without trusting it, Outlook will complain about the certificate on every
connection (or refuse). Alternatively point `[cert]` at any cert you prefer.

### Keep it running (macOS launchd)

```bash
mkdir -p ~/Library/LaunchAgents
sed "s#__USER__|$USER|g; s#__DIR__|$HOME/zoho-imap-bridge|g" \
  com.zohobridge.plist > ~/Library/LaunchAgents/com.zohobridge.plist
launchctl load ~/Library/LaunchAgents/com.zohobridge.plist
tail -f /tmp/zoho-bridge.log
```

On Windows, run `python -m zoho_bridge.main` under Task Scheduler ("at logon")
on the *same machine as Outlook*. `openssl` is needed only to create the cert;
if it is missing, generate the two PEM files elsewhere and copy them to the
`[cert]` paths.

## 3. Outlook for Mac

Outlook for Mac has **no "accept this certificate" prompt** — it only uses
certs macOS already trusts, and its account editor is built around implicit
SSL. So the bridge listens on the SSL ports too, and the trust command in step
2 is mandatory, not optional.

Outlook → menu bar → **Outlook** → **Settings (Preferences)** → **Accounts** →
**Manage Accounts** → **+** (Other app / IMAP) → then **Advanced**:

| Setting | Value |
|---|---|
| Description / Full name / Email | anything / your name / your Zoho address |
| Account type | IMAP |
| Incoming server | `localhost`, port **1993**, tick **Use SSL to connect** |
| Outgoing server | `localhost`, port **1465**, tick **Use SSL to connect** |
| Username | your Zoho address |
| Password | the `[local] password` you set (anything if you left it empty) |

Tick **Override default port** if the port fields stay greyed out. Because the
bridge speaks TLS on connect there, STARTTLS is not involved at all on these
ports — and if the account wizard stalls, **Accounts → Advanced → Re-Add
Account** usually succeeds once the cert is trusted.

The STARTTLS listeners stay up for other clients:

| Setting | Value |
|---|---|
| Incoming (IMAP) server | `localhost`, port **1143**, encryption **STARTTLS** |
| Outgoing (SMTP) server | `localhost`, port **1587**, encryption **STARTTLS** |

Ports are `[local] imap_port / smtp_port / imaps_port / smtps_port` (set a
port to `0` to disable that listener).

**Why 1993/1465 and not 993/465:** macOS (like all BSDs) refuses to bind ports
below 1024 without root, so the standard SSL ports fail silently for a normal
user — verified here: `bind(("127.0.0.1", 993))` → EACCES, 1993 binds fine.
The defaults are therefore unprivileged. To use 993/465 anyway, run the bridge
as root (launchd job with `UserName=root`, or sudo) and set
`imaps_port=993` / `smtps_port=465`; the bridge now says so explicitly when a
privileged port cannot be bound.

Set a `[local] password` — otherwise anything running as your user can read
the mailbox through these ports. Mail data is cached in
`~/.zoho-bridge/bridge.db` (message bodies, LRU-capped); delete that file to
wipe the cache.

Note: "New Outlook for Windows" only speaks Microsoft-Graph/Exchange, not
IMAP — this bridge is for Outlook for Mac, classic Outlook on Windows,
Thunderbird, Apple Mail, airmail, etc.

## More than one account

One config file = one account = one mirror and one port pair. Nothing in the
bridge is global except the TLS certificate, so a second account is a second
instance rather than a code change:

```bash
mkdir -p ~/.zoho-bridge-acct2

# 1. Bootstrap the second account into its own config. It needs its own Self
#    Client and its own one-time code — refresh tokens are per account.
python3 -m zoho_bridge.auth --config ~/.zoho-bridge-acct2/config.ini \
        --client-id <the second account's client id>

# 2. In that file give it its own ports and a different local password:
#      [local]
#      password   = <a different local password>
#      imaps_port = 1994
#      smtps_port = 1466
#      imap_port  = 1144     (optional, STARTTLS)
#      smtp_port  = 1588     (optional, STARTTLS)

# 3. Run it alongside the first instance
python3 -m zoho_bridge.main --config ~/.zoho-bridge-acct2/config.ini
```

Then add a **second account** in the mail client: server `localhost`, port
`1994`, "Use SSL to connect", the second account's email address as the
username, and that config's `[local] password`.

What is per-account and what is shared:

| | per account | shared |
|---|---|---|
| mirror database | `<config dir>/bridge.db` | |
| OAuth refresh token | its own config file | |
| ports | whatever you set | |
| TLS certificate | | one localhost cert — trust the CA once |
| IMAP username | not verified | `LOGIN` checks only the password |

Notes worth knowing:

- **The database lives next to its config file**, so two configs never share a
  mirror. The consequence is that a second account starts empty and mirrors from
  scratch, so its first sync of a large folder takes a while.
- **`imaps_port` and `smtps_port` accept comma-separated lists**, e.g.
  `imaps_port = 993,1993`. Each is bound in turn and the ones that fail are
  skipped with a note instead of aborting the start — 993 and 465 need root on
  macOS, which is why the default config lists both.
- **The username is not checked.** The port and the password identify the
  account, so use a distinct `[local] password` per account or the client cannot
  keep them apart.
- **If you enable the session recorder** (`record_session = 1`), set a distinct
  `record_file` per account, or both instances append to the same file.
- **Under launchd**, copy `com.zohobridge.plist` to `com.zohobridge.acct2.plist`,
  change the `Label`, and add `--config` with its path to `ProgramArguments`.

Verified with two instances running side by side (1993 and 1994, separate
databases, each authenticating with its own password); the second was then
removed, since pointing it at the same Zoho account only duplicates the mirror.

## Review round (v1.2.0)

Two independent line-by-line reviews ran over the code; every confirmed finding
is fixed and covered by a new assertion. The ones that would have hurt most:

* **`FETCH (RFC822.SIZE)` marked mail as read on Zoho** — item matching was a
  substring test, so Outlook's routine list-sync fetch set `\Seen` and pushed
  `markAsRead`. Content items are now matched exactly and `\Seen` follows
  RFC 3501 \F: set for non-PEEK content fetches, never for PEEK.
* **UID handling could destroy the wrong mail**: `UID MOVE` parsed UIDs as
  sequence numbers, `UID SEARCH` answered with sequence numbers, a UID that
  did not exist fell back to message 1, and `UID EXPUNGE 5` deleted *every*
  message marked `\Deleted`. Fixed; UIDs now survive renumbering and
  `UIDVALIDITY` is per folder instead of a hardcoded 1.
* **`MOVE` announced wrong `EXPUNGE` numbers** (assuming moved mail was the
  mailbox tail), desynchronising a client's sequence cache; reconcile's prune
  renumbers too, and a listing that would remove more than half the mirror is
  deferred rather than trusted.
* **Attachments were broken twice over**: the upload response was read as
  `fileId` (Zoho returns `attachmentName`/`attachmentPath`/`storeName`), send
  took `fileIds` (Zoho takes an `attachments` array), the APPEND path extended
  a list with a dict's *keys*, and inline images (`Content-Disposition:
  inline; filename=…` — Outlook signatures) were dropped entirely.
* **Ports**: the SSL defaults were 993/465, which a non-root user cannot bind
  on macOS, so the listeners Outlook for Mac needs would never have started.
* **`MAIL FROM` did not reset the recipient list** → a second message on the
  same connection also went to the first message's recipients.
* **SMTP never checked authentication** — `MAIL`/`RCPT`/`DATA` were accepted
  with no AUTH even when `[local] password` was set (an open relay on a
  non-loopback bind). Now 530, plus a startup warning for non-loopback hosts
  without a password.
* **Search**: `NOT X` matched X positively, `OR` skipped its operands, unknown
  keys matched everything, and `SEARCH SINCE` or a bad date crashed with a
  traceback. Rewritten as a bounded recursive parser.
* **ENVELOPE** put the display name in the ADL slot and the raw RFC 822 Date
  header in the date-time slot; quoted mailbox names were truncated at the
  first space (`SELECT "My Folder"` → `"My`, and `CREATE` made a folder named
  `"My`); BODYSTRUCTURE had the disposition in the encoding slot;
  `LSUB`/`LIST-EXTENDED`/`ENABLE` answered with the wrong untagged shape.
* Smaller: `internaldate` mangled half-hour offsets (+0530 → +0550),
  `store.refresh` crashed on a missing `folder_meta` row or non-numeric size,
  `ConfigParser` interpolation broke on a `%` in the local password, bare
  `RCPT TO:x@y` was dropped while answering 250, `AUTH PLAIN` without an
  initial response returned 504 instead of a 334 challenge, IDLE could swallow
  a `DONE` split across TCP segments and ignored `poll_seconds`, `{N}` literal
  detection fired on any argument ending in `{digits}`, `read_line` grew
  without bound, and account matching could pick a suffix-relative mailbox.

### Known limitations left in place (deliberate, not overlooked)

* The reconcile lock is held across the paged API calls, so a slow Zoho
  response delays other sessions' SELECT/NOOP.
* If your client strips the `Bcc:` header (most do — it is envelope-only), Bcc
  recipients cannot be distinguished from To and land in To.
* `SEARCH TEXT/BODY` covers cached subjects and senders, not full bodies;
  `NEW`/`RECENT` are approximations.
* BODYSTRUCTURE is right for simple and multipart messages but not exhaustive
  for exotic nesting; `BODY[n]` section fetches (what clients use for
  attachments) are exact, and `BODY[]<offset.size>` partials are honoured.
* No socket timeout on IMAP reads: a client that vanishes without a FIN keeps
  its thread until it reconnects (`read_line` is capped at 1 MiB).
* The SQLite cache has no migration story — adding a column means deleting
  `bridge.db`. It is a cache; Zoho stays the source of truth.
* `originalmessage` bodies are normalised CRLF→LF before caching, and the body
  cache is bounded by row count (3000), not bytes.
* The launchd template logs to `/tmp/zoho-bridge.log` (world-readable); point
  `StandardOutPath` somewhere private if that matters.

## What maps to what

| IMAP action | Zoho API call |
|---|---|
| folder list | `GET /accounts/{id}/folders` |
| message list / new mail (IDLE polls `poll_seconds`) | `GET /accounts/{id}/messages/view` |
| `FETCH BODY[]`, headers, `BODY[n]` | `GET /accounts/{id}/messages/{mid}/originalmessage` |
| mark read/unseen | `PUT /accounts/{id}/updatemessage` (`markAsRead`/`markAsUnread`) |
| flag / unflag | `PUT .../updatemessage` (`setFlag`, `important` ↔ `flag_not_set`) |
| MOVE | `PUT .../updatemessage` (`moveMessage`) |
| delete (EXPUNGE/CLOSE) | `DELETE /accounts/{id}/folders/{fid}/messages/{mid}` |
| APPEND (Drafts only) | `POST .../messages` with `mode=draft` |
| SMTP send | `POST .../messages/attachments` (per attachment) → `POST .../messages` |
| CREATE / RENAME / DELETE folder | `POST/PUT/DELETE /accounts/{id}/folders` |

### Deliberate limitations (API gaps, stated rather than hidden)

* **No server-side COPY.** The API only moves messages, so `COPY` answers
  `NO` (clients fall back to fetch + APPEND) instead of silently destroying
  the source copy.
* **APPEND only works into Drafts** — `mode=draft` is the only create mode and
  it takes no `folderId`. APPEND elsewhere answers `NO`. If Outlook insists on
  keeping its own "Sent Items" copy via APPEND, turn that option off: the
  bridge sends through Zoho's own send endpoint, which files a copy in Zoho's
  Sent folder server-side the same way webmail does (confirm this once in your
  own account — check webmail's Sent folder after one bridge send).
* Zoho's colour flags (`info`/`important`/`followup`) collapse to IMAP
  `\Flagged` (`important` ↔ `flag_not_set`); IMAP `\Answered`/`$Forwarded`
  are read-only mirrors of Zoho's reply/forward state.
* Labels, archive/spam toggling, and full-text `SEARCH` across message bodies
  are not surfaced (search works on cached subjects/senders/dates/flags).
* `RECENT` and thread grouping are approximations; each message is its own
  record (Zoho threads are not mirrored).
* Sending rebuilds the message as API fields (`fromAddress`, `toAddress`,
  `ccAddress`, `bccAddress`, `subject`, `content`, uploaded `fileIds`) and
  preserves `Message-ID`/`In-Reply-To`/`References` as extra headers. Exotic
  MIME (signed messages, inline-attachment CID wiring) is simplified.

## Tests

```bash
sh run_tests.sh                    # all three suites at once

python3 tests/test_auth_flow.py    # OAuth consent URL + localhost callback capture
python3 tests/test_protocol.py     # 65 protocol checks over TLS (imaplib + raw sockets)
python3 tests/test_main_smoke.py   # CLI entry point: IMAP+IMAPS read, SMTP+SMTPS send
```

Both use a stub backend, so they need no credentials and make no network calls.

## Note on Zoho free plans

Zoho has been restricting IMAP/POP for newer free-plan accounts; third-party
projects report the REST API is not gated the same way (e.g. the
`agent-mail-mcp` README claims read access verified on a 2026 free-plan
account). That is exactly why this bridge exists — but it also means write
endpoints (send/move/delete) may be restricted on a free plan. `--selftest`
tells you quickly what your plan actually allows; a `401 INVALID_ARGUMENT` /
`ACCESS_RESTRICTED` response means Zoho is refusing that scope for your plan.
