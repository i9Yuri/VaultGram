# Preservar metodos JNI do cliente singleton TDLib 1.8.72
-keep class com.vaultgram.platform.JniTdJsonClient {
    private static native <methods>;
    private native <methods>;
}
