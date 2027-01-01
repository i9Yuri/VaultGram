package com.vaultgram.platform

import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import org.w3c.dom.Document
import org.w3c.dom.Element
import java.io.File
import javax.xml.parsers.DocumentBuilderFactory

class ManifestAndBackupRulesTest {

    private val androidNs = "http://schemas.android.com/apk/res/android"
    private val expectedDomains = setOf("root", "file", "database", "sharedpref", "external")

    private fun parseXml(relativePath: String): Document {
        val candidates = listOf(
            File(relativePath),
            File("platform/$relativePath"),
            File("android/platform/$relativePath"),
        )
        val file = candidates.firstOrNull { it.exists() } ?: File(relativePath)
        assertTrue(file.isFile, "Arquivo XML ausente: ${file.absolutePath}")
        val factory = DocumentBuilderFactory.newInstance().apply {
            isNamespaceAware = true
        }
        return factory.newDocumentBuilder().parse(file)
    }

    @Test
    fun `manifest disables backup and cleartext traffic and declares required permissions`() {
        val doc = parseXml("src/main/AndroidManifest.xml")

        val permissions = doc.getElementsByTagName("uses-permission").let { list ->
            (0 until list.length).map { (list.item(it) as Element).getAttributeNS(androidNs, "name") }.toSet()
        }
        assertEquals(
            setOf(
                "android.permission.INTERNET",
                "android.permission.FOREGROUND_SERVICE",
                "android.permission.FOREGROUND_SERVICE_DATA_SYNC",
                "android.permission.POST_NOTIFICATIONS",
            ),
            permissions,
        )

        val app = doc.getElementsByTagName("application").item(0) as Element
        assertEquals("false", app.getAttributeNS(androidNs, "allowBackup"))
        assertEquals("false", app.getAttributeNS(androidNs, "usesCleartextTraffic"))
        assertEquals("@xml/full_backup_content", app.getAttributeNS(androidNs, "fullBackupContent"))
        assertEquals("@xml/data_extraction_rules", app.getAttributeNS(androidNs, "dataExtractionRules"))

        val services = doc.getElementsByTagName("service")
        var foundWorkForeground = false
        for (i in 0 until services.length) {
            val svc = services.item(i) as Element
            if (svc.getAttributeNS(androidNs, "name") == "androidx.work.impl.foreground.SystemForegroundService") {
                assertEquals("dataSync", svc.getAttributeNS(androidNs, "foregroundServiceType"))
                assertEquals("false", svc.getAttributeNS(androidNs, "exported"))
                foundWorkForeground = true
            }
        }
        assertTrue(foundWorkForeground, "SystemForegroundService dataSync não declarado.")
    }

    @Test
    fun `data extraction rules exclude cloud backup and device transfer for A13`() {
        val doc = parseXml("src/main/res/xml/data_extraction_rules.xml")
        for (sectionName in listOf("cloud-backup", "device-transfer")) {
            val section = doc.getElementsByTagName(sectionName).item(0) as Element
            val excludes = section.getElementsByTagName("exclude")
            val domains = (0 until excludes.length).map { idx ->
                val el = excludes.item(idx) as Element
                assertEquals(".", el.getAttribute("path"))
                el.getAttribute("domain")
            }.toSet()
            assertEquals(expectedDomains, domains, "Domínios excluídos incompletos em $sectionName")
        }
    }

    @Test
    fun `full backup content excludes all legacy backup domains`() {
        val doc = parseXml("src/main/res/xml/full_backup_content.xml")
        val excludes = doc.getElementsByTagName("exclude")
        val domains = (0 until excludes.length).map { idx ->
            val el = excludes.item(idx) as Element
            assertEquals(".", el.getAttribute("path"))
            el.getAttribute("domain")
        }.toSet()
        assertEquals(expectedDomains, domains)
    }
}
