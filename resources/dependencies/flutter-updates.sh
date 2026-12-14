#!/bin/bash
# Run in the Flutter build container from the project's Flutter directory: `flutter pub outdated` lists newer Dart
# packages (text and JSON in $DEPENDENCY_REPORT_DIR/pub-outdated.*). `flutter build apk --config-only --debug` writes
# the Gradle files Flutter generates (android/local.properties with the SDK paths) without building, and
# gradle-updates.sh reports the Android side from android/. FLUTTER_VERSION comes from the project's .fvmrc.
set -euo pipefail
report_dir="${DEPENDENCY_REPORT_DIR:?DEPENDENCY_REPORT_DIR is required}"
gradle_script="${DEPENDENCY_GRADLE_SCRIPT:?DEPENDENCY_GRADLE_SCRIPT is required}"
mkdir -p "$report_dir"

fvm install "${FLUTTER_VERSION:?FLUTTER_VERSION is required}"
flutter="/home/ubuntu/fvm/versions/$FLUTTER_VERSION/bin/flutter"
"$flutter" config --no-analytics > /dev/null
"$flutter" --version

"$flutter" pub get
"$flutter" pub outdated > "$report_dir/pub-outdated.txt"
"$flutter" pub outdated --json > "$report_dir/pub-outdated.json"
cat "$report_dir/pub-outdated.txt"

"$flutter" build apk --config-only --debug
cd android
bash "$gradle_script"
