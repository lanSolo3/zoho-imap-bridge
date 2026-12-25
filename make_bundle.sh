#!/bin/sh
# Build a self-contained, credential-free bundle for another Mac.
#   ./make_bundle.sh    -> dist/zoho-imap-bridge-<version>.zip (+ .tar.gz) + sha256
set -e
cd "$(dirname "$0")"
PY=${PYTHON:-python3}
VERSION=$($PY -c 'import zoho_bridge; print(zoho_bridge.__version__)')
NAME="zoho-imap-bridge-$VERSION"
BUILD="build/$NAME"

echo "==> assembling $NAME"
rm -rf build dist
mkdir -p "$BUILD"

cp -R zoho_bridge "$BUILD/"
cp -R tests "$BUILD/"
cp -R tools "$BUILD/" 2>/dev/null || true
cp README.md com.zohobridge.plist setup.sh run_tests.sh make_bundle.sh .gitignore "$BUILD/"

# never ship build junk or test scratch data
find build -name '__pycache__' -type d -exec rm -rf {} + 2>/dev/null || true
rm -rf "$BUILD/tests/tmp" "$BUILD/tests/tmp-smoke"

echo "==> refusing to ship credentials"
# Three checks: a credential file outside the test scratch dirs, an ini-style
# secret with a real-looking value, a private key block, a live bearer token.
PAT='^[[:space:]]*(refresh_token|client_secret|access_token|password)[[:space:]]*=[[:space:]]*[A-Za-z0-9+/.=-]{16,}[[:space:]]*$'
found=""
X="--exclude=make_bundle.sh"          # this script quotes the patterns itself
leftovers=$(find build \( -name 'config.ini' -o -name '*.pem' -o -name '*.key' \
             -o -name '*.p12' -o -name '*.db' -o -name '*.cnf' \) -print)
[ -n "$leftovers" ] && { echo "credential files present:"; echo "$leftovers"; found=1; }
if grep -rInE $X "$PAT" build; then found=1; fi
if grep -rIl $X "BEGIN [A-Z ]*PRIVATE KEY" build; then found=1; fi
if grep -rIlE $X 'Zoho-oauthtoken [A-Za-z0-9+/.=_-]{16,}' build; then found=1; fi
if [ -n "$found" ]; then
    echo "REFUSING TO BUILD: the bundle contains something credential-shaped." >&2
    echo "(test scratch lives in tests/tmp*/ and is removed first; anything else" >&2
    echo " that looks like a credential is a bug — check ~/.zoho-bridge isn't in)" >&2
    rm -rf build
    exit 1
fi
echo "    clean (no secret values, no cert/key/db/config files)"

chmod +x "$BUILD/setup.sh" "$BUILD/run_tests.sh" "$BUILD/make_bundle.sh"

mkdir -p dist
(cd build && zip -qr "../dist/$NAME.zip" "$NAME")
(cd build && tar czf "../dist/$NAME.tar.gz" "$NAME")
rm -rf build

(cd dist && shasum -a 256 "$NAME.zip" "$NAME.tar.gz" | tee SHA256SUMS)
echo
ls -la dist
echo
echo "Verify on the other Mac:  shasum -a 256 -c SHA256SUMS"
