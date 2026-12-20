package com.huawei.aisf.voiceassistant.voiceprint.model;
public class VoiceprintRepository {
    public enum Status { LOADING, READY, FAILED }
    public static class Snapshot {
        public Status status;
        public java.util.List<VoiceprintMember> members;
    }
    public native Snapshot snapshot();
    public native java.util.concurrent.CompletionStage<Void> remove(String id);
    public native java.util.concurrent.CompletionStage<Void> save(VoiceprintMember member);
}
