#!/bin/sh
# Run every offline test suite (no credentials, no network to Zoho).
set -e
cd "$(dirname "$0")"
PY=${PYTHON:-python3}

# GNU coreutils' timeout is not installed on macOS by default; the suites
# self-terminate, this is only a guard against a hung socket test.
if command -v timeout >/dev/null 2>&1; then
    TMO="timeout 300"
elif command -v gtimeout >/dev/null 2>&1; then
    TMO="gtimeout 300"
else
    TMO=""
fi

rc=0
for t in tests/test_auth_flow.py tests/test_zoho_payloads.py tests/test_protocol.py \
         tests/test_main_smoke.py; do
    echo "===== $t"
    if $TMO $PY -u "$t"; then
        echo "----- $t OK"
    else
        echo "----- $t FAILED"
        rc=1
    fi
done
echo
if [ $rc -eq 0 ]; then
    echo "ALL SUITES PASSED"
else
    echo "SOME SUITES FAILED"
fi
exit $rc
