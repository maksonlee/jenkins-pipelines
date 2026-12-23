#!/bin/bash
# Install the CI-built app and instrumentation APKs on an emulator that keeps nothing afterwards and run the
# project's device runner.
# - The emulator runs on the owner's Windows PC through win-emulator when it can, so it uses the PC's GPU and none of
#   this host's memory. The build starts the PC's prepared CI AVD, whose saved state win-emulator loads read-only:
#   it is booted in seconds and drops everything the build changed when it stops. The build reaches it through an
#   SSH tunnel as 127.0.0.1:<port>. Where the PC has no prepared AVD, the build creates its own AVD there and
#   deletes it afterwards.
# - When the PC cannot provide a booted emulator (win-emulator missing, the PC off or nobody signed in, or the
#   emulator does not boot), the build starts one on this host's KVM with a private ADB server instead. Tests that
#   fail on the PC are not run again here.
# device/emulator-host.txt records which one ran. Exit 3 means skipped (missing APKs, runner, SDK image or KVM).
set -euo pipefail
shopt -s nullglob
evidence="$PWD/evidence"
repo="${NATIVE_ANDROID_REPO:?NATIVE_ANDROID_REPO is required}"
runner="$PWD/source/${NATIVE_ANDROID_DEVICE_RUNNER:?NATIVE_ANDROID_DEVICE_RUNNER is required}"
sdk="${NATIVE_ANDROID_SDK:-/home/administrator/jenkins/android-cache/flutter-android-sdk}"
win_emulator="${NATIVE_ANDROID_WIN_EMULATOR:-$HOME/.local/bin/win-emulator}"
image='system-images;android-34;default;x86_64'
# The prepared AVD on the PC is made from the same image and device profile; `win-emulator list` marks it with "=".
pc_prepared_avd='ci-api34'
app_apks=("$evidence"/apk/debug/*.apk)
test_apks=("$evidence"/apk/androidTest/*.apk)
mkdir -p "$evidence/device"
if (( ${#app_apks[@]} != 1 || ${#test_apks[@]} != 1 )); then
    echo 'Exactly one app APK and one instrumentation APK are required.' | tee "$evidence/device/preflight.log"
    exit 3
fi
if [[ ! -f "$runner" ]]; then
    echo 'The verified source commit does not contain the device runner.' | tee "$evidence/device/preflight.log"
    exit 3
fi

# Exit status 75 means the PC could not provide a booted emulator, and nothing has run on it.
run_on_pc() (
    if [[ ! -x "$win_emulator" ]]; then
        echo "win-emulator is not installed at $win_emulator."
        return 75
    fi
    export ADB="$sdk/platform-tools/adb"
    unset ANDROID_SERIAL ADB_SERVER_SOCKET ANDROID_ADB_SERVER_PORT
    local listing stale own_avd
    listing=$("$win_emulator" list 2>/dev/null || true)
    # With one executor no other build can be using a CI AVD, so one a killed build left behind is removed.
    while read -r stale; do
        echo "Removing $stale, which an earlier build left on the PC."
        "$win_emulator" stop "$stale" || true
        "$win_emulator" delete "$stale" || true
    done < <(sed -n 's/^\* //p' <<< "$listing" | grep -Ex "${repo}-ci-[0-9]+" || true)
    if grep -Fxq "= $pc_prepared_avd" <<< "$listing"; then
        avd="$pc_prepared_avd"
        own_avd=false
        # A killed build can have left it running.
        "$win_emulator" stop "$avd" || true
    else
        avd="${repo}-ci-${BUILD_NUMBER:-0}"
        own_avd=true
    fi

    cleanup() {
        local exit_status=$?
        trap - EXIT INT TERM
        "$win_emulator" stop "$avd" || true
        if [[ "$own_avd" == true ]]; then
            "$win_emulator" delete "$avd" || true
        fi
        exit "$exit_status"
    }
    trap cleanup EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM

    if [[ "$own_avd" == true ]]; then
        "$win_emulator" create "$avd" --image "$image" --device pixel_2 || return 75
    fi
    "$win_emulator" start "$avd" || return 75
    serial=$("$win_emulator" env "$avd" | sed -n 's/^export ANDROID_SERIAL=//p') || return 75
    if [[ ! "$serial" =~ ^127\.0\.0\.1:[0-9]+$ ]]; then
        echo "win-emulator gave no serial for $avd."
        return 75
    fi
    printf 'windows-pc %s %s\n' "$avd" "$serial" > "$evidence/device/emulator-host.txt"
    python3 "$runner" --adb "$ADB" --app-apk "${app_apks[0]}" --test-apk "${test_apks[0]}" \
        --out "$evidence/device/results" --serial "$serial" --avd "$avd"
)

run_on_this_host() (
    export ANDROID_HOME="$sdk"
    export ANDROID_SDK_ROOT="$ANDROID_HOME"
    adb="$ANDROID_HOME/platform-tools/adb"
    avdmanager="$ANDROID_HOME/cmdline-tools/latest/bin/avdmanager"
    emulator="$ANDROID_HOME/emulator/emulator"
    image_dir="$ANDROID_HOME/system-images/android-34/default/x86_64"
    if [[ ! -x "$adb" || ! -x "$avdmanager" || ! -x "$emulator" || ! -d "$image_dir" || ! -w /dev/kvm ]]; then
        echo 'The worker needs the Android 34 AOSP image, SDK host tools and write access to KVM.' >&2
        return 3
    fi

    emulator_pid=''
    adb_pid=''
    home=$(mktemp -d "$PWD/native-android-emulator.XXXXXX")
    export ANDROID_USER_HOME="$home/android"
    export ANDROID_AVD_HOME="$home/avd"
    export HOME="$home"
    mkdir -p "$ANDROID_USER_HOME" "$ANDROID_AVD_HOME"
    avd="${repo}-${BUILD_NUMBER}"

    cleanup() {
        local exit_status=$?
        trap - EXIT INT TERM
        if [[ -n "$emulator_pid" ]]; then
            kill -TERM "$emulator_pid" 2>/dev/null || true
            for ((attempt = 0; attempt < 10; attempt++)); do
                kill -0 "$emulator_pid" 2>/dev/null || break
                sleep 1
            done
            kill -KILL "$emulator_pid" 2>/dev/null || true
            wait "$emulator_pid" 2>/dev/null || true
        fi
        if [[ -n "$adb_pid" ]]; then
            kill -TERM "$adb_pid" 2>/dev/null || true
            wait "$adb_pid" 2>/dev/null || true
        fi
        rm -rf -- "$home"
        exit "$exit_status"
    }
    trap cleanup EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM

    ports=$(python3 - <<'PY'
import socket

with socket.socket() as server:
    server.bind(('127.0.0.1', 0))
    for port in range(5584, 5682, 2):
        with socket.socket() as console, socket.socket() as transport:
            try:
                console.bind(('127.0.0.1', port))
                transport.bind(('127.0.0.1', port + 1))
            except OSError:
                continue
            print(port, server.getsockname()[1])
            break
    else:
        raise SystemExit('No free Android emulator port pair')
PY
)
    read -r console_port server_port <<< "$ports"
    serial="emulator-$console_port"
    export ADB_SERVER_SOCKET="tcp:127.0.0.1:$server_port"
    export ANDROID_ADB_SERVER_PORT="$server_port"
    export ADB_MDNS_AUTO_CONNECT=0
    unset ADB_VENDOR_KEYS ANDROID_SERIAL
    env -u ADB_SERVER_SOCKET -u ANDROID_ADB_SERVER_PORT "$adb" -L "tcp:localhost:$server_port" \
        --one-device "${repo}-ci-no-usb" server nodaemon >"$evidence/device/adb-server.log" 2>&1 &
    adb_pid=$!
    printf 'no\n' | "$avdmanager" create avd --name "$avd" --package "$image" --device pixel_2
    if ! kill -0 "$adb_pid" 2>/dev/null || ! timeout 5 "$adb" devices >/dev/null; then
        echo 'The private ADB server could not start.' >&2
        return 1
    fi
    "$emulator" -avd "$avd" -port "$console_port" -no-window -no-audio -no-boot-anim -no-metrics \
        -no-snapshot -gpu swiftshader_indirect -accel on \
        > >(sed -u -e '/Sending adb public key/d' -e '/adb\.pubkey/d' >"$evidence/device/emulator.log") 2>&1 &
    emulator_pid=$!

    for ((attempt = 0; attempt < 90; attempt++)); do
        if ! kill -0 "$emulator_pid" 2>/dev/null; then
            echo 'The ephemeral emulator exited before boot completed.' >&2
            return 1
        fi
        if [[ "$(timeout 3 "$adb" -s "$serial" shell getprop sys.boot_completed 2>/dev/null | tr -d '\r' || true)" == 1 ]]; then
            printf 'local-kvm %s %s\n' "$avd" "$serial" > "$evidence/device/emulator-host.txt"
            python3 "$runner" --adb "$adb" --app-apk "${app_apks[0]}" --test-apk "${test_apks[0]}" \
                --out "$evidence/device/results" --serial "$serial" --avd "$avd"
            return
        fi
        sleep 2
    done
    echo 'The ephemeral emulator did not complete boot.' >&2
    return 1
)

run_device() {
    (cd "$evidence" && sha256sum --check SHA256SUMS)
    local status=0
    run_on_pc || status=$?
    if (( status != 75 )); then
        return "$status"
    fi
    echo 'The Windows PC could not provide an emulator, so this host starts one.'
    run_on_this_host
}

run_device 2>&1 | tee "$evidence/device/preflight.log"
