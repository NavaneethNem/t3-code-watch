package dev.t3code.watch;

import android.Manifest;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Build;
import android.text.format.DateFormat;
import java.text.DecimalFormat;
import java.time.Instant;
import java.time.ZoneId;
import java.time.ZonedDateTime;
import java.time.format.DateTimeFormatter;
import java.util.ArrayList;
import java.util.Date;
import java.util.HashSet;
import java.util.List;
import java.util.Locale;
import java.util.Set;
import org.json.JSONArray;
import org.json.JSONObject;

/** Dispatches watch-local notifications for pending command approvals and >=90% usage windows. */
final class AlertNotifier {
    static final String ACTION_REVIEW_APPROVAL = "dev.t3code.watch.action.REVIEW_APPROVAL";
    static final String ACTION_OPEN_LIMITS = "dev.t3code.watch.action.OPEN_LIMITS";
    static final String EXTRA_APPROVAL_ID = "approval_id";

    private static final String CHANNEL_APPROVALS = "approvals";
    private static final String CHANNEL_USAGE = "usage_limits";
    private static final String TAG_APPROVAL_PREFIX = "approval:";
    private static final String TAG_USAGE_PREFIX = "usage:";
    private static final int ID_APPROVAL = 1;
    private static final int ID_USAGE = 2;
    private static final double USAGE_TRIGGER_PERCENT = 90.0;
    private static final double USAGE_RESET_HYSTERESIS = 85.0;
    private static final long APPROVAL_TIMEOUT_MS = 15 * 60_000L;
    private static final long RESET_JUMP_MS = 5 * 60_000L;
    private static final long PAST_GRACE_MS = 60_000L;

    private static volatile String activeReviewId;

    private AlertNotifier() {}

    static void setActiveReviewId(String id) {
        activeReviewId = id != null && !id.isEmpty() ? id : null;
    }

    static boolean canNotify(Context context) {
        Context app = context.getApplicationContext();
        if (Build.VERSION.SDK_INT >= 33
                && app.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS)
                        != PackageManager.PERMISSION_GRANTED) {
            return false;
        }
        NotificationManager manager = app.getSystemService(NotificationManager.class);
        return manager != null && manager.areNotificationsEnabled();
    }

    static synchronized void onState(Context context, JSONObject state) {
        if (state == null) {
            return;
        }
        Context app = context.getApplicationContext();
        NotificationManager manager = app.getSystemService(NotificationManager.class);
        boolean allowed = canNotify(app);
        processApprovals(app, manager, allowed, state);
        processUsage(app, manager, allowed, state);
    }

    static synchronized void markApprovalViewed(Context context, String approvalId) {
        if (approvalId == null || approvalId.isEmpty()) {
            return;
        }
        Context app = context.getApplicationContext();
        NotificationManager manager = app.getSystemService(NotificationManager.class);
        if (manager != null) {
            manager.cancel(TAG_APPROVAL_PREFIX + approvalId, ID_APPROVAL);
        }
        Set<String> seen = AlertPreferences.seenApprovals(app);
        if (seen.add(approvalId)) {
            AlertPreferences.saveSeenApprovals(app, seen);
        }
    }

    static synchronized void disableApprovals(Context context) {
        Context app = context.getApplicationContext();
        NotificationManager manager = app.getSystemService(NotificationManager.class);
        Set<String> seen = AlertPreferences.seenApprovals(app);
        if (manager != null) {
            for (String id : seen) {
                manager.cancel(TAG_APPROVAL_PREFIX + id, ID_APPROVAL);
            }
        }
        AlertPreferences.saveSeenApprovals(app, new HashSet<>());
    }

    static synchronized void disableUsageAlerts(Context context) {
        Context app = context.getApplicationContext();
        NotificationManager manager = app.getSystemService(NotificationManager.class);
        JSONObject usageState = parseObject(AlertPreferences.usageStateJson(app));
        if (manager != null) {
            JSONArray names = usageState.names();
            if (names != null) {
                for (int i = 0; i < names.length(); i++) {
                    String key = names.optString(i, "");
                    if (!key.isEmpty()) {
                        manager.cancel(TAG_USAGE_PREFIX + key, ID_USAGE);
                    }
                }
            }
        }
        AlertPreferences.clearUsageTracking(app);
    }

    static synchronized void clear(Context context) {
        activeReviewId = null;
        Context app = context.getApplicationContext();
        NotificationManager manager = app.getSystemService(NotificationManager.class);
        if (manager != null) {
            manager.cancelAll();
        }
        AlertPreferences.clearAll(app);
    }

    private static void processApprovals(Context app, NotificationManager manager, boolean allowed, JSONObject state) {
        if (!AlertPreferences.approvalsEnabled(app)) {
            disableApprovals(app);
            return;
        }
        JSONArray approvals = state.optJSONArray("approvals");
        if (approvals == null || hasIssue(state, "approvals_error")) {
            return;
        }
        List<JSONObject> validItems = new ArrayList<>();
        Set<String> currentIds = new HashSet<>();
        for (int i = 0; i < approvals.length(); i++) {
            JSONObject item = approvals.optJSONObject(i);
            if (item == null) {
                continue;
            }
            String id = string(item, "id");
            String command = string(item, "command");
            boolean canApprove = item.optBoolean("can_approve", true);
            boolean canDeny = item.optBoolean("can_deny", true);
            if (!id.isEmpty() && !command.isEmpty() && (canApprove || canDeny)) {
                validItems.add(item);
                currentIds.add(id);
            }
        }
        Set<String> previousSeen = AlertPreferences.seenApprovals(app);
        Set<String> nextSeen = new HashSet<>();
        for (String oldId : previousSeen) {
            if (currentIds.contains(oldId)) {
                nextSeen.add(oldId);
            } else if (manager != null) {
                manager.cancel(TAG_APPROVAL_PREFIX + oldId, ID_APPROVAL);
            }
        }
        for (JSONObject item : validItems) {
            String id = string(item, "id");
            if (nextSeen.contains(id)) {
                continue;
            }
            if (id.equals(activeReviewId)) {
                nextSeen.add(id);
                if (manager != null) {
                    manager.cancel(TAG_APPROVAL_PREFIX + id, ID_APPROVAL);
                }
                continue;
            }
            if (allowed && manager != null) {
                ensureChannels(manager);
                manager.notify(TAG_APPROVAL_PREFIX + id, ID_APPROVAL, buildApprovalNotification(app, item));
                nextSeen.add(id);
            }
        }
        AlertPreferences.saveSeenApprovals(app, nextSeen);
    }

    private static void processUsage(Context app, NotificationManager manager, boolean allowed, JSONObject state) {
        if (!AlertPreferences.usageEnabled(app)) {
            disableUsageAlerts(app);
            return;
        }
        JSONArray limits = state.optJSONArray("usage");
        if (limits == null || hasIssue(state, "usage_error")) {
            return;
        }
        long now = System.currentTimeMillis();
        boolean initialized = AlertPreferences.usageInitialized(app);
        JSONObject usageState = parseObject(AlertPreferences.usageStateJson(app));
        boolean sawFreshWindow = false;
        for (int i = 0; i < limits.length(); i++) {
            JSONObject window = limits.optJSONObject(i);
            if (window == null || !"fresh".equalsIgnoreCase(string(window, "status"))) {
                continue;
            }
            double used = window.optDouble("used_percent", Double.NaN);
            if (!Double.isFinite(used) || used < 0) {
                continue;
            }
            long resetsAt = timestamp(string(window, "resets_at"));
            if (resetsAt > 0 && resetsAt <= now) {
                continue;
            }
            sawFreshWindow = true;
            String providerId = string(window, "provider_id");
            String provider = string(window, "provider");
            String windowId = string(window, "window_id");
            String label = string(window, "label");
            String key = (!providerId.isEmpty() ? providerId : provider)
                    + "|" + (!windowId.isEmpty() ? windowId : label);
            if ("|".equals(key)) {
                continue;
            }
            JSONObject entry = usageState.optJSONObject(key);
            boolean alerted = entry != null && entry.optBoolean("alerted", false);
            long alertedResetAt = entry != null ? entry.optLong("reset_at", 0) : 0;
            if (alerted && hasWindowReset(used, resetsAt, alertedResetAt, now)) {
                alerted = false;
                usageState.remove(key);
                if (manager != null) {
                    manager.cancel(TAG_USAGE_PREFIX + key, ID_USAGE);
                }
            }
            if (used >= USAGE_TRIGGER_PERCENT && !alerted) {
                if (!initialized) {
                    putAlertedWindow(usageState, key, resetsAt);
                } else if (allowed && manager != null) {
                    ensureChannels(manager);
                    manager.notify(
                            TAG_USAGE_PREFIX + key,
                            ID_USAGE,
                            buildUsageNotification(app, provider, label, used, resetsAt));
                    putAlertedWindow(usageState, key, resetsAt);
                }
            }
        }
        boolean nextInitialized = initialized || sawFreshWindow;
        AlertPreferences.saveUsageState(app, nextInitialized, usageState.toString());
    }

    private static boolean hasWindowReset(double used, long resetsAt, long alertedResetAt, long now) {
        if (used < USAGE_RESET_HYSTERESIS) {
            return true;
        }
        if (alertedResetAt > 0 && now > alertedResetAt + PAST_GRACE_MS) {
            return true;
        }
        return resetsAt > 0 && alertedResetAt > 0 && resetsAt - alertedResetAt > RESET_JUMP_MS;
    }

    private static void putAlertedWindow(JSONObject usageState, String key, long resetsAt) {
        try {
            usageState.put(key, new JSONObject().put("alerted", true).put("reset_at", resetsAt));
        } catch (Exception ignored) {
            // JSON keys are valid strings.
        }
    }

    private static void ensureChannels(NotificationManager manager) {
        if (manager.getNotificationChannel(CHANNEL_APPROVALS) == null) {
            NotificationChannel approvals = new NotificationChannel(
                    CHANNEL_APPROVALS,
                    "Command approvals",
                    NotificationManager.IMPORTANCE_HIGH);
            approvals.setDescription("Alerts when T3 Code asks to approve a shell command");
            approvals.enableVibration(true);
            approvals.setVibrationPattern(new long[] { 0, 180, 90, 240 });
            manager.createNotificationChannel(approvals);
        }
        if (manager.getNotificationChannel(CHANNEL_USAGE) == null) {
            NotificationChannel usage = new NotificationChannel(
                    CHANNEL_USAGE,
                    "Usage limits (90%+)",
                    NotificationManager.IMPORTANCE_HIGH);
            usage.setDescription("Alerts when a provider usage window reaches 90%");
            usage.enableVibration(true);
            usage.setVibrationPattern(new long[] { 0, 220 });
            manager.createNotificationChannel(usage);
        }
    }

    private static Notification buildApprovalNotification(Context app, JSONObject item) {
        String id = string(item, "id");
        String thread = display(string(item, "thread"));
        String command = sanitizeSingleLine(string(item, "command"));
        String cwd = sanitizeSingleLine(string(item, "cwd"));
        long whenMs = timestamp(string(item, "requested_at"));

        String title = thread.isEmpty() ? "Approve command?" : "Approve · " + thread;
        StringBuilder expanded = new StringBuilder(command);
        if (!cwd.isEmpty()) {
            expanded.append("\n").append(cwd);
        }

        Intent intent = new Intent(app, MainActivity.class)
                .setAction(ACTION_REVIEW_APPROVAL)
                .setData(Uri.parse("t3watch://approval/" + Uri.encode(id)))
                .putExtra(EXTRA_APPROVAL_ID, id)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK
                        | Intent.FLAG_ACTIVITY_CLEAR_TOP
                        | Intent.FLAG_ACTIVITY_SINGLE_TOP);
        PendingIntent tap = PendingIntent.getActivity(
                app,
                id.hashCode(),
                intent,
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);

        long when = whenMs > 0 ? whenMs : System.currentTimeMillis();
        Notification publicVersion = new Notification.Builder(app, CHANNEL_APPROVALS)
                .setSmallIcon(R.drawable.watch_complication_icon)
                .setContentTitle("T3 Code")
                .setContentText("Command approval waiting")
                .setColor(0xff8cdfff)
                .setShowWhen(true)
                .setWhen(when)
                .build();

        Notification.Builder builder = new Notification.Builder(app, CHANNEL_APPROVALS)
                .setSmallIcon(R.drawable.watch_complication_icon)
                .setContentTitle(title)
                .setContentText(command)
                .setStyle(new Notification.BigTextStyle().bigText(expanded.toString()))
                .setContentIntent(tap)
                .setAutoCancel(true)
                .setOnlyAlertOnce(true)
                .setTimeoutAfter(APPROVAL_TIMEOUT_MS)
                .setVisibility(Notification.VISIBILITY_PRIVATE)
                .setPublicVersion(publicVersion)
                .setColor(0xff8cdfff)
                .setShowWhen(true)
                .setWhen(when);
        return builder.build();
    }

    private static Notification buildUsageNotification(
            Context app, String provider, String label, double used, long resetsAt) {
        String subject = provider.isEmpty() ? "Model usage" : display(provider);
        String pctText = new DecimalFormat("0.#").format(Math.min(used, 100.0)) + "%";
        String title = pctText + " used · " + subject;
        String cleanLabel = display(label)
                .replace("Gemini Models · ", "Gemini · ")
                .replace("Claude and GPT models · ", "3P · ")
                .replace(" Limit", "")
                .trim();
        if (cleanLabel.isEmpty() || cleanLabel.equalsIgnoreCase(subject)) {
            cleanLabel = "Usage limit";
        }
        StringBuilder body = new StringBuilder(cleanLabel).append(" hit ").append(pctText);
        if (resetsAt > 0) {
            body.append(" · Resets ").append(formatLocalTime(app, resetsAt));
        }
        Intent intent = new Intent(app, MainActivity.class)
                .setAction(ACTION_OPEN_LIMITS)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK
                        | Intent.FLAG_ACTIVITY_CLEAR_TOP
                        | Intent.FLAG_ACTIVITY_SINGLE_TOP);
        PendingIntent tap = PendingIntent.getActivity(
                app,
                0,
                intent,
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);

        return new Notification.Builder(app, CHANNEL_USAGE)
                .setSmallIcon(R.drawable.watch_complication_icon)
                .setContentTitle(title)
                .setContentText(body.toString())
                .setStyle(new Notification.BigTextStyle().bigText(body.toString()))
                .setContentIntent(tap)
                .setAutoCancel(true)
                .setOnlyAlertOnce(true)
                .setColor(used >= 95.0 ? 0xffffb1ad : 0xffffcf83)
                .setShowWhen(true)
                .setWhen(System.currentTimeMillis())
                .build();
    }

    private static String formatLocalTime(Context app, long millis) {
        try {
            Date date = new Date(millis);
            if (ZonedDateTime.now().toLocalDate().equals(
                    Instant.ofEpochMilli(millis).atZone(ZoneId.systemDefault()).toLocalDate())) {
                return DateFormat.getTimeFormat(app).format(date);
            }
            return Instant.ofEpochMilli(millis).atZone(ZoneId.systemDefault())
                    .format(DateTimeFormatter.ofPattern("EEE, MMM d", Locale.getDefault()))
                    + " " + DateFormat.getTimeFormat(app).format(date);
        } catch (RuntimeException error) {
            return "";
        }
    }

    private static JSONObject parseObject(String raw) {
        try {
            return new JSONObject(raw);
        } catch (Exception ignored) {
            return new JSONObject();
        }
    }

    private static boolean hasIssue(JSONObject state, String field) {
        return !state.isNull(field) && !state.optString(field, "").isEmpty();
    }

    private static String string(JSONObject value, String key) {
        return value == null || value.isNull(key) ? "" : value.optString(key, "");
    }

    private static long timestamp(String value) {
        if (value == null || value.isEmpty()) {
            return 0;
        }
        try {
            if (value.matches("[0-9]{10,13}")) {
                return Long.parseLong(value) * (value.length() == 13 ? 1 : 1000);
            }
            return Instant.parse(value).toEpochMilli();
        } catch (RuntimeException ignored) {
            return 0;
        }
    }

    private static String display(String value) {
        return value.replaceAll("[\\p{Cf}\\p{Cc}]", " ").trim();
    }

    private static String sanitizeSingleLine(String value) {
        StringBuilder out = new StringBuilder(value.length());
        for (int offset = 0; offset < value.length();) {
            int cp = value.codePointAt(offset);
            offset += Character.charCount(cp);
            if (cp == '\n' || cp == '\r') {
                out.append(' ');
            } else if (cp < 32 || cp > 126) {
                out.append("⟦U+").append(Integer.toHexString(cp).toUpperCase(Locale.ROOT)).append('⟧');
            } else {
                out.appendCodePoint(cp);
            }
        }
        return out.toString().trim();
    }
}
