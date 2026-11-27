package dev.t3code.watch;

import android.content.Context;
import android.content.SharedPreferences;
import java.util.Collections;
import java.util.HashSet;
import java.util.Set;

/** Stores watch-local notification preferences and alert deduplication state. */
final class AlertPreferences {
    private static final String PREFS = "alerts";
    private static final String KEY_APPROVALS = "approvals_enabled";
    private static final String KEY_USAGE = "usage_enabled";
    private static final String KEY_ASKED_PERM = "asked_permission";
    private static final String KEY_SEEN_APPROVALS = "seen_approvals";
    private static final String KEY_USAGE_INIT = "usage_initialized";
    private static final String KEY_USAGE_STATE = "usage_state";

    private AlertPreferences() {}

    static SharedPreferences prefs(Context context) {
        return context.getApplicationContext().getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    static boolean approvalsEnabled(Context context) {
        return prefs(context).getBoolean(KEY_APPROVALS, true);
    }

    static void setApprovalsEnabled(Context context, boolean enabled) {
        prefs(context).edit().putBoolean(KEY_APPROVALS, enabled).apply();
    }

    static boolean usageEnabled(Context context) {
        return prefs(context).getBoolean(KEY_USAGE, true);
    }

    static void setUsageEnabled(Context context, boolean enabled) {
        prefs(context).edit().putBoolean(KEY_USAGE, enabled).apply();
    }

    static boolean anyEnabled(Context context) {
        return approvalsEnabled(context) || usageEnabled(context);
    }

    static boolean permissionAsked(Context context) {
        return prefs(context).getBoolean(KEY_ASKED_PERM, false);
    }

    static void markPermissionAsked(Context context) {
        prefs(context).edit().putBoolean(KEY_ASKED_PERM, true).apply();
    }

    static Set<String> seenApprovals(Context context) {
        return new HashSet<>(prefs(context).getStringSet(KEY_SEEN_APPROVALS, Collections.emptySet()));
    }

    static void saveSeenApprovals(Context context, Set<String> ids) {
        prefs(context).edit().putStringSet(KEY_SEEN_APPROVALS, new HashSet<>(ids)).apply();
    }

    static boolean usageInitialized(Context context) {
        return prefs(context).getBoolean(KEY_USAGE_INIT, false);
    }

    static String usageStateJson(Context context) {
        return prefs(context).getString(KEY_USAGE_STATE, "{}");
    }

    static void saveUsageState(Context context, boolean initialized, String json) {
        prefs(context).edit()
                .putBoolean(KEY_USAGE_INIT, initialized)
                .putString(KEY_USAGE_STATE, json)
                .apply();
    }

    static void clearUsageTracking(Context context) {
        prefs(context).edit()
                .remove(KEY_USAGE_INIT)
                .remove(KEY_USAGE_STATE)
                .apply();
    }

    static void clearAll(Context context) {
        prefs(context).edit().clear().apply();
    }
}
