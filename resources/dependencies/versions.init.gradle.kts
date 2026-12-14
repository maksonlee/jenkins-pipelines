// Gradle init script for the dependencyUpdates step, passed with -I so that no project file changes. It applies the
// Gradle Versions Plugin, which then applies its settings plugin once the settings script has been evaluated: every
// project of the build gets the dependencyUpdates task, and the root project's task writes one report for all.
//
// Pre-releases are left out here rather than with --reject-pre-releases: task options are part of Gradle's task
// names, and some projects (share-notes) require release signing whenever a task name contains "release".
import com.github.benmanes.gradle.versions.VersionsPlugin
import com.github.benmanes.gradle.versions.updates.DependencyUpdatesTask

initscript {
    repositories {
        gradlePluginPortal()
    }
    dependencies {
        classpath("io.github.ben-manes:gradle-versions-plugin:0.67.0")
    }
}

apply<VersionsPlugin>()

gradle.rootProject(Action<Project> {
    tasks.withType(DependencyUpdatesTask::class.java).configureEach {
        rejectPreReleases = true
    }
})
