#!/usr/bin/env bash
set -euo pipefail

umask 077
repo="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
if (( $# < 1 || $# > 2 )); then
  printf 'Usage: %s WATCH_ADB_SERIAL [https://HOST:PORT]\n' "$0" >&2
  exit 2
fi
serial="$1"
watchctl="${T3_WATCH_CTL:-$HOME/.local/bin/t3-watchctl}"
adb="${ANDROID_SDK_ROOT:-${ANDROID_HOME:-$HOME/Android/Sdk}}/platform-tools/adb"
if [[ ! -x "$adb" ]]; then
  adb="$(command -v adb)"
fi
args=()
if (( $# == 2 )); then args+=(--endpoint "$2"); fi
if ! "$adb" -s "$serial" shell getprop ro.build.characteristics | tr -d '\r' | grep -Eq '(^|,)watch(,|$)'; then
  printf 'The selected ADB device is not reporting Wear OS.\n' >&2
  exit 1
fi

private="$(mktemp -d -t t3-watch-pair.XXXXXXXX)"
cleanup() {
  for file in "$private/enrollment.txt" "$private/enrolled.apk"; do
    if [[ -e "$file" ]]; then rm -- "$file"; fi
  done
  rmdir -- "$private"
}
trap cleanup EXIT
"$watchctl" pair "${args[@]}" > "$private/enrollment.txt"
T3_WATCH_ENROLLMENT_FILE="$private/enrollment.txt" T3_WATCH_APK="$private/enrolled.apk" "$repo/watch/build.sh"
"$adb" -s "$serial" install -r "$private/enrolled.apk"
printf 'Open T3 Code Watch once on the watch within 15 minutes to complete pairing.\n'
