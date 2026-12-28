#!/bin/bash
set -euo pipefail
v="${EXPECTED_XCODE:?Specify an Xcode version}"
[[ $v =~ ^[0-9]+(\.[0-9]+){1,2}$ ]] || exit 64
selected=
for dev in "${PREFERRED_DEVELOPER:-}" "${DEVELOPER_DIR:-}" \
    /Applications/Xcode{_,-}"$v"{,.0}.app/Contents/Developer /Applications/Xcode.app/Contents/Developer; do
    [[ -n $dev && -x "$dev/usr/bin/xcodebuild" && "$dev" != *$'\n'* && "$dev" != *$'\r'* ]] || continue
    if version=$(DEVELOPER_DIR="$dev" "$dev/usr/bin/xcodebuild" -version) &&
        [[ ${version%%$'\n'*} == "Xcode $v" ]]; then
        selected=$dev
        echo "$version"
        break
    fi
done
[[ -n $selected ]] || { echo "::error::Xcode $v is required" >&2; exit 69; }
export DEVELOPER_DIR="$selected"
export PATH="$DEVELOPER_DIR/usr/bin:$PATH"
echo "DEVELOPER_DIR=$DEVELOPER_DIR" >> "${GITHUB_ENV:?}"
echo "$DEVELOPER_DIR/usr/bin" >> "${GITHUB_PATH:?}"
if [[ ${INSTALL_METAL:-false} == true ]]; then
    xcodebuild -downloadComponent MetalToolchain
fi
read -ra platforms <<< "${PLATFORMS:-}"
for platform in ${platforms[@]+"${platforms[@]}"}; do
    case "$platform" in
        iOS) sdk=iphoneos ;;
        watchOS) sdk=watchos ;;
        *) echo "Unsupported platform: $platform" >&2; exit 64 ;;
    esac
    xcrun --sdk "$sdk" --show-sdk-path >/dev/null 2>&1 || xcodebuild -downloadPlatform "$platform"
done
if [[ ${INSTALL_METAL:-false} == true ]]; then xcrun metal --version; fi
swift --version
python3 --version
