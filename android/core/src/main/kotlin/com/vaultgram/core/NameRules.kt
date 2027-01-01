package com.vaultgram.core

import com.ibm.icu.lang.UCharacter
import com.ibm.icu.text.Normalizer2

fun codePointLength(text: String): Int = text.codePointCount(0, text.length)

fun takeCodePoints(text: String, maxCodePoints: Int): String {
    if (maxCodePoints <= 0) return ""
    val total = codePointLength(text)
    if (maxCodePoints >= total) return text
    val endIndex = text.offsetByCodePoints(0, maxCodePoints)
    return text.substring(0, endIndex)
}

private fun isUnicodeWhitespaceOnly(text: String): Boolean {
    var i = 0
    while (i < text.length) {
        val cp = text.codePointAt(i)
        if (!Character.isWhitespace(cp) && !UCharacter.isUWhiteSpace(cp) && !UCharacter.isSpaceChar(cp)) {
            return false
        }
        i += Character.charCount(cp)
    }
    return true
}

fun validateName(name: String): String {
    if (
        hasIsolatedSurrogate(name) ||
        name.isEmpty() ||
        isUnicodeWhitespaceOnly(name) ||
        name == "." ||
        name == ".." ||
        name.any { it == '/' || it == '\\' || it == '\u0000' } ||
        codePointLength(name) > MAX_NAME_CODEPOINTS
    ) {
        throw VaultError("invalid_name", "Nome inválido.")
    }
    return name
}

fun nameKey(name: String): String {
    val normalized = Normalizer2.getNFCInstance().normalize(validateName(name))
    return UCharacter.foldCase(normalized, UCharacter.FOLD_CASE_DEFAULT)
}

fun splitName(name: String): Pair<String, String> {
    validateName(name)
    val idx = name.lastIndexOf('.')
    if (idx > 0 && name.codePointCount(idx, name.length) <= MAX_EXTENSION_CODEPOINTS) {
        return name.substring(0, idx) to name.substring(idx)
    }
    return name to ""
}

fun collisionCandidateName(name: String, k: Int): String {
    if (k < 2) {
        throw VaultError("invalid_name", "Índice de colisão inválido.")
    }
    val (stem, ext) = splitName(name)
    val suffix = " ($k)"
    val maxStem = MAX_NAME_CODEPOINTS - codePointLength(suffix) - codePointLength(ext)
    if (maxStem < 0) {
        throw VaultError("invalid_name", "Extensão excede limite para sufixo de colisão.")
    }
    return takeCodePoints(stem, maxStem) + suffix + ext
}

fun conflictCopyName(name: String, deviceId: String): String {
    if (!isId(deviceId)) {
        throw VaultError("integrity", "Identificador de dispositivo inválido.")
    }
    val (stem, ext) = splitName(name)
    val suffix = " (conflito ${deviceId.substring(0, 6)})"
    val maxStem = MAX_NAME_CODEPOINTS - codePointLength(suffix) - codePointLength(ext)
    if (maxStem < 0) {
        throw VaultError("invalid_name", "Extensão excede limite para nome de conflito.")
    }
    return takeCodePoints(stem, maxStem) + suffix + ext
}
