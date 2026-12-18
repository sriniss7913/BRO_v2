#include <jni.h>
#include <android/log.h>
#include <string>
#include <vector>
#include <algorithm>
#include <thread>
#include "whisper.h"

#define LOG_TAG "WhisperJNI"
#define LOGI(...) __android_log_print(ANDROID_LOG_INFO, LOG_TAG, __VA_ARGS__)
#define LOGE(...) __android_log_print(ANDROID_LOG_ERROR, LOG_TAG, __VA_ARGS__)

extern "C" {

JNIEXPORT jlong JNICALL
Java_com_example_bro_bridge_LocalWhisperClient_nativeInitFromFile(
        JNIEnv *env,
        jobject /* thiz */,
        jstring modelPath) {
    if (modelPath == nullptr) return 0L;
    const char *pathChars = env->GetStringUTFChars(modelPath, nullptr);
    if (pathChars == nullptr) return 0L;

    struct whisper_context_params cparams = whisper_context_default_params();
    cparams.use_gpu = false;
    struct whisper_context *ctx = whisper_init_from_file_with_params(pathChars, cparams);
    if (ctx == nullptr) {
        LOGE("whisper_init_from_file_with_params failed for %s", pathChars);
    } else {
        LOGI("Loaded Whisper model from %s", pathChars);
    }
    env->ReleaseStringUTFChars(modelPath, pathChars);
    return reinterpret_cast<jlong>(ctx);
}

JNIEXPORT void JNICALL
Java_com_example_bro_bridge_LocalWhisperClient_nativeFreeContext(
        JNIEnv * /* env */,
        jobject /* thiz */,
        jlong contextPtr) {
    if (contextPtr == 0L) return;
    auto *ctx = reinterpret_cast<struct whisper_context *>(contextPtr);
    whisper_free(ctx);
    LOGI("Freed Whisper context");
}

JNIEXPORT jstring JNICALL
Java_com_example_bro_bridge_LocalWhisperClient_nativeTranscribePcm(
        JNIEnv *env,
        jobject /* thiz */,
        jlong contextPtr,
        jfloatArray pcmSamples,
        jstring languageCode,
        jint numThreads) {
    if (contextPtr == 0L || pcmSamples == nullptr) {
        return env->NewStringUTF("");
    }
    auto *ctx = reinterpret_cast<struct whisper_context *>(contextPtr);
    jsize len = env->GetArrayLength(pcmSamples);
    if (len <= 0) {
        return env->NewStringUTF("");
    }

    std::vector<float> samples(static_cast<size_t>(len));
    env->GetFloatArrayRegion(pcmSamples, 0, len, samples.data());

    const char *langChars = languageCode != nullptr ? env->GetStringUTFChars(languageCode, nullptr) : nullptr;
    std::string lang = (langChars != nullptr && langChars[0] != '\0') ? langChars : "auto";
    if (langChars != nullptr) {
        env->ReleaseStringUTFChars(languageCode, langChars);
    }

    struct whisper_full_params wparams = whisper_full_default_params(WHISPER_SAMPLING_GREEDY);
    wparams.n_threads = numThreads > 0 ? static_cast<int>(numThreads) : 4;
    wparams.translate = false;
    wparams.no_context = true;
    wparams.single_segment = true;
    wparams.print_progress = false;
    wparams.print_realtime = false;
    wparams.print_timestamps = false;
    wparams.print_special = false;
    wparams.language = lang.c_str();
    wparams.initial_prompt = "B.R.O., tonypi, jarvis-pc, Srini, C:\\Users\\srini\\Downloads, PDF, receipt, DeepSeek, Gemini, Verda, tool steps, planner, screenshot, brain/user.md";

    if (whisper_full(ctx, wparams, samples.data(), static_cast<int>(samples.size())) != 0) {
        LOGE("whisper_full failed");
        return env->NewStringUTF("");
    }

    std::string result;
    const int nSegments = whisper_full_n_segments(ctx);
    for (int i = 0; i < nSegments; ++i) {
        const char *segText = whisper_full_get_segment_text(ctx, i);
        if (segText != nullptr) {
            result += segText;
        }
    }
    return env->NewStringUTF(result.c_str());
}

} // extern "C"
