#!/bin/bash
set -euo pipefail
tools="$(cd "${GITHUB_ACTION_PATH:?}/../../tools" && pwd)"
case ${APPLE_CI_QUEUE:?} in
    true) exec bash "$tools/ci-heavy.sh" python3 -B "$tools/signing_keychain.py" --archive ;;
    false) exec python3 -B "$tools/signing_keychain.py" --archive ;;
    *) echo 'queue must be true or false' >&2; exit 64 ;;
esac
