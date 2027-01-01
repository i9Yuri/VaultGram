plugins {
    id("com.android.library") version "8.9.2" apply false
    kotlin("android") version "2.1.21" apply false
    kotlin("jvm") version "2.1.21" apply false
}

allprojects {
    group = "com.vaultgram"
    version = "0.1.0-SNAPSHOT"

    repositories {
        google()
        mavenCentral()
    }
}
