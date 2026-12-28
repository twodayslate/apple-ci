#!/bin/bash
set -euo pipefail
if [[ ${GITHUB_REF:?} != "refs/heads/${DEFAULT_BRANCH:?}" ]] ||
   [[ ${GITHUB_EVENT_NAME:?} != push && ! ( $GITHUB_EVENT_NAME == workflow_dispatch && ${ALLOW_DISPATCH:-false} == true ) ]]; then
    echo "::error::Publishing requires a default-branch push or an explicitly allowed manual run." >&2
    exit 1
fi
