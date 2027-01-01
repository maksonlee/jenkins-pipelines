#!/bin/bash
# Run the project's complete validation on the checkout in source/, with the outputs of the Gradle run that has just
# ended there and the devices of this agent. The exit status is the project's: 0 a complete pass, 1 something failed,
# 3 something could not run. Everything it leaves goes to evidence/validation.
#
# The project's tool reserves the devices for all jobs, checkouts and sessions of this agent, waits for them, prepares
# them and puts them back, also when this build is aborted. It never starts the microphone check, which has to be asked
# for by name.
set -euo pipefail
config="${NATIVE_ANDROID_DEVICE_CONFIG:?NATIVE_ANDROID_DEVICE_CONFIG is required}"
mode="${NATIVE_ANDROID_VALIDATION_MODE:?NATIVE_ANDROID_VALIDATION_MODE is required}"
output="$PWD/evidence/validation"
# The shell of a build reads no profile, so adb and this host's phone-test and win-emulator are not on its PATH.
export PATH="$PATH:$HOME/.local/bin:${ANDROID_HOME:?ANDROID_HOME is required}/platform-tools"
command=(bash tool/test/run_all_tests.sh)
case "$mode" in
    full) command+=(--full) ;;
    full-release) command+=(--full --release) ;;
    # Gradle has failed, so the revision has too, and the devices are left to others.
    host) command+=(--host-only) ;;
    *) echo "Unknown validation mode: $mode" >&2; exit 2 ;;
esac
if [[ "$mode" != host ]]; then
    command+=(--config "$config")
fi
command+=(--gradle-log "$PWD/evidence/gradle.log" --gradle-exit "${NATIVE_ANDROID_GRADLE_EXIT:?}" --output-dir "$output")
cd source
printf '%s\n' "${command[*]}"
# The project's tool has to get the signal of an aborted build itself: it puts the devices back then.
exec "${command[@]}"
