#include <jni.h>
#include <cstring>
#include <string>

#include <td/telegram/td_json_client.h>

namespace {

std::string byteArrayToUtf8String(JNIEnv* env, jbyteArray input) {
    if (input == nullptr) {
        return {};
    }
    const jsize length = env->GetArrayLength(input);
    if (length <= 0) {
        return {};
    }
    std::string out(static_cast<size_t>(length), '\0');
    env->GetByteArrayRegion(input, 0, length, reinterpret_cast<jbyte*>(out.data()));
    return out;
}

jbyteArray cStringToByteArray(JNIEnv* env, const char* text) {
    if (text == nullptr) {
        return nullptr;
    }
    const size_t length = std::strlen(text);
    jbyteArray out = env->NewByteArray(static_cast<jsize>(length));
    if (out == nullptr) {
        return nullptr;
    }
    if (length > 0) {
        env->SetByteArrayRegion(out, 0, static_cast<jsize>(length), reinterpret_cast<const jbyte*>(text));
    }
    return out;
}

}  // namespace

extern "C" {

JNIEXPORT jint JNICALL
Java_com_vaultgram_platform_JniTdJsonClient_nativeCreateClientId(
    JNIEnv* /*env*/,
    jobject /*thiz*/) {
    return static_cast<jint>(td_create_client_id());
}

JNIEXPORT void JNICALL
Java_com_vaultgram_platform_JniTdJsonClient_nativeSend(
    JNIEnv* env,
    jobject /*thiz*/,
    jint client_id,
    jbyteArray request_utf8) {
    const std::string request = byteArrayToUtf8String(env, request_utf8);
    if (request.empty()) {
        return;
    }
    td_send(static_cast<int>(client_id), request.c_str());
}

JNIEXPORT jbyteArray JNICALL
Java_com_vaultgram_platform_JniTdJsonClient_nativeReceive(
    JNIEnv* env,
    jobject /*thiz*/,
    jdouble timeout_seconds) {
    const char* response = td_receive(static_cast<double>(timeout_seconds));
    return cStringToByteArray(env, response);
}

JNIEXPORT jbyteArray JNICALL
Java_com_vaultgram_platform_JniTdJsonClient_nativeExecute(
    JNIEnv* env,
    jobject /*thiz*/,
    jbyteArray request_utf8) {
    const std::string request = byteArrayToUtf8String(env, request_utf8);
    if (request.empty()) {
        return nullptr;
    }
    const char* response = td_execute(request.c_str());
    return cStringToByteArray(env, response);
}

}  // extern "C"
