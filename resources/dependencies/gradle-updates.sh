#!/bin/bash
# Run the Gradle Versions Plugin's dependencyUpdates task in the build container, from the project's Gradle
# directory, with the init script in DEPENDENCY_INIT_SCRIPT, which leaves pre-releases out. The report (plain text
# and JSON) goes to $DEPENDENCY_REPORT_DIR/gradle and the Gradle log to $DEPENDENCY_REPORT_DIR/gradle.log. The
# report settings are system properties, not task options, because task options count as task names (see the init
# script).
# A project that verifies its dependencies (gradle/verification-metadata.xml) runs with lenient verification: the
# plugin and the candidate versions it looks up are not in the project's metadata. Nothing in the checkout changes
# apart from Gradle's own build directories.
set -euo pipefail
report_dir="${DEPENDENCY_REPORT_DIR:?DEPENDENCY_REPORT_DIR is required}"
init_script="${DEPENDENCY_INIT_SCRIPT:?DEPENDENCY_INIT_SCRIPT is required}"
mkdir -p "$report_dir/gradle"

args=(-I "$init_script" "-DoutputFormatter=plain,json" "-DoutputDir=$report_dir/gradle" dependencyUpdates
      --console=plain --no-daemon --max-workers=1)
if [[ -f gradle/verification-metadata.xml ]]; then
    echo 'gradle/verification-metadata.xml: this run uses --dependency-verification lenient; the project is unchanged.'
    args+=(--dependency-verification lenient)
fi

echo "+ ./gradlew ${args[*]}"
status=0
./gradlew "${args[@]}" > "$report_dir/gradle.log" 2>&1 || status=$?
if [[ $status -ne 0 ]]; then
    echo "dependencyUpdates exited with status $status; the last lines of gradle.log:"
    tail -n 80 "$report_dir/gradle.log"
    exit "$status"
fi
grep -E '^BUILD (SUCCESSFUL|FAILED)' "$report_dir/gradle.log" || true
