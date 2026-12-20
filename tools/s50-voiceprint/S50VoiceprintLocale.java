package com.huawei.aisf.voiceassistant.login;

import android.app.ActivityManager;
import android.content.res.Configuration;
import android.os.Process;

/** Shell-only locale control for the Egyptian S50 test image. No app classes or app data. */
public final class S50VoiceprintLocale {
    public static void main(String[] args) throws Exception {
        if (Process.myUid() != 2000 || args.length != 1
                || (!"ar-EG".equals(args[0]) && !"en-US".equals(args[0]))) {
            throw new IllegalArgumentException();
        }
        Object am = ActivityManager.class.getMethod("getService").invoke(null);
        Class<?> service = Class.forName("android.app.IActivityManager");
        Class<?> locales = Class.forName("android.os.LocaleList");
        Configuration config = (Configuration) service.getMethod("getConfiguration").invoke(am);
        Object list = locales.getMethod("forLanguageTags", String.class).invoke(null, args[0]);
        Configuration.class.getMethod("setLocales", locales).invoke(config, list);
        Configuration.class.getField("userSetLocale").setBoolean(config, true);
        service.getMethod("updateConfiguration", Configuration.class).invoke(am, config);
    }
}
