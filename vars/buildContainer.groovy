// Resource limits shared by every Android and Flutter build container. The projects' Gradle and Kotlin daemons may
// each use a 2 GB heap, so the limit leaves room for both plus metaspace, code cache and native memory. Four CPUs
// match the four Gradle workers the projects' gradle.properties ask for. A job whose tests need a third large JVM
// beside those two can ask for more memory (memoryGb in androidCi and dependencyUpdates).
def resourceArgs(int memoryGb = 6) {
    if (memoryGb < 6 || memoryGb > 10) {
        error "buildContainer: memoryGb must be between 6 and 10, not ${memoryGb}"
    }
    return [
        '--cpus=4',
        "--memory=${memoryGb}g".toString(),
        '--memory-reservation=2g',
        "--memory-swap=${memoryGb + 1}g".toString()
    ]
}
