package com.huawei.aisf.voiceassistant.login;

import com.huawei.aisf.gateway.api.CommunicationSession;
import com.huawei.aisf.gateway.api.bean.LoginRequest;
import com.huawei.aisf.localcontract.Timeline;
import com.huawei.aisf.speech.voiceprint.VoiceprintEnrollmentApi;
import com.huawei.aisf.speech.voiceprint.VoiceprintEnrollmentConfig;
import com.huawei.aisf.speech.voiceprint.VoiceprintEnrollmentRequest;
import com.huawei.aisf.speech.voiceprint.VoiceprintEnrollmentResult;
import com.huawei.aisf.voiceassistant.voiceprint.VoiceprintFeature;
import com.huawei.aisf.voiceassistant.voiceprint.model.VoiceprintMember;
import com.huawei.aisf.voiceassistant.voiceprint.model.VoiceprintRepository;
import java.io.DataInputStream;
import java.io.File;
import com.huawei.aisf.voiceassistant.voiceprint.store.EncryptedVoiceprintStore;
import java.net.URI;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;
import java.util.HashMap;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.TimeUnit;
import android.content.Context;
import android.content.ContextWrapper;
import android.content.Intent;
import android.app.PendingIntent;
import android.content.pm.ApplicationInfo;
import android.os.Looper;
import android.os.Process;

/** Test client for the debuggable S50 voice assistant. Run only via its own run-as UID. */
public final class S50Voiceprint {
    static final String APP = "com.huawei.aisf.voiceassistant";

    static Context context() throws Exception {
        Looper.prepareMainLooper();
        Class<?> type = Class.forName("android.app.ActivityThread");
        Object thread = type.getMethod("systemMain").invoke(null);
        Context system = (Context) type.getMethod("getSystemContext").invoke(thread);
        Context app = system.createPackageContext(APP, 0);
        ApplicationInfo info = app.getApplicationInfo();
        if (Process.myUid() != info.uid || (info.flags & ApplicationInfo.FLAG_DEBUGGABLE) == 0) {
            throw new SecurityException("Requires the S50 debug application");
        }
        return new ContextWrapper(app) {
            @Override public Context getApplicationContext() { return this; }
        };
    }

    static void status(VoiceprintFeature feature) {
        VoiceprintRepository.Snapshot current = feature.members().snapshot();
        if (current.status != VoiceprintRepository.Status.READY) throw new IllegalStateException("LIBRARY");
        List<String> aliases = new ArrayList<>();
        for (VoiceprintMember m : current.members) {
            if (m.name.matches("Echo[0-9a-f]{16}")) aliases.add(m.name);
        }
        Object tse = feature.parameters(null).config().get("tse");
        Object ids = tse instanceof Map ? ((Map<?, ?>) tse).get("voiceprint_id") : null;
        int supplied = ids instanceof List ? ((List<?>) ids).size() : 0;
        System.out.println("STATE " + feature.isEnabled() + " " + current.members.size() + " " + supplied
            + " " + String.join(",", aliases));
    }

    static File profileDir(Context app, String name) throws Exception {
        File root = (File) Context.class.getMethod("getNoBackupFilesDir").invoke(app);
        // The two site APKs share a package and private storage across an in-place update.
        String version = app.getPackageManager().getPackageInfo(APP, 0).versionName;
        String namespace = version.endsWith("-egypt") ? "echo-eval-egypt-v1" : "echo-eval-v1";
        File dir = new File(new File(root, namespace), name);
        if (!dir.isDirectory() && !dir.mkdirs()) throw new IllegalStateException("PROFILE_DIR");
        return dir;
    }

    static EncryptedVoiceprintStore store(Context app, File dir) {
        Context isolated = new ContextWrapper(app) {
            public File getNoBackupFilesDir() { return dir; }
        };
        return new EncryptedVoiceprintStore(isolated, Runnable::run);
    }

    static EncryptedVoiceprintStore profile(Context app, String alias) throws Exception {
        if (!alias.matches("Echo[0-9a-f]{16}")) throw new IllegalArgumentException();
        return store(app, profileDir(app, alias));
    }

    static VoiceprintMember cached(Context app, String alias) throws Exception {
        List<VoiceprintMember> values = profile(app, alias).load().toCompletableFuture().get(60, TimeUnit.SECONDS);
        if (values.isEmpty()) return null;
        if (values.size() != 1 || !alias.equals(values.get(0).name)) throw new IllegalStateException("PROFILE");
        return values.get(0);
    }

    static int capacity() throws Exception {
        try {
            Class<?> type = Class.forName(APP + ".voiceprint.store.MemberArchive");
            java.lang.reflect.Field field = type.getDeclaredField("MAX_MEMBERS");
            field.setAccessible(true);
            if (field.getInt(null) == 32) return 32;
            throw new IllegalStateException("UNSUPPORTED_MEMBER_LIMIT");
        } catch (ClassNotFoundException oldApk) {
            return 3;
        }
    }

    static EncryptedVoiceprintStore archive(Context app, String key) throws Exception {
        if (!key.matches("Set[0-9a-f]{32}") || capacity() != 32) throw new IllegalArgumentException();
        return store(app, profileDir(app, key));
    }

    static Map<String,VoiceprintMember> readSet(EncryptedVoiceprintStore store) throws Exception {
        Map<String,VoiceprintMember> saved = new HashMap<>();
        for (VoiceprintMember m : store.load().toCompletableFuture().get(60, TimeUnit.SECONDS)) {
            if (!m.name.matches("Echo[0-9a-f]{16}") || saved.put(m.name, m) != null) {
                throw new IllegalStateException("INVALID_TEST_SET");
            }
        }
        return saved;
    }

    static void stage(Context app, String alias, int bytes, String key) throws Exception {
        if (!alias.matches("Echo[0-9a-f]{16}")) throw new IllegalArgumentException();
        // Accept real capture durations from the APK's 8 s minimum up to its 10 s target.
        if (bytes < 256000 || bytes > 320000 || bytes % 2 != 0) throw new IllegalArgumentException("DURATION");
        byte[] pcm = new byte[bytes];
        new DataInputStream(System.in).readFully(pcm);
        byte[] digest = java.security.MessageDigest.getInstance("SHA-256").digest(pcm);
        StringBuilder expected = new StringBuilder("Echo");
        for (int i = 0; i < 8; i++) expected.append(String.format("%02x", digest[i]));
        if (!expected.toString().equals(alias)) throw new IllegalArgumentException("AUDIO_ID");
        EncryptedVoiceprintStore batch = key == null ? null : archive(app, key);
        VoiceprintMember member = batch == null ? cached(app, alias) : readSet(batch).get(alias);
        boolean reused = member != null;
        if (member == null) {
            member = enroll(app, alias, pcm);
            EncryptedVoiceprintStore dest = batch == null ? profile(app, alias) : batch;
            dest.save(member).toCompletableFuture().get(60, TimeUnit.SECONDS);
            VoiceprintMember copy = batch == null ? cached(app, alias) : readSet(batch).get(alias);
            if (copy == null || !member.userId.equals(copy.userId)) throw new IllegalStateException("SAVE");
        }
        Arrays.fill(pcm, (byte) 0);
        System.out.println(reused ? "PROFILE REUSED" : "PROFILE SAVED");
    }

    static VoiceprintMember enroll(Context app, String alias, byte[] pcm) throws Exception {
        DeviceLoginConfig.Deployment site = new DeviceLoginConfig(app, false).load();
        LoginRequest request = site.login;
        String id = UUID.randomUUID().toString();
        URI acm = request.getEnv().getAcmUri();
        if (!"https".equals(acm.getScheme())) throw new IllegalStateException("HTTPS");
        VoiceprintEnrollmentConfig configured = site.voiceprint;
        if (configured == null || configured.endpoint == null) {
            // Older debug builds did not populate the enrollment endpoint.
            if (capacity() != 3) throw new IllegalStateException("MISSING_ENROLLMENT_ENDPOINT");
            configured = new VoiceprintEnrollmentConfig(acm.resolve("/v1/AudioNREnroll").toString());
        }
        try (Timeline.SystemTime clock = new Timeline.SystemTime();
             CommunicationSession session = CommunicationSession.create(clock, Runnable::run)) {
            if (!session.login().configure(request)) throw new IllegalStateException("LOGIN_CONFIG");
            VoiceprintEnrollmentConfig config = configured.withAuthentication(request, session.login());
            try (VoiceprintEnrollmentApi api = VoiceprintEnrollmentApi.create(config)) {
                VoiceprintEnrollmentResult result = api.enroll(new VoiceprintEnrollmentRequest(id, pcm))
                    .result().toCompletableFuture().get(55, TimeUnit.SECONDS);
                System.out.println("ENROLL " + result.error.name() + " " + result.httpStatus + " " + result.businessStatus);
                if (!result.success || result.httpStatus / 100 != 2 || result.businessStatus != 0
                        || !id.equals(result.userId) || result.voiceprintVector == null
                        || result.voiceprintVector.trim().isEmpty()) throw new IllegalStateException("ENROLL_FAILED");
                return new VoiceprintMember(id, alias, 0, "", "", result.voiceprintVector,
                    System.currentTimeMillis());
            }
        } finally {
            Arrays.fill(pcm, (byte) 0);
        }
    }

    static LoginRequest deployment(Context app) throws Exception {
        DeviceLoginConfig.Deployment current = new DeviceLoginConfig(app, false).load();
        System.out.println("APK_ENDPOINT " + (current.voiceprint != null && current.voiceprint.endpoint != null));
        return current.login;
    }

    // A name alone never authorizes changing a member. Require a matching saved
    // test profile and the same registration UUID before any modification.
    static void verifyManaged(Context app, VoiceprintFeature feature,
            List<Map<String,VoiceprintMember>> sets) throws Exception {
        for (VoiceprintMember m : feature.members().snapshot().members) {
            if (sets.stream().anyMatch(set -> set.containsKey(m.name)
                    && set.get(m.name).userId.equals(m.userId))) continue;
            VoiceprintMember copy = cached(app, m.name);
            if (copy == null || !copy.userId.equals(m.userId)) {
                throw new IllegalStateException("UNMANAGED_MEMBER");
            }
        }
    }

    static void select(Context app, VoiceprintFeature feature, String[] args,
            List<Map<String,VoiceprintMember>> sets) throws Exception {
        verifyManaged(app, feature, sets);
        boolean enable = "on".equals(args[1]);
        if (!enable && !"off".equals(args[1])) throw new IllegalArgumentException();
        List<VoiceprintMember> target = new ArrayList<>();
        for (int i = 2; i < args.length; i++) {
            VoiceprintMember member = args[0].equals("activate")
                ? sets.get(sets.size() - 1).get(args[i]) : cached(app, args[i]);
            if (member == null) throw new IllegalStateException("MISSING_PROFILE");
            target.add(member);
        }
        if (enable && target.isEmpty()) throw new IllegalArgumentException();
        VoiceprintRepository repo = feature.members();
        for (VoiceprintMember member : repo.snapshot().members) {
            repo.remove(member.userId).toCompletableFuture().get(60, TimeUnit.SECONDS);
        }
        for (VoiceprintMember member : target) {
            repo.save(member).toCompletableFuture().get(60, TimeUnit.SECONDS);
        }
        if (!feature.setEnabled(enable)
                || !app.getSharedPreferences("aisf.voiceprint.session", 0).edit().commit()) {
            throw new IllegalStateException("SWITCH");
        }
        verifyManaged(app, feature, sets);
    }

    static void run(String[] args) throws Exception {
        Context app = context();
        if ("capacity".equals(args[0])) {
            System.out.println("CAPACITY " + capacity());
            return;
        }
        if ("sizes".equals(args[0])) {
            for (VoiceprintMember member : readSet(archive(app, args[1])).values()) {
                // Only transmit the encoded byte count, never the voiceprint.
                String quoted = (String) Class.forName("org.json.JSONObject")
                    .getMethod("quote", String.class).invoke(null, member.voiceprintId);
                System.out.println("SIZE " + member.name + " " +
                    quoted.getBytes(java.nio.charset.StandardCharsets.UTF_8).length);
            }
            return;
        }
        if ("stage".equals(args[0])) {
            stage(app, args[1], Integer.parseInt(args[2]), args.length > 3 ? args[3] : null);
            return;
        }
        List<Map<String,VoiceprintMember>> sets = new ArrayList<>();
        if ("sets".equals(args[0])) {
            for (String key : args[1].split(",")) sets.add(readSet(archive(app, key)));
            args = Arrays.copyOfRange(args, 2, args.length);
        }
        if ("start".equals(args[0])) {
            Intent service = new Intent().setClassName(APP, APP + ".wake.BackgroundWakeService");
            PendingIntent start = (PendingIntent) PendingIntent.class
                .getMethod("getForegroundService", Context.class, int.class, Intent.class, int.class)
                .invoke(null, app, 0, service, PendingIntent.FLAG_ONE_SHOT | 0x04000000);
            // Some S50 builds throw in AppOps reporting after dispatch. The host always probes
            // the new process before proceeding, even when the dispatch itself reports success.
            start.send();
            System.out.println("START_REQUESTED");
            return;
        }
        try (VoiceprintFeature feature = new VoiceprintFeature(app)) {
            feature.ready().get(60, TimeUnit.SECONDS);
            if (feature.members().snapshot().status != VoiceprintRepository.Status.READY) {
                throw new IllegalStateException("LIBRARY");
            }
            switch (args[0]) {
                case "status": break;
                case "check": deployment(app); break;
                case "verify": verifyManaged(app, feature, sets); break;
                case "activate":
                case "select": select(app, feature, args, sets); break;
                default: throw new IllegalArgumentException();
            }
            status(feature);
        }
    }

    public static void main(String[] args) {
        try {
            run(args);
            System.exit(0);
        } catch (Throwable failure) {
            System.out.println("FAIL " + failure.getClass().getSimpleName());

            System.exit(1);
        }
    }
}
