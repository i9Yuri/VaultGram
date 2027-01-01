plugins {
    kotlin("jvm")
}

kotlin {
    jvmToolchain(21)
}

dependencies {
    // Unicode 16.0.0 deterministico (equivalente ao str.casefold() do Python 3.14)
    implementation("com.ibm.icu:icu4j:76.1")

    testImplementation(platform("org.junit:junit-bom:5.12.2"))
    testImplementation("org.junit.jupiter:junit-jupiter")
    testRuntimeOnly("org.junit.platform:junit-platform-launcher")
}

tasks.test {
    useJUnitPlatform()
    // Limite modesto para execucao em 8 GB de RAM
    maxHeapSize = "512m"
}
