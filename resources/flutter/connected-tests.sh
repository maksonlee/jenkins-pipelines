#!/bin/bash
# Run every integration_test/*_test.dart and :app:connectedDebugAndroidTest on at least the number of Android
# devices in connected-device-minimum.txt.
# - Authorized physical devices are used first; connected-device-exclude.txt lists serials or ro.product.model
#   values to skip. A phone whose screen is not awake or that shows its lock screen cannot run the tests and is
#   skipped as well; the job never wakes, unlocks or changes the settings of a phone.
# - When fewer physical devices are usable (including none), this build starts emulators to make up the difference
#   and removes them afterwards: on the owner's Windows PC through win-emulator, reached through an SSH tunnel as
#   127.0.0.1:<port>, or on this host's KVM for those the PC cannot provide.
# - The PC runs one emulator at a time: the build starts one, runs every test on it, stops it and only then starts
#   the next. They are the prepared CI AVDs in turn, a recent Android version first and then an older one, whose
#   saved states win-emulator loads read-only (booted in seconds, nothing kept when they stop, so every start is
#   the same clean device); where the PC has no prepared AVD, the build creates and deletes an AVD for each.
#   Physical devices and this host's emulators are tested afterwards.
# - Emulators this build did not start, including other win-emulator tunnels, and excluded phones are never used:
#   ANDROID_SERIAL always names exactly the selected devices.
# Tests run from a clean git archive of the commit with the host Flutter SDK and the host ADB server.
set -euo pipefail
project_base="source/${PROJECT_WORKDIR}"
minimum_file="${project_base}/connected-device-minimum.txt"
workspace_root=$(pwd)
source_project="${workspace_root}/${project_base}"
minimum=$(tr -d '[:space:]' < "${minimum_file}")
if ! [[ "${minimum}" =~ ^[1-9][0-9]*$ ]]; then
  echo "Invalid connected Android device minimum: ${minimum}" >&2
  exit 1
fi

android_sdk="${ANDROID_CACHE_ROOT}/flutter-android-sdk"
adb_bin="${android_sdk}/platform-tools/adb"
emulator_bin="${android_sdk}/emulator/emulator"
avdmanager_bin="${android_sdk}/cmdline-tools/latest/bin/avdmanager"
emulator_image='system-images;android-34;default;x86_64'
emulator_image_dir="${android_sdk}/system-images/android-34/default/x86_64"
# The PC's prepared CI AVDs, in the order they stand in for missing devices; `win-emulator list` marks them with
# "=". The first is made from the image and device profile above, the second from the same profile with Android 11.
pc_prepared_avds=('ci-api34' 'ci-api30')
kvm_device="${CONNECTED_KVM_DEVICE:-/dev/kvm}"
win_emulator="${CONNECTED_WIN_EMULATOR:-$HOME/.local/bin/win-emulator}"
# AVDs on the PC are named after the repository in PROJECT_REPO (git@github.com:maksonlee/<repo>.git).
repo_name=$(basename "${PROJECT_REPO:-flutter}" .git | tr -c 'A-Za-z0-9._\n-' '-')
host_flutter="${FLUTTER_CACHE_ROOT}/fvm/versions/${FLUTTER_VERSION}/bin/flutter"
if [ ! -x "${adb_bin}" ] || [ ! -x "${host_flutter}" ]; then
  echo "Connected-test tooling is unavailable on this Jenkins agent." >&2
  exit 1
fi

emulator_home=""
emulator_pids=()
emulator_serials=()
# The one emulator this build has running on the PC, if any.
pc_avd=""
pc_serial=""
pc_disposable=false
# The prepared CI AVDs the PC really has.
pc_ready_avds=()
connected_checkout=""
pc_emulator() {
  ADB="${adb_bin}" "${win_emulator}" "$@"
}
stop_pc_emulator() {
  if [ -n "${pc_avd}" ]; then
    pc_emulator stop "${pc_avd}" || true
    if [ "${pc_disposable}" = true ]; then
      pc_emulator delete "${pc_avd}" || true
    fi
  fi
  pc_avd=""
  pc_serial=""
}
cleanup() {
  local status=$?
  trap - EXIT INT TERM
  stop_pc_emulator
  local serial pid
  for serial in "${emulator_serials[@]}"; do
    "${adb_bin}" -s "${serial}" emu kill >/dev/null 2>&1 || true
  done
  for pid in "${emulator_pids[@]}"; do
    kill -TERM "${pid}" 2>/dev/null || true
  done
  for pid in "${emulator_pids[@]}"; do
    for _ in $(seq 1 15); do
      kill -0 "${pid}" 2>/dev/null || break
      sleep 1
    done
    kill -KILL "${pid}" 2>/dev/null || true
    wait "${pid}" 2>/dev/null || true
  done
  if [ -n "${emulator_home}" ]; then
    rm -rf -- "${emulator_home}"
  fi
  if [ -n "${connected_checkout}" ]; then
    rm -rf -- "${connected_checkout}"
  fi
  exit "${status}"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

"${adb_bin}" start-server >/dev/null
mapfile -t attached_serials < <("${adb_bin}" devices | awk 'NR > 1 && $2 == "device" { print $1 }')

# Optional: one device serial or ro.product.model value per line ('#' starts a comment).
exclude_file="${project_base}/connected-device-exclude.txt"
excluded_devices=()
if [ -f "${exclude_file}" ]; then
  mapfile -t excluded_devices < <(sed -e 's/#.*//' -e 's/[[:space:]]//g' "${exclude_file}" | grep -v '^$' || true)
fi
device_serials=()
for serial in "${attached_serials[@]}"; do
  if [[ "${serial}" == emulator-* || "${serial}" == 127.0.0.1:* ]]; then
    echo "Ignoring ${serial}: only emulators started by this build are used"
    continue
  fi
  model=$("${adb_bin}" -s "${serial}" shell getprop ro.product.model 2>/dev/null | tr -d '[:space:]' || true)
  excluded=false
  for entry in "${excluded_devices[@]}"; do
    if [ "${entry}" = "${serial}" ] || [ "${entry}" = "${model}" ]; then
      excluded=true
    fi
  done
  if [ "${excluded}" = true ]; then
    echo "Skipping excluded Android device ${serial} (${model:-unknown model})"
    continue
  fi
  # Read the full dumpsys output before matching: an early-exiting grep would break the pipe under pipefail.
  power_state=$("${adb_bin}" -s "${serial}" shell dumpsys power 2>/dev/null | tr -d '\r' || true)
  window_state=$("${adb_bin}" -s "${serial}" shell dumpsys window 2>/dev/null | tr -d '\r' || true)
  wakefulness=$(sed -n 's/^[[:space:]]*mWakefulness=\([A-Za-z]*\).*/\1/p' <<< "${power_state}" | sed -n 1p)
  if grep -Eq 'isKeyguardShowing=true|mDreamingLockscreen=true' <<< "${window_state}"; then
    echo "Skipping Android device ${serial} (${model:-unknown model}): it shows its lock screen"
    continue
  fi
  if [ -n "${wakefulness}" ] && [ "${wakefulness}" != Awake ]; then
    echo "Skipping Android device ${serial} (${model:-unknown model}): its screen is ${wakefulness}"
    continue
  fi
  device_serials+=("${serial}")
done
physical_count=${#device_serials[@]}
missing=$((minimum - physical_count))
echo "CONNECTED_ANDROID_DEVICES=${physical_count} physical, minimum=${minimum}"

free_console_port() {
  python3 - "$@" <<'PY'
import socket
import sys

taken = {int(port) for port in sys.argv[1:]}
for port in range(5584, 5682, 2):
    if port in taken:
        continue
    with socket.socket() as console, socket.socket() as adb:
        try:
            console.bind(("127.0.0.1", port))
            adb.bind(("127.0.0.1", port + 1))
        except OSError:
            continue
    print(port)
    break
else:
    raise SystemExit("No free Android emulator port pair")
PY
}

# Looks at the PC: removes what a killed build left there and finds out which prepared AVDs it has. Returns nonzero
# when win-emulator is not installed.
prepare_pc() {
  if [ ! -x "${win_emulator}" ]; then
    echo "win-emulator is not installed at ${win_emulator}."
    return 1
  fi
  local stale listing avd
  listing=$(pc_emulator list 2>/dev/null || true)
  # With one executor no other build can be using a CI AVD, so one a killed build left behind is removed.
  while read -r stale; do
    echo "Removing ${stale}, which an earlier build left on the PC."
    pc_emulator stop "${stale}" || true
    pc_emulator delete "${stale}" || true
  done < <(sed -n 's/^\* //p' <<< "${listing}" | grep -Ex "${repo_name}-ci-[0-9]+-[0-9]+" || true)
  for avd in "${pc_prepared_avds[@]}"; do
    if grep -Fxq "= ${avd}" <<< "${listing}"; then
      pc_ready_avds+=("${avd}")
      # A killed build can have left it running.
      pc_emulator stop "${avd}" || true
    fi
  done
}

# Starts the PC's emulator for missing device $1 and sets pc_avd and pc_serial. Returns nonzero when the PC cannot
# provide it; the caller stops what was started.
start_pc_emulator() {
  local avd kind release
  if [ "${#pc_ready_avds[@]}" -gt 0 ]; then
    pc_avd="${pc_ready_avds[$((($1 - 1) % ${#pc_ready_avds[@]}))]}"
    kind=prepared
  else
    avd="${repo_name}-ci-${BUILD_NUMBER:-0}-$1"
    kind=disposable
    pc_emulator create "${avd}" --image "${emulator_image}" --device pixel_2 || return 1
    pc_avd="${avd}"
    pc_disposable=true
  fi
  pc_emulator start "${pc_avd}" || return 1
  pc_serial=$(pc_emulator env "${pc_avd}" | sed -n 's/^export ANDROID_SERIAL=//p') || return 1
  if ! [[ "${pc_serial}" =~ ^127\.0\.0\.1:[0-9]+$ ]]; then
    echo "win-emulator gave no serial for ${pc_avd}."
    return 1
  fi
  release=$("${adb_bin}" -s "${pc_serial}" shell getprop ro.build.version.release 2>/dev/null | tr -d '\r' || true)
  echo "Started ${kind} emulator ${pc_serial} (${pc_avd}, Android ${release:-unknown}) on the Windows PC"
}

export ANDROID_HOME="${android_sdk}"
export ANDROID_SDK_ROOT="${android_sdk}"
export FVM_CACHE_PATH="${FLUTTER_CACHE_ROOT}/fvm"
export PUB_CACHE="${FLUTTER_CACHE_ROOT}/pub-cache"
export GRADLE_USER_HOME="${ANDROID_CACHE_ROOT}/gradle"
export PATH="${android_sdk}/platform-tools:${PATH}"

# The container build leaves absolute /workspace and /home/ubuntu paths in
# generated Flutter and Gradle metadata. Run device tests from a clean
# archive of the same commit so the host build cannot reuse container paths or
# copy generated signing material.
connected_checkout=$(mktemp -d "${workspace_root}/connected-tests.XXXXXX")
if [ "${PROJECT_WORKDIR}" = "." ]; then
  git -C source archive HEAD | tar -C "${connected_checkout}" -xf -
  connected_project="${connected_checkout}"
else
  git -C source archive HEAD "${PROJECT_WORKDIR}" | tar -C "${connected_checkout}" -xf -
  connected_project="${connected_checkout}/${PROJECT_WORKDIR}"
fi
cd "${connected_project}"
"${host_flutter}" pub get

mapfile -t integration_tests < <(find integration_test -type f -name '*_test.dart' -print 2>/dev/null | sort)
if [ "${#integration_tests[@]}" -eq 0 ]; then
  echo "No Flutter integration tests found."
fi
if [ ! -d android/app/src/androidTest ]; then
  echo "No Android instrumentation tests found."
fi
connected_results="build/app/outputs/androidTest-results/connected"
source_results="${source_project}/${connected_results}"

# Runs every test on the devices given after $1: the integration tests on one device after another, then the
# instrumentation tests on all of them in one Gradle run, whose JUnit results go to the folder $1 of the results.
run_tests_on() {
  local results_name=$1 serial test_file
  shift
  echo "CONNECTED_TEST_DEVICES=$*"
  # AGP runs connected tests only on the devices in a comma-separated ANDROID_SERIAL.
  ANDROID_SERIAL=$(IFS=,; echo "$*")
  export ANDROID_SERIAL
  for serial in "$@"; do
    for test_file in "${integration_tests[@]}"; do
      echo "Running ${test_file} on ${serial}"
      "${host_flutter}" test "${test_file}" -d "${serial}" --no-pub
    done
  done
  if [ -d android/app/src/androidTest ]; then
    # An earlier run's results are already copied; they must not be counted again with this run's.
    rm -rf -- "${connected_results}"
    ./android/gradlew -p android :app:connectedDebugAndroidTest --no-daemon
    if [ -d "${connected_results}" ]; then
      mkdir -p "${source_results}/${results_name}"
      cp -a "${connected_results}/." "${source_results}/${results_name}/"
    fi
  fi
}

# The PC runs one emulator at a time, so each missing device is tested there before the next emulator starts.
pc_done=0
if [ "${missing}" -gt 0 ] && prepare_pc; then
  for index in $(seq 1 "${missing}"); do
    if ! start_pc_emulator "${index}"; then
      stop_pc_emulator
      break
    fi
    if [ "${index}" = 1 ]; then
      echo "CONNECTED_EMULATOR_HOST=windows-pc"
    fi
    run_tests_on "pc-emulator-${index}" "${pc_serial}"
    stop_pc_emulator
    pc_done=${index}
  done
fi
local_count=$((missing - pc_done))
if [ "${local_count}" -gt 0 ]; then
  echo "The Windows PC could not provide ${local_count} emulator(s), so this host starts them."
  echo "CONNECTED_EMULATOR_HOST=local-kvm"
  if [ ! -x "${emulator_bin}" ] || [ ! -x "${avdmanager_bin}" ] || [ ! -d "${emulator_image_dir}" ] ||
      [ ! -w "${kvm_device}" ]; then
    echo "Only $((physical_count + pc_done)) of ${minimum} Android devices are usable, and no emulator can be started" \
      "(it needs ${emulator_image}, the emulator, avdmanager and write access to ${kvm_device})." >&2
    "${adb_bin}" devices -l || true
    exit 1
  fi
  emulator_home=$(mktemp -d "${workspace_root}/connected-emulators.XXXXXX")
  mkdir -p "${emulator_home}/avd"
  ports=()
  for index in $(seq 1 "${local_count}"); do
    port=$(free_console_port "${ports[@]}")
    ports+=("${port}")
    avd="ci-${BUILD_NUMBER:-0}-${index}"
    printf 'no\n' | ANDROID_AVD_HOME="${emulator_home}/avd" "${avdmanager_bin}" create avd \
      --name "${avd}" --package "${emulator_image}" --device pixel_2 >/dev/null
    ANDROID_AVD_HOME="${emulator_home}/avd" "${emulator_bin}" -avd "${avd}" -port "${port}" \
      -no-window -no-audio -no-boot-anim -no-metrics -no-snapshot -gpu swiftshader_indirect -accel on \
      > "${emulator_home}/${avd}.log" 2>&1 &
    emulator_pids+=("$!")
    emulator_serials+=("emulator-${port}")
    echo "Started disposable emulator emulator-${port} (${emulator_image})"
  done
  for index in "${!emulator_serials[@]}"; do
    serial=${emulator_serials[$index]}
    booted=false
    for _ in $(seq 1 150); do
      if ! kill -0 "${emulator_pids[$index]}" 2>/dev/null; then
        break
      fi
      if [ "$(timeout 3 "${adb_bin}" -s "${serial}" shell getprop sys.boot_completed 2>/dev/null | tr -d '\r' || true)" = 1 ]; then
        booted=true
        break
      fi
      sleep 2
    done
    if [ "${booted}" != true ]; then
      echo "Disposable emulator ${serial} did not complete boot." >&2
      tail -n 40 "${emulator_home}/ci-${BUILD_NUMBER:-0}-$((index + 1)).log" >&2 || true
      exit 1
    fi
    echo "Emulator ${serial} is ready"
  done
  device_serials+=("${emulator_serials[@]}")
fi
if [ "${#device_serials[@]}" -gt 0 ]; then
  run_tests_on . "${device_serials[@]}"
fi
cd "${workspace_root}"
