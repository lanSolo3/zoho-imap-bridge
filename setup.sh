#!/bin/sh
# Prepare this Mac to run the Zoho -> IMAP bridge. Checks the prerequisites,
# creates the local TLS certificate, and (with --client-id) fetches a Zoho
# refresh token through your browser, where 2FA happens.
#
#   ./setup.sh                                  check deps + make the cert
#   ./setup.sh --client-id 1000.XYZ            ...and authorize (browser + 2FA)
#   ./setup.sh --client-id 1000.XYZ --region zoho.eu
#
# Set PYTHON=/path/to/python3 to use a specific interpreter.
set -e
cd "$(dirname "$0")"
PY=${PYTHON:-python3}

echo "==> interpreter"
$PY - <<'PYEOF'
import sys
if sys.version_info < (3, 9):
    sys.exit("Python 3.9+ required, found %s" % sys.version.split()[0])
print("    python %s ok" % sys.version.split()[0])
PYEOF

echo "==> TLS certificate"
$PY - <<'PYEOF'
from zoho_bridge.config import Config
from zoho_bridge.localcert import ensure_cert, macos_trust_hint
import os
cfg = Config()
key, crt = cfg.cert_paths()
if os.path.exists(key) and os.path.exists(crt):
    print("    existing cert: %s" % crt)
elif os.system("command -v openssl >/dev/null 2>&1") == 0:
    ensure_cert(key, crt)
    print("    created %s" % crt)
else:
    print("    OpenSSL not found. Either install it (brew install openssl),")
    print("    install mkcert, or generate the pair on another machine and copy")
    print("    it to %s and %s" % (key, crt))
    raise SystemExit(1)
print("\n" + macos_trust_hint(crt))
PYEOF

CLIENT=""
REGION=""
while [ $# -gt 0 ]; do
    case "$1" in
        --client-id) CLIENT="$2"; shift 2 ;;
        --region)    REGION="$2"; shift 2 ;;
        *) echo "unknown option: $1" >&2; exit 2 ;;
    esac
done

if [ -n "$CLIENT" ]; then
    echo "==> Zoho authorization (your 2FA happens in the browser)"
    if [ -n "$REGION" ]; then
        exec $PY -m zoho_bridge.auth --browser --client-id "$CLIENT" --region "$REGION"
    fi
    exec $PY -m zoho_bridge.auth --browser --client-id "$CLIENT"
fi

cat <<EOF

Next steps
  1. Get credentials at https://api-console.zoho.com (Self Client), scopes:
     ZohoMail.accounts.READ, ZohoMail.folders.READ, ZohoMail.folders.CREATE,
     ZohoMail.messages.READ, ZohoMail.messages.CREATE,
     ZohoMail.messages.UPDATE, ZohoMail.messages.DELETE
     Redirect URI: http://127.0.0.1:8989/callback
  2. ./setup.sh --client-id <your client id>       (asks for the secret)
  3. python3 -m zoho_bridge.main --selftest
  4. python3 -m zoho_bridge.main       (or install the launchd job, see README)
  5. Outlook: incoming localhost:993, outgoing localhost:465,
     both with "Use SSL to connect"
EOF
