// Top-level build file where you can add configuration options common to all sub-projects/modules.
plugins {
    alias(libs.plugins.android.application) apply false
    alias(libs.plugins.kotlin.android) apply false
    alias(libs.plugins.android.library) apply false
}

// Merge every plugin compileOnly dependency (annotation/core/server/ocean AARs +
// agent_lib_common/app_agent_lib classes) into resource/jar/albatross.jar.
// Plugin modules then only need: compileOnly(files(".../albatross.jar"))
tasks.register<Exec>("albatrossJar") {
    group = "build"
    description = "Build resource/jar/albatross.jar with all plugin compileOnly dependencies"
    dependsOn(
        ":agent_lib_common:bundleLibCompileToJarRelease",
        ":app_agent_lib:bundleLibCompileToJarRelease",
    )
    workingDir = rootDir
    commandLine(
        "python3",
        rootProject.file("../script/build_albatross_jar.py").absolutePath,
        "--no-build",
    )
}

