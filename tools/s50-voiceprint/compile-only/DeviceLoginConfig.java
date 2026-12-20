// Compile-time signatures for APK v84. Never include these types in the test DEX.
package com.huawei.aisf.voiceassistant.login;
import android.content.Context;
import com.huawei.aisf.gateway.api.bean.LoginRequest;
import com.huawei.aisf.speech.voiceprint.VoiceprintEnrollmentConfig;
class DeviceLoginConfig {
    DeviceLoginConfig(Context c, boolean log) {}
    native Deployment load() throws Exception;
    static class Deployment {
        LoginRequest login;
        VoiceprintEnrollmentConfig voiceprint;
    }
}
