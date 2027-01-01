pluginManagement {
    repositories {
        google()
        mavenCentral()
        gradlePluginPortal()
    }
}

rootProject.name = "vaultgram-android"

include(":core", ":transport", ":platform")
