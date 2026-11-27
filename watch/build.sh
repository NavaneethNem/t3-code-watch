#!/usr/bin/env bash
set -euo pipefail
umask 077

root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
sdk="${ANDROID_SDK_ROOT:-${ANDROID_HOME:-$HOME/Android/Sdk}}"
tools="$sdk/build-tools/${T3_ANDROID_BUILD_TOOLS:-36.0.0}"
output="${T3_WATCH_APK:-$root/build/t3-code-watch.apk}"
signing="${XDG_STATE_HOME:-$HOME/.local/state}/t3-watch-bridge/signing"

if [[ ! -f "$sdk/platforms/android-35/android.jar" || ! -x "$tools/apksigner" ]]; then
    echo "Install Android SDK platform 35 and build-tools 36.0.0 or set ANDROID_SDK_ROOT." >&2
    exit 1
fi
for command in javac keytool openssl flock; do
    command -v "$command" >/dev/null || { echo "Missing required command: $command" >&2; exit 1; }
done

mkdir -p -- "$signing" "$(dirname -- "$output")"
chmod 700 -- "$signing"
exec 9>"$signing/.lock"
flock 9
if [[ ! -f "$signing/watch.p12" ]]; then
    openssl rand -hex 24 > "$signing/password"
    keytool -genkeypair -noprompt -alias t3-watch -keyalg RSA -keysize 3072 -validity 10000 \
        -dname 'CN=T3 Code Watch' -storetype PKCS12 -keystore "$signing/watch.p12" \
        -storepass:file "$signing/password"
fi
flock -u 9

staging="$(mktemp -d)"
trap 'rm -rf -- "$staging"' EXIT

assets=""
build_dir="$root/build"
gradle_args=(--no-daemon --console plain --no-build-cache)
if [[ -n "${T3_WATCH_ENROLLMENT_FILE:-}" ]]; then
    if [[ -z "${T3_WATCH_APK:-}" ||
          "$(realpath -m "$output")" == "$(realpath -m "$root/build/t3-code-watch.apk")" ]]; then
        echo "Set T3_WATCH_APK to a private path for an enrolled APK." >&2
        exit 1
    fi
    assets="$staging/assets"
    build_dir="$staging/build"
    mkdir -- "$assets"
    cp -- "$T3_WATCH_ENROLLMENT_FILE" "$assets/enrollment.txt"
    gradle_args+=(--project-cache-dir "$staging/gradle-cache")
fi

watch_java="${T3_WATCH_JAVA_HOME:-$(dirname -- "$(dirname -- "$(readlink -f -- "$(command -v javac)")")")}"
ANDROID_HOME="$sdk" ANDROID_SDK_ROOT="$sdk" JAVA_HOME="$watch_java" \
    T3_WATCH_BUILD_DIR="$build_dir" T3_WATCH_ASSET_DIR="$assets" \
    "$root/gradlew" -p "$root" "${gradle_args[@]}" assembleRelease >&2

"$tools/apksigner" sign --ks "$signing/watch.p12" --ks-key-alias t3-watch \
    --ks-pass "file:$signing/password" --v4-signing-enabled false \
    --out "$staging/signed.apk" "$build_dir/outputs/apk/release/watch-release-unsigned.apk"
"$tools/apksigner" verify "$staging/signed.apk"
install -m "$([[ -n "${T3_WATCH_ENROLLMENT_FILE:-}" ]] && printf 600 || printf 644)" \
    -- "$staging/signed.apk" "$output"
printf '%s\n' "$output"
