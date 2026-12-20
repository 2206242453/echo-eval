package com.huawei.aisf.voiceassistant.voiceprint.store;
import com.huawei.aisf.voiceassistant.voiceprint.model.VoiceprintMember;
public class EncryptedVoiceprintStore {
    public EncryptedVoiceprintStore(android.content.Context context, java.util.concurrent.Executor io) {}
    public native java.util.concurrent.CompletionStage<java.util.List<VoiceprintMember>> load();
    public native java.util.concurrent.CompletionStage<Void> save(VoiceprintMember member);
}
