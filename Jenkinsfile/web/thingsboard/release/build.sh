#!/usr/bin/env bash
set -euo pipefail
umask 077

readonly upstream_commit=1a752bb67f83690630ce92ef67310bb35d6badd9
readonly upstream_tag=v4.4.2
readonly image=maven@sha256:dd8e01b3be719853578c07b57ff8d9bbbbfe746f802226f05b19689420815221
readonly ai_snapshot=2.1.11-20261130.141429-2
readonly ai_sha256=159e8ab2e737ed0e02149001a5eb0015ead4ad60516ac4b7e0234cb1786acc1b
readonly source_patch_sha256="${SOURCE_PATCH_SHA256:?}"
readonly source_tree="${SOURCE_TREE:?}"
readonly tools="$PWD/pipeline-source/Jenkinsfile/web/thingsboard/release"
readonly workspace="$PWD"
readonly inputs="$HOME/.cache/jenkins-thingsboard/inputs"

if [[ ! "$source_patch_sha256" =~ ^[a-f0-9]{64}$ || ! "$source_tree" =~ ^[a-f0-9]{40}$ ]]; then
    echo 'Invalid source patch SHA-256 or Git tree.' >&2
    exit 1
fi

mkdir -p release source .build-home .maven-repository .gradle-home/init.d
install -m 0600 -- "$inputs/$source_patch_sha256.patch" release/source.patch
printf '%s  %s\n' "$source_patch_sha256" source.patch > release/source.patch.sha256
(cd release && sha256sum --check source.patch.sha256)
git -C pipeline-source rev-parse HEAD > release/pipeline-commit.txt

git -C source init -q
git -C source fetch --no-tags --depth=1 https://github.com/thingsboard/thingsboard.git "refs/tags/$upstream_tag"
git -C source -c advice.detachedHead=false checkout --detach FETCH_HEAD
if [[ "$(git -C source rev-parse HEAD)" != "$upstream_commit" ]]; then
    echo 'The upstream release tag resolved to an unexpected commit.' >&2
    exit 1
fi
git -C source apply --index "$workspace/release/source.patch"

verify_source() {
    if [[ "$(git -C source rev-parse HEAD)" != "$upstream_commit" ||
          "$(git -C source write-tree)" != "$source_tree" ||
          -n "$(git -C source ls-files --others --exclude-standard)" ]] ||
        ! git -C source diff --quiet; then
        echo 'The patched source differs from the reviewed Git tree.' >&2
        exit 1
    fi
}

verify_source
dpkg_revision="1+makson.a+p${source_patch_sha256:0:12}"
cat > .gradle-home/init.d/debian-release.gradle <<EOF
gradle.projectsEvaluated {
    gradle.rootProject.allprojects { project ->
        project.tasks.matching { task -> task.name == 'buildDeb' }.configureEach { task ->
            task.release = '$dpkg_revision'
        }
    }
}
EOF

run_maven() {
    local docker_options=()
    if [[ "$1" == tests ]]; then
        docker_options=(--group-add "$(stat -c '%g' /var/run/docker.sock)"
            --mount type=bind,source=/var/run/docker.sock,target=/var/run/docker.sock
            --env 'JAVA_TOOL_OPTIONS=-Xmx2g -XX:+ExitOnOutOfMemoryError'
            --network host)
    fi
    shift
    docker run --rm --user "$(id -u):$(id -g)" "${docker_options[@]}" \
        --mount "type=bind,source=$workspace,target=/workspace" \
        --workdir /workspace/source \
        --env HOME=/workspace/.build-home \
        --env GRADLE_USER_HOME=/workspace/.gradle-home \
        --env NG_BUILD_MAX_WORKERS=1 \
        --env NODE_OPTIONS=--max_old_space_size=4096 \
        --env MAVEN_OPTS='-Xmx1024m -Duser.home=/workspace/.build-home -Dgradle.sys.org.gradle.workers.max=1 -Dgradle.sys.org.gradle.daemon=false -Dgradle.sys.org.gradle.jvmargs=-Xmx2g -Dgradle.sys.maven.repo.local=/workspace/.maven-repository' \
        --entrypoint /usr/share/maven/bin/mvn "$image" \
        -B -ntp -Dmaven.repo.local=/workspace/.maven-repository -Dthingsboard.ai.version="$ai_snapshot" "$@"
}

run_maven build --version
run_maven build -pl application -am license:format
verify_source
run_maven build -pl application -am -DskipTests -Dpkg.skip=true -Dskip.ui.build=true install
ai_directory=.maven-repository/org/thingsboard/ai/common/2.1.11-SNAPSHOT
ai_jar="$ai_directory/common-$ai_snapshot.jar"
if [[ ! -f "$ai_jar" ]]; then
    ai_jar="$ai_directory/common-2.1.11-SNAPSHOT.jar"
fi
printf '%s  %s\n' "$ai_sha256" "$ai_jar" | sha256sum --check

first_test_failure=0
test_group() {
    local group="$1"
    local status=0
    shift
    run_maven tests "$@" || status=$?
    printf '%s\t%s\n' "$group" "$status" >> release/test-phases.tsv
    if (( first_test_failure == 0 )); then
        first_test_failure="$status"
    fi
}

test_group transport -pl common/proto,common/transport/transport-api,common/transport/lwm2m,common/transport/mqtt \
    -Dpkg.skip=true --fail-at-end test
test_group dao -pl dao -Dpkg.skip=true \
    -Dtest=DeviceServiceTest,DeviceCredentialsServiceTest,DeviceCredentialsCacheTest test
test_group application -pl application -Dpkg.skip=true \
    -Dtest=ProjectInfoTest,DefaultDatabaseSchemaSettingsServiceTest,MigrationServiceTest,V4_4_2_0MigrationTest,MigrationIntegrationTest,DeviceProvisionServiceTest,DefaultTransportApiServiceTest,X509ProvisionLwM2MIntegrationTest,X509_NoTrustLwM2MIntegrationTest,X509_TrustLwM2MIntegrationTest,MqttProvisionJsonDeviceTest,MqttProvisionProtoDeviceTest,MqttV5ProvisionDeviceTest,TbResourceApiClientTest \
    test
if (( first_test_failure != 0 )); then
    exit "$first_test_failure"
fi
verify_source
run_maven build -pl application -am -DskipTests -Dpkg.skip.rpm=true -Dpkg.skip.zip=true install
verify_source
python3 -B "$tools/verify_deb.py" "$upstream_commit" "$source_patch_sha256" "$source_tree" "$image" \
    "$ai_snapshot" "$ai_sha256"
