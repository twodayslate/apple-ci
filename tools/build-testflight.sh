#!/bin/bash
set -euo pipefail

project="${1:?Xcode project is required}"
scheme="${2:?Scheme is required}"
archive="${3:?Archive path is required}"
export_options="${4:?Export options are required}"
signing_config="${5:?Signing configuration is required}"
build_number="${6:?Build number is required}"
keychain="${CI_SIGNING_KEYCHAIN:?Run through signing_keychain.py}"
signing_flags="OTHER_CODE_SIGN_FLAGS=--keychain \"$keychain\""

mkdir -p .build/Artifacts
log=".build/$scheme-archive.log"
export_directory=".build/Artifacts/$scheme.ipa"

xcodebuild archive -project "$project" -scheme "$scheme" -configuration Release \
    -destination 'generic/platform=iOS' -archivePath "$archive" \
    -derivedDataPath .build/DerivedData -parallelizeTargets -showBuildTimingSummary \
    -xcconfig "$signing_config" -skipMacroValidation \
    "CURRENT_PROJECT_VERSION=$build_number" "$signing_flags" \
    2>&1 | tee "$log"

xcodebuild -exportArchive -archivePath "$archive" -exportOptionsPlist "$export_options" \
    -exportPath "$export_directory" "$signing_flags" \
    2>&1 | tee -a "$log"

python3 - "$export_directory" "${GITHUB_OUTPUT:?}" <<'PY'
from pathlib import Path
import sys

artifacts = sorted(Path(sys.argv[1]).glob('*.ipa'))
if len(artifacts) != 1:
    raise SystemExit(f'Expected one exported IPA, found {len(artifacts)}')
with open(sys.argv[2], 'a', encoding='utf-8') as output:
    output.write(f'ipa-path={artifacts[0]}\n')
PY
