#!/bin/bash
set -euo pipefail

# Keep certificate material away from the toolchain probe and installer.
export -n APPSTORE_CERTIFICATES_FILE_BASE64 APPSTORE_CERTIFICATES_PASSWORD DEV_ID_CERT_P12 DEV_ID_CERT_PASSWORD

# Pin this process tree, leaving xcode-select untouched for other jobs on the Mac.
xcode_pin=""
select_xcode() {
    local developer version
    for developer in "${DEVELOPER_DIR:?}" /Applications/Xcode{-,_}"$xcode_pin"{,.0}.app/Contents/Developer /Applications/Xcode.app/Contents/Developer; do
        [[ -x "$developer/usr/bin/xcodebuild" ]] || continue
        export DEVELOPER_DIR="$developer"
        version=$("$developer/usr/bin/xcodebuild" -version)
        if [[ ${version%%$'\n'*} == "Xcode $xcode_pin" ]]; then
            export PATH="$developer/usr/bin:$PATH"
            echo "$version" >&2
            return
        fi
    done
    echo "Xcode $xcode_pin is required." >&2
    exit 69
}
if [[ -n $xcode_pin ]]; then select_xcode; fi

# App-hosted tests and signed archives use the shared heavy queue.
export SATELLITES_STATE_DIR="$HOME/.cache/satellites"
export HEAVY_DIR="$SATELLITES_STATE_DIR/heavy"
export HEAVY_MIN=1 HEAVY_MAX=1 HEAVY_WAIT_MAX=21600 HEAVY_MIN_FREE_GB=15
if [[ ${1:-} == --simulator-unit ]]; then
    shift
    export HEAVY_DIR="$SATELLITES_STATE_DIR/simulator-unit"
elif [[ ${1:-} == --recover-simulators ]]; then
    # Cleanup can free disk space. Reserve scratch space without requiring
    # build headroom, and limit this exception to the guarded recovery tool.
    shift
    [[ -f Scripts/CI/recover-simulators.py ]] || exit 69
    export HEAVY_MIN_FREE_GB=1
    set -- python3 -B Scripts/CI/recover-simulators.py "$@"
fi
# Keep allocation and recovery names in sync even with a custom Satellites config.
export JOB_SIM_PREFIX=job-sim- JOB_SIM_GRACE=2 JOB_SIM_SLIM=0
unset HEAVY_SLOT_HELD SATELLITES_JOB_ID SIM_UDID SATELLITES_ROOT
tools=""
if ! command -v satellites >/dev/null; then
    tools=$(mktemp -d "${RUNNER_TEMP:?}/satellites.XXXXXX")
    curl -fsSL --retry 3 --max-time 120 -o "$tools/source.tgz" \
        https://codeload.github.com/joshuanewton/satellites/tar.gz/529195d641a5525202f7715f341e1754f95dde1b
    echo "b777cc282cdfd9d12a0d090335ea0dd2ce788c03ffd7625fad114f06d5d13196  $tools/source.tgz" | shasum -a 256 -c - >&2
    tar -xzf "$tools/source.tgz" --strip-components 1 -C "$tools"
    export PATH="$tools/bin:$PATH"
fi
[[ $(satellites --version) == 'satellites 0.3.0' ]] || { echo "Satellites 0.3.0 is required." >&2; exit 69; }

# Ensure the controller tests also run on Macs using the temporary install.
if [[ ${1:-} == --prepare-tools ]]; then
    if [[ -n ${tools:-} ]]; then echo "$tools/bin" >> "${GITHUB_PATH:?}"; fi
    exit 0
fi

export CI_QUEUE_START
CI_QUEUE_START=$(date +%s)
export APPSTORE_CERTIFICATES_FILE_BASE64 APPSTORE_CERTIFICATES_PASSWORD DEV_ID_CERT_P12 DEV_ID_CERT_PASSWORD
# Expand variables after acquiring the slot.
# shellcheck disable=SC2016
exec satellites heavy-slot -- bash -euc '
    export -n APPSTORE_CERTIFICATES_FILE_BASE64 APPSTORE_CERTIFICATES_PASSWORD DEV_ID_CERT_P12 DEV_ID_CERT_PASSWORD
    [[ "${HEAVY_SLOT_HELD:?}" == 1 ]] || exit 70
    printf "Satellites %s slot 1 acquired after %ss\n" "${HEAVY_DIR##*/}" "$(( $(date +%s) - CI_QUEUE_START ))" >&2
    # A global SimSlim watcher can mutate stock devices across projects.
    processes=$(ps -axww -o command=)
    if grep -Eq "^[[:space:]]*([^[:space:]]*/)?simslim[[:space:]]+([^[:space:]]+[[:space:]]+)*watch([[:space:]]|$)" <<< "$processes"; then
        echo "A global SimSlim watcher is running. Check this runner before starting new jobs." >&2
        exit 69
    fi
    export APPSTORE_CERTIFICATES_FILE_BASE64 APPSTORE_CERTIFICATES_PASSWORD DEV_ID_CERT_P12 DEV_ID_CERT_PASSWORD
    exec "$@"
' ci-heavy "$@"
