"""Exercise the Flutter connected-device script with fake adb, emulator, avdmanager, flutter and Gradle."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = (ROOT / "resources/flutter/connected-tests.sh").read_text(encoding="utf-8")

FAKE_ADB = r"""#!/bin/bash
state="$FAKE_STATE"
if [[ "$1" == start-server ]]; then exit 0; fi
if [[ "$1" == devices ]]; then
  echo 'List of devices attached'
  cat "$state/physical" "$state/emulators" 2>/dev/null | sed 's/$/\tdevice/'
  exit 0
fi
if [[ "$1" == -s ]]; then
  serial=$2; shift 2
  case "$*" in
    "shell getprop ro.product.model") grep "^$serial " "$state/models" | cut -d' ' -f2 ;;
    "shell getprop sys.boot_completed") grep -qx "$serial" "$state/emulators" 2>/dev/null && echo 1 ;;
    "shell getprop ro.build.version.release") sed -n "s/^$serial //p" "$state/pc_releases" 2>/dev/null ;;
    "shell dumpsys power")
      if grep -qx "$serial" "$state/asleep" 2>/dev/null; then echo '  mWakefulness=Dozing'; else echo '  mWakefulness=Awake'; fi ;;
    "shell dumpsys window")
      # Real dumpsys window output is long; print plenty before and after the keyguard line.
      seq 1 20000 | sed 's/^/    mWindow=/'
      if grep -qx "$serial" "$state/locked" 2>/dev/null; then echo '    isKeyguardShowing=true'; else echo '    isKeyguardShowing=false'; fi
      seq 1 20000 | sed 's/^/    mToken=/' ;;
    "emu kill") echo "$serial" >> "$state/killed"; sed -i "/^$serial\$/d" "$state/emulators" ;;
  esac
  exit 0
fi
exit 0
"""
FAKE_EMULATOR = r"""#!/bin/bash
port=""
while [[ $# -gt 0 ]]; do [[ "$1" == -port ]] && port=$2; shift; done
echo "emulator-$port" >> "$FAKE_STATE/emulators"
echo "emulator-$port" >> "$FAKE_STATE/started"
trap 'exit 0' TERM
while true; do sleep 0.2; done
"""
FAKE_AVDMANAGER = r"""#!/bin/bash
cat >/dev/null
echo "$ANDROID_AVD_HOME" > "$FAKE_STATE/avd_home"
"""
FAKE_FLUTTER = r"""#!/bin/bash
if [[ "$1" == test ]]; then echo "$4" >> "$FAKE_STATE/flutter_runs"; fi
"""
# Records the devices of each run and leaves a JUnit result where AGP does, below the directory it is started in.
FAKE_GRADLEW = """#!/bin/bash
echo "$ANDROID_SERIAL" >> "$FAKE_STATE/gradle_serial"
mkdir -p build/app/outputs/androidTest-results/connected
echo "$ANDROID_SERIAL" > build/app/outputs/androidTest-results/connected/TEST-device.xml
"""
# Records each win-emulator call; the nth AVD it starts is reached as 127.0.0.1:1564(2n-1) and runs the Android
# version of its name (14 without one). With FAKE_PC_FAIL_START=n the nth start fails, as it does when the PC is
# off or its emulator does not boot.
FAKE_WIN_EMULATOR = r"""#!/bin/bash
command=$1; shift
echo "$command $*" >> "$FAKE_STATE/pc_calls"
echo "$ADB" > "$FAKE_STATE/pc_adb"
case $command in
  list) cat "$FAKE_STATE/pc_list" 2>/dev/null ;;
  start)
    if [[ $(grep -c '^start ' "$FAKE_STATE/pc_calls") == "${FAKE_PC_FAIL_START:-0}" ]]; then
      echo 'win-emulator: the emulator did not boot' >&2; exit 1
    fi ;;
  env)
    serial="127.0.0.1:$((15639 + 2 * $(grep -c '^env ' "$FAKE_STATE/pc_calls")))"
    echo "$serial" >> "$FAKE_STATE/pc_serials"
    case $1 in ci-api30) release=11 ;; *) release=14 ;; esac
    echo "$serial $release" >> "$FAKE_STATE/pc_releases"
    printf 'unset ADB_SERVER_SOCKET ANDROID_ADB_SERVER_PORT\nexport ANDROID_SERIAL=%s\n' "$serial" ;;
esac
"""


class ConnectedDevicesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.workspace = self.root / "workspace"
        sdk = self.root / "android-cache/flutter-android-sdk"
        self.tools = {
            "adb": (sdk / "platform-tools/adb", FAKE_ADB),
            "emulator": (sdk / "emulator/emulator", FAKE_EMULATOR),
            "avdmanager": (sdk / "cmdline-tools/latest/bin/avdmanager", FAKE_AVDMANAGER),
            "flutter": (self.root / "flutter-cache/fvm/versions/3.47.8/bin/flutter", FAKE_FLUTTER),
        }
        for path, body in self.tools.values():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
            path.chmod(0o755)
        (sdk / "system-images/android-34/default/x86_64").mkdir(parents=True)
        self.kvm = self.root / "kvm"
        self.kvm.write_text("")
        source = self.workspace / "source"
        (source / "integration_test").mkdir(parents=True)
        (source / "integration_test/app_test.dart").write_text("// test\n")
        (source / "android/app/src/androidTest").mkdir(parents=True)
        (source / "android/app/src/androidTest/Placeholder.kt").write_text("// test\n")
        gradlew = source / "android/gradlew"
        gradlew.write_text(FAKE_GRADLEW)
        gradlew.chmod(0o755)
        (source / "connected-device-minimum.txt").write_text("2\n")
        (source / "connected-device-exclude.txt").write_text("# Play Protect blocks installs\nSM-G930F\n")
        for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "fixture"]):
            subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=ci@example.invalid", *args],
                           cwd=source, check=True, capture_output=True)

    def devices(self, physical, models=()):
        (self.state / "physical").write_text("".join(f"{serial}\n" for serial in physical))
        (self.state / "models").write_text("".join(f"{serial} {model}\n" for serial, model in models))

    def run_script(self, **overrides):
        env = {k: v for k, v in os.environ.items() if k not in ("ANDROID_SERIAL",)}
        env.update({
            "FAKE_STATE": str(self.state), "PROJECT_WORKDIR": ".", "BUILD_NUMBER": "7",
            "ANDROID_CACHE_ROOT": str(self.root / "android-cache"),
            "FLUTTER_CACHE_ROOT": str(self.root / "flutter-cache"), "FLUTTER_VERSION": "3.47.8",
            "CONNECTED_KVM_DEVICE": str(self.kvm),
            "PROJECT_REPO": "git@github.com:maksonlee/classic-calculator.git",
            # Without win-emulator the emulators start on this host; the PC tests install the fake.
            "CONNECTED_WIN_EMULATOR": str(self.root / "missing-win-emulator"),
        })
        env.update(overrides)
        return subprocess.run(["bash"], input=SCRIPT.encode(), cwd=self.workspace, env=env, capture_output=True, timeout=120)

    def lines(self, name):
        path = self.state / name
        return path.read_text().split() if path.exists() else []

    def leftovers(self):
        return sorted(p.name for p in self.workspace.iterdir() if p.name.startswith("connected-"))

    def test_enough_physical_devices_use_no_emulator_and_skip_foreign_ones(self):
        self.devices(["PHONE1", "PHONE2", "OLDPHONE", "emulator-5564"],
                     [("PHONE1", "SM-G9910"), ("PHONE2", "SM-S9110"), ("OLDPHONE", "SM-G930F")])
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        out = result.stdout.decode()
        self.assertIn("Ignoring emulator-5564", out)
        self.assertIn("Skipping excluded Android device OLDPHONE (SM-G930F)", out)
        self.assertEqual(self.lines("flutter_runs"), ["PHONE1", "PHONE2"])
        self.assertEqual(self.lines("gradle_serial"), ["PHONE1,PHONE2"])
        self.assertEqual(self.lines("started"), [])
        self.assertEqual(self.leftovers(), [])

    def test_missing_physical_devices_are_replaced_by_disposable_emulators(self):
        for physical, started in ((["PHONE1"], 1), ([], 2)):
            with self.subTest(physical=physical):
                for name in ("flutter_runs", "gradle_serial", "started", "killed", "emulators"):
                    (self.state / name).unlink(missing_ok=True)
                self.devices(physical + ["emulator-5564"], [("PHONE1", "SM-G9910")])
                result = self.run_script()
                self.assertEqual(result.returncode, 0, result.stderr.decode())
                emulators = self.lines("started")
                self.assertEqual(len(emulators), started)
                self.assertTrue(all(serial.startswith("emulator-55") and serial != "emulator-5564" for serial in emulators))
                self.assertEqual(self.lines("flutter_runs"), physical + emulators)
                self.assertEqual(self.lines("gradle_serial"), [",".join(physical + emulators)])
                self.assertEqual(sorted(self.lines("killed")), sorted(emulators))
                self.assertEqual(self.leftovers(), [])
                self.assertTrue(self.lines("avd_home")[0].startswith(str(self.workspace / "connected-emulators.")))

    def test_locked_or_sleeping_phones_are_skipped_and_replaced_by_emulators(self):
        self.devices(["PHONE1", "PHONE2", "PHONE3"], [("PHONE1", "SM-G9910"), ("PHONE2", "SM-S9110"), ("PHONE3", "SM-A5")])
        (self.state / "locked").write_text("PHONE2\n")
        (self.state / "asleep").write_text("PHONE3\n")
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        out = result.stdout.decode()
        self.assertIn("Skipping Android device PHONE2 (SM-S9110): it shows its lock screen", out)
        self.assertIn("Skipping Android device PHONE3 (SM-A5): its screen is Dozing", out)
        emulators = self.lines("started")
        self.assertEqual(len(emulators), 1)
        self.assertEqual(self.lines("flutter_runs"), ["PHONE1"] + emulators)
        self.assertEqual(self.lines("gradle_serial"), [",".join(["PHONE1"] + emulators)])

    def test_fails_clearly_when_no_emulator_can_make_up_the_difference(self):
        self.devices(["PHONE1"], [("PHONE1", "SM-G9910")])
        result = self.run_script(CONNECTED_KVM_DEVICE=str(self.root / "missing-kvm"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Only 1 of 2 Android devices are usable, and no emulator can be started", result.stderr.decode())
        self.assertEqual(self.lines("flutter_runs"), [])
        self.assertEqual(self.leftovers(), [])

    def test_a_failing_test_still_removes_the_emulators(self):
        self.devices([])
        self.tools["flutter"][0].write_text("#!/bin/bash\n[[ $1 == test ]] && exit 9\nexit 0\n")
        result = self.run_script()
        self.assertEqual(result.returncode, 9)
        self.assertEqual(sorted(self.lines("killed")), sorted(self.lines("started")))
        self.assertEqual(len(self.lines("started")), 2)
        self.assertEqual(self.leftovers(), [])


    def use_windows_pc(self):
        fake = self.root / "win-emulator"
        fake.write_text(FAKE_WIN_EMULATOR)
        fake.chmod(0o755)
        return {"CONNECTED_WIN_EMULATOR": str(fake)}

    def test_missing_devices_are_made_up_by_emulators_on_the_windows_pc_one_at_a_time(self):
        # Another session's win-emulator tunnel is not this build's device.
        self.devices(["127.0.0.1:15699"])
        (self.state / "pc_list").write_text("* classic-calculator-ci-3-1\n* classic-calculator-ci-probe\n"
                                            "  classic-calculator-ci-4-1\n* learn-chess-ci-50\n")
        result = self.run_script(**self.use_windows_pc())
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        out = result.stdout.decode()
        self.assertIn("Ignoring 127.0.0.1:15699", out)
        self.assertIn("CONNECTED_EMULATOR_HOST=windows-pc", out)
        self.assertEqual(out.count("CONNECTED_EMULATOR_HOST="), 1)
        pc = self.lines("pc_serials")
        self.assertEqual(pc, ["127.0.0.1:15641", "127.0.0.1:15643"])
        self.assertEqual(self.lines("started"), [])
        self.assertEqual(self.lines("flutter_runs"), pc)
        # One Gradle run for each emulator, and the results of each are kept.
        self.assertEqual(self.lines("gradle_serial"), pc)
        results = self.workspace / "source/build/app/outputs/androidTest-results/connected"
        self.assertEqual([(results / f"pc-emulator-{n}/TEST-device.xml").read_text().strip() for n in (1, 2)], pc)
        # The first emulator is stopped and deleted before the second is created.
        image = "--image system-images;android-34;default;x86_64 --device pixel_2"
        self.assertEqual((self.state / "pc_calls").read_text().splitlines(), [
            "list ", "stop classic-calculator-ci-3-1", "delete classic-calculator-ci-3-1",
            f"create classic-calculator-ci-7-1 {image}", "start classic-calculator-ci-7-1",
            "env classic-calculator-ci-7-1",
            "stop classic-calculator-ci-7-1", "delete classic-calculator-ci-7-1",
            f"create classic-calculator-ci-7-2 {image}", "start classic-calculator-ci-7-2",
            "env classic-calculator-ci-7-2",
            "stop classic-calculator-ci-7-2", "delete classic-calculator-ci-7-2",
        ])
        self.assertEqual(self.lines("pc_adb"), [str(self.tools["adb"][0])])
        self.assertEqual(self.leftovers(), [])

    def test_the_prepared_ci_avds_are_the_pc_emulators_in_turn_and_are_never_deleted(self):
        def once(avd):
            return [f"start {avd}", f"env {avd}", f"stop {avd}"]

        # Other prepared AVDs are not CI's.
        both = "= base-api30\n= base-api35\n= ci-api30\n= ci-api34\n"
        ready = ["list ", "stop ci-api34", "stop ci-api30"]
        for listing, physical, minimum, expected, versions in (
                (both, [], 2, ready + once("ci-api34") + once("ci-api30"), [14, 11]),
                (both, ["PHONE1"], 2, ready + once("ci-api34"), [14]),
                (both, [], 3, ready + once("ci-api34") + once("ci-api30") + once("ci-api34"), [14, 11, 14]),
                # A PC with only one of them uses it for every missing device.
                ("= ci-api34\n", [], 2, ["list ", "stop ci-api34"] + once("ci-api34") * 2, [14, 14])):
            with self.subTest(listing=listing, physical=physical, minimum=minimum):
                for name in ("flutter_runs", "gradle_serial", "pc_calls", "pc_serials", "pc_releases"):
                    (self.state / name).unlink(missing_ok=True)
                self.devices(physical, [("PHONE1", "SM-G9910")])
                (self.workspace / "source/connected-device-minimum.txt").write_text(f"{minimum}\n")
                (self.state / "pc_list").write_text(listing)
                result = self.run_script(**self.use_windows_pc())
                self.assertEqual(result.returncode, 0, result.stderr.decode())
                self.assertEqual((self.state / "pc_calls").read_text().splitlines(), expected)
                started = [line for line in result.stdout.decode().splitlines() if line.startswith("Started ")]
                self.assertEqual(started, [
                    f"Started prepared emulator {serial} ({'ci-api34' if version == 14 else 'ci-api30'}, "
                    f"Android {version}) on the Windows PC"
                    for serial, version in zip(self.lines("pc_serials"), versions, strict=True)])
                # Physical devices are tested after the PC's emulators.
                self.assertEqual(self.lines("flutter_runs"), self.lines("pc_serials") + physical)
                self.assertEqual(self.lines("gradle_serial"), self.lines("pc_serials") + physical)
                self.assertEqual(self.lines("started"), [])

    def test_a_prepared_ci_avd_that_does_not_start_is_stopped_and_this_host_takes_over(self):
        ready = ["list ", "stop ci-api34", "stop ci-api30"]
        for physical, fail_start, expected in (
                (["PHONE1"], "1", ready + ["start ci-api34", "stop ci-api34"]),
                ([], "2", ready + ["start ci-api34", "env ci-api34", "stop ci-api34",
                                   "start ci-api30", "stop ci-api30"])):
            with self.subTest(fail_start=fail_start):
                for name in ("flutter_runs", "pc_calls", "pc_serials", "started", "killed", "emulators"):
                    (self.state / name).unlink(missing_ok=True)
                self.devices(physical, [("PHONE1", "SM-G9910")])
                (self.state / "pc_list").write_text("= ci-api30\n= ci-api34\n")
                result = self.run_script(FAKE_PC_FAIL_START=fail_start, **self.use_windows_pc())
                self.assertEqual(result.returncode, 0, result.stderr.decode())
                self.assertIn("The Windows PC could not provide 1 emulator(s), so this host starts them.",
                              result.stdout.decode())
                self.assertEqual((self.state / "pc_calls").read_text().splitlines(), expected)
                self.assertEqual(len(self.lines("started")), 1)
                self.assertEqual(self.leftovers(), [])

    def test_this_host_starts_the_emulators_the_pc_could_not_start(self):
        for fail_start, on_pc, on_host in (("1", 0, 2), ("2", 1, 1)):
            with self.subTest(fail_start=fail_start):
                for name in ("flutter_runs", "gradle_serial", "pc_calls", "pc_serials", "started", "killed",
                             "emulators"):
                    (self.state / name).unlink(missing_ok=True)
                self.devices([])
                result = self.run_script(FAKE_PC_FAIL_START=fail_start, **self.use_windows_pc())
                self.assertEqual(result.returncode, 0, result.stderr.decode())
                out = result.stdout.decode()
                self.assertIn(f"The Windows PC could not provide {on_host} emulator(s), so this host starts them.",
                              out)
                self.assertEqual(out.count("CONNECTED_EMULATOR_HOST=windows-pc"), on_pc)
                self.assertEqual(out.count("CONNECTED_EMULATOR_HOST=local-kvm"), 1)
                emulators = self.lines("started")
                self.assertEqual(len(emulators), on_host)
                # What ran on the PC is not run again on this host.
                self.assertEqual(len(self.lines("pc_serials")), on_pc)
                self.assertEqual(self.lines("flutter_runs"), self.lines("pc_serials") + emulators)
                calls = (self.state / "pc_calls").read_text().splitlines()
                for index in range(1, int(fail_start) + 1):
                    self.assertIn(f"stop classic-calculator-ci-7-{index}", calls)
                    self.assertIn(f"delete classic-calculator-ci-7-{index}", calls)
                self.assertEqual(self.leftovers(), [])

    def test_a_failing_test_stops_the_pc_emulator_and_starts_no_further_one(self):
        self.devices([])
        self.tools["flutter"][0].write_text("#!/bin/bash\n[[ $1 == test ]] && exit 9\nexit 0\n")
        result = self.run_script(**self.use_windows_pc())
        self.assertEqual(result.returncode, 9)
        calls = (self.state / "pc_calls").read_text().splitlines()
        self.assertEqual(calls[-2:], ["stop classic-calculator-ci-7-1", "delete classic-calculator-ci-7-1"])
        self.assertNotIn("start classic-calculator-ci-7-2", calls)


if __name__ == "__main__":
    unittest.main()
