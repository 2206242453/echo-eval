package com.huawei.aisf.voiceassistant.voiceprint;
import com.huawei.aisf.voiceassistant.voiceprint.model.VoiceprintRepository;
import com.huawei.aisf.media.api.bean.MediaOpenParameters;
public class VoiceprintFeature implements AutoCloseable {
    public VoiceprintFeature(android.content.Context c) {}
    public native VoiceprintRepository members();
    public native java.util.concurrent.CompletableFuture<Void> ready();
    public native boolean isEnabled();
    public native boolean setEnabled(boolean on);
    public native MediaOpenParameters parameters(MediaOpenParameters base);
    public native void close();
}
