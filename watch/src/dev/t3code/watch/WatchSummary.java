package dev.t3code.watch;

import android.content.ComponentName;
import android.content.Context;
import android.content.SharedPreferences;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.text.format.DateFormat;
import android.util.Log;
import androidx.wear.tiles.TileService;
import androidx.wear.watchface.complications.datasource.ComplicationDataSourceUpdateRequester;
import java.time.Instant;
import java.util.Date;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.ScheduledFuture;
import java.util.concurrent.TimeUnit;
import org.json.JSONArray;
import org.json.JSONObject;

/** The only persisted data shared with the tile and watch face is aggregate status. */
final class WatchSummary {
    private static final String CACHE = "glance_status";
    private static final long MIN_READ_PERIOD_MS = 45_000;
    private static final long STALE_AFTER_MS = 5 * 60_000;
    private static final long SURFACE_WAIT_MS = 5_000;
    private static final ExecutorService NETWORK = Executors.newSingleThreadExecutor();
    private static final ScheduledExecutorService DEADLINES = Executors.newSingleThreadScheduledExecutor();
    private static final Handler MAIN = new Handler(Looper.getMainLooper());
    private static long lastAttempt = -MIN_READ_PERIOD_MS;
    private static long lastNotification = -MIN_READ_PERIOD_MS;
    private static long generation;
    private static CompletableFuture<WatchSummary> running;

    final long checkedAt;
    final long resetAt;
    final int usedPercent;
    final int waiting;
    final boolean paired;
    final String highestLabel;
    final boolean activeKnown;
    final String activeTitle;
    final int sessionPercent;
    final long sessionResetAt;
    final String sessionLabel;
    final int weeklyPercent;
    final long weeklyResetAt;
    final String weeklyLabel;
    private final long bridgeUpdatedAt;

    private WatchSummary(
            long checkedAt,
            long resetAt,
            int usedPercent,
            int waiting,
            boolean paired,
            String highestLabel,
            long bridgeUpdatedAt,
            boolean activeKnown,
            String activeTitle,
            int sessionPercent,
            long sessionResetAt,
            String sessionLabel,
            int weeklyPercent,
            long weeklyResetAt,
            String weeklyLabel) {
        this.checkedAt = checkedAt;
        this.resetAt = resetAt;
        this.usedPercent = usedPercent;
        this.waiting = waiting;
        this.paired = paired;
        this.highestLabel = highestLabel == null ? "" : highestLabel;
        this.bridgeUpdatedAt = bridgeUpdatedAt;
        this.activeKnown = activeKnown;
        this.activeTitle = activeTitle == null ? "" : activeTitle;
        this.sessionPercent = sessionPercent;
        this.sessionResetAt = sessionResetAt;
        this.sessionLabel = sessionLabel == null || sessionLabel.isEmpty() ? "Session" : sessionLabel;
        this.weeklyPercent = weeklyPercent;
        this.weeklyResetAt = weeklyResetAt;
        this.weeklyLabel = weeklyLabel == null || weeklyLabel.isEmpty() ? "Weekly" : weeklyLabel;
    }

    private static SharedPreferences prefs(Context context) {
        return context.getSharedPreferences(CACHE, Context.MODE_PRIVATE);
    }

    static WatchSummary cached(Context context) {
        SharedPreferences values = prefs(context);
        return new WatchSummary(
                values.getLong("checked", 0),
                values.getLong("reset", 0),
                values.getInt("used", -1),
                values.getInt("waiting", -1),
                values.getBoolean("paired", false),
                values.getString("highest_label", ""),
                values.getLong("bridge_updated", 0),
                values.getBoolean("active_known", false),
                values.getString("active_title", ""),
                values.getInt("session_used", -1),
                values.getLong("session_reset", 0),
                values.getString("session_label", "Session"),
                values.getInt("weekly_used", -1),
                values.getLong("weekly_reset", 0),
                values.getString("weekly_label", "Weekly"));
    }

    static synchronized void record(Context context, JSONObject snapshot) {
        WatchSummary old = cached(context);
        WatchSummary updated = from(snapshot, System.currentTimeMillis());
        if (updated.bridgeUpdatedAt > 0 && updated.bridgeUpdatedAt < old.bridgeUpdatedAt) {
            return;
        }
        AlertNotifier.onState(context, snapshot);
        persist(context, updated);
        if (old.waiting != updated.waiting
                || old.usedPercent != updated.usedPercent
                || old.resetAt != updated.resetAt
                || !old.highestLabel.equals(updated.highestLabel)
                || old.activeKnown != updated.activeKnown
                || !old.activeTitle.equals(updated.activeTitle)
                || old.sessionPercent != updated.sessionPercent
                || old.sessionResetAt != updated.sessionResetAt
                || !old.sessionLabel.equals(updated.sessionLabel)
                || old.weeklyPercent != updated.weeklyPercent
                || old.weeklyResetAt != updated.weeklyResetAt
                || !old.weeklyLabel.equals(updated.weeklyLabel)
                || !old.isRecent(updated.checkedAt)) {
            notifySurfaces(context, false);
        }
    }

    static synchronized void clear(Context context) {
        generation++;
        lastAttempt = -MIN_READ_PERIOD_MS;
        prefs(context).edit().clear().apply();
        notifySurfaces(context, true);
    }

    /** A tile and a complication requesting together share one pinned, read-only bridge call. */
    static CompletableFuture<WatchSummary> forSurface(Context context) {
        Context app = context.getApplicationContext();
        CompletableFuture<WatchSummary> full = fetch(app);
        if (full.isDone()) {
            return full;
        }
        CompletableFuture<WatchSummary> bounded = new CompletableFuture<>();
        ScheduledFuture<?> deadline = DEADLINES.schedule(
                () -> bounded.complete(cached(app)), SURFACE_WAIT_MS, TimeUnit.MILLISECONDS);
        full.whenComplete((summary, error) -> {
            deadline.cancel(false);
            if (error == null) {
                bounded.complete(summary);
            } else {
                bounded.complete(cached(app));
            }
        });
        return bounded;
    }

    /** Runs a shared read-only state refresh without the 5-second surface timeout. */
    static CompletableFuture<WatchSummary> refreshBackground(Context context) {
        return fetch(context.getApplicationContext());
    }

    private static synchronized CompletableFuture<WatchSummary> fetch(Context app) {
        WatchSummary previous = cached(app);
        if (running != null) {
            return running;
        }
        long now = SystemClock.elapsedRealtime();
        long cacheAge = System.currentTimeMillis() - previous.checkedAt;
        if (now - lastAttempt < MIN_READ_PERIOD_MS || (cacheAge >= 0 && cacheAge < MIN_READ_PERIOD_MS)) {
            return CompletableFuture.completedFuture(previous);
        }
        lastAttempt = now;
        long requestGeneration = generation;
        CompletableFuture<WatchSummary> answer = new CompletableFuture<>();
        running = answer;
        NETWORK.execute(() -> {
            Enrollment enrollment = null;
            JSONObject snapshot = null;
            try {
                PairingStore store = new PairingStore(app);
                enrollment = store.load();
                if (enrollment != null && enrollment.bootstrap == null) {
                    BridgeClient client = new BridgeClient(enrollment);
                    snapshot = client.state();
                    client.migrateLanPin(store);
                }
            } catch (Exception ignored) {
                // The previous check keeps its timestamp on transport or credential failure.
            }
            synchronized (WatchSummary.class) {
                if (requestGeneration == generation) {
                    if (snapshot != null) {
                        record(app, snapshot);
                    } else if (enrollment != null && enrollment.bootstrap == null && !cached(app).paired) {
                        prefs(app).edit().putBoolean("paired", true).apply();
                    }
                }
                running = null;
                answer.complete(cached(app));
            }
        });
        return answer;
    }

    private static WatchSummary from(JSONObject state, long now) {
        JSONArray approvals = state.optJSONArray("approvals");
        int waiting = -1;
        if (approvals != null && !hasIssue(state, "approvals_error")) {
            waiting = 0;
            for (int i = 0; i < approvals.length(); i++) {
                JSONObject request = approvals.optJSONObject(i);
                if (request != null && !request.isNull("id") && !request.optString("id", "").isEmpty()
                        && !request.isNull("command") && !request.optString("command", "").isEmpty()
                        && (request.optBoolean("can_approve", true) || request.optBoolean("can_deny", true))) {
                    waiting++;
                }
            }
        }
        double highest = -1;
        long resetAt = 0;
        String highestLabel = "";
        JSONArray limits = state.optJSONArray("usage");
        boolean usageOk = !hasIssue(state, "usage_error");
        if (limits != null && usageOk) {
            for (int i = 0; i < limits.length(); i++) {
                JSONObject window = limits.optJSONObject(i);
                if (window == null || !"fresh".equals(window.optString("status"))) {
                    continue;
                }
                double used = window.optDouble("used_percent", -1);
                long resets = timestamp(window.optString("resets_at", ""));
                if (Double.isFinite(used) && used >= 0 && used > highest && (resets == 0 || resets > now)) {
                    highest = used;
                    resetAt = resets;
                    highestLabel = summarizeLabel(window);
                }
            }
        }
        int percent = highest < 0 ? -1 : (int) Math.round(Math.min(highest, 100));

        boolean activeKnown = false;
        String activeTitle = "";
        int sessionPercent = -1;
        long sessionResetAt = 0;
        String sessionLabel = "Session";
        int weeklyPercent = -1;
        long weeklyResetAt = 0;
        String weeklyLabel = "Weekly";
        JSONObject active = usageOk ? state.optJSONObject("active_usage") : null;
        if (active != null) {
            activeKnown = true;
            activeTitle = active.optString("title", active.optString("provider", "")).trim();
            JSONObject session = active.optJSONObject("session");
            if (session != null) {
                sessionPercent = freshPercent(session, now);
                sessionResetAt = timestamp(session.optString("resets_at", ""));
                String label = session.optString("label", "").trim();
                if (!label.isEmpty()) {
                    sessionLabel = label;
                }
            }
            JSONObject weekly = active.optJSONObject("weekly");
            if (weekly != null) {
                weeklyPercent = freshPercent(weekly, now);
                weeklyResetAt = timestamp(weekly.optString("resets_at", ""));
                String label = weekly.optString("label", "").trim();
                if (!label.isEmpty()) {
                    weeklyLabel = label;
                }
            }
        }

        return new WatchSummary(
                now,
                resetAt,
                percent,
                waiting,
                true,
                highestLabel,
                timestamp(state.optString("updated_at", "")),
                activeKnown,
                activeTitle,
                sessionPercent,
                sessionResetAt,
                sessionLabel,
                weeklyPercent,
                weeklyResetAt,
                weeklyLabel);
    }

    private static int freshPercent(JSONObject window, long now) {
        if (!"fresh".equals(window.optString("status"))) {
            return -1;
        }
        double used = window.optDouble("used_percent", -1);
        long resets = timestamp(window.optString("resets_at", ""));
        if (!Double.isFinite(used) || used < 0 || (resets > 0 && resets <= now)) {
            return -1;
        }
        return (int) Math.round(Math.min(used, 100));
    }

    private static String summarizeLabel(JSONObject window) {
        String provider = window.optString("provider", "").trim();
        String label = window.optString("label", "").trim();
        if (label.isEmpty()) {
            return provider;
        }
        String compact = label.replace("Gemini Models · ", "").replace("Claude and GPT models · ", "3P · ")
                .replace(" Limit", "").trim();
        if (provider.isEmpty() || compact.equalsIgnoreCase(provider)) {
            return compact;
        }
        return provider + " · " + compact;
    }

    private static boolean hasIssue(JSONObject state, String field) {
        return !state.isNull(field) && !state.optString(field, "").isEmpty();
    }

    private static long timestamp(String value) {
        try {
            return Instant.parse(value).toEpochMilli();
        } catch (RuntimeException ignored) {
            return 0;
        }
    }

    private static void persist(Context context, WatchSummary summary) {
        prefs(context).edit()
                .putLong("checked", summary.checkedAt)
                .putLong("reset", summary.resetAt)
                .putInt("used", summary.usedPercent)
                .putInt("waiting", summary.waiting)
                .putBoolean("paired", summary.paired)
                .putString("highest_label", summary.highestLabel)
                .putLong("bridge_updated", summary.bridgeUpdatedAt)
                .putBoolean("active_known", summary.activeKnown)
                .putString("active_title", summary.activeTitle)
                .putInt("session_used", summary.sessionPercent)
                .putLong("session_reset", summary.sessionResetAt)
                .putString("session_label", summary.sessionLabel)
                .putInt("weekly_used", summary.weeklyPercent)
                .putLong("weekly_reset", summary.weeklyResetAt)
                .putString("weekly_label", summary.weeklyLabel)
                .apply();
    }

    private static void notifySurfaces(Context context, boolean force) {
        long now = SystemClock.elapsedRealtime();
        if (!force && now - lastNotification < MIN_READ_PERIOD_MS) {
            return;
        }
        lastNotification = now;
        Context app = context.getApplicationContext();
        MAIN.post(() -> {
            try {
                TileService.getUpdater(app).requestUpdate(StatusTileService.class);
            } catch (RuntimeException error) {
                Log.w("T3Watch", "Tile refresh request unavailable", error);
            }
            try {
                ComplicationDataSourceUpdateRequester.create(app,
                        new ComponentName(app, StatusComplicationService.class)).requestUpdateAll();
            } catch (RuntimeException error) {
                Log.w("T3Watch", "Complication refresh request unavailable", error);
            }
        });
    }

    boolean isRecent(long now) {
        return checkedAt > 0 && now >= checkedAt && now - checkedAt < STALE_AFTER_MS;
    }

    boolean hasSession(long now) {
        return activeKnown && isRecent(now) && sessionPercent >= 0 && (sessionResetAt == 0 || sessionResetAt > now);
    }

    boolean hasWeekly(long now) {
        return activeKnown && isRecent(now) && weeklyPercent >= 0 && (weeklyResetAt == 0 || weeklyResetAt > now);
    }

    boolean hasQuota(long now) {
        if (activeKnown) {
            return hasSession(now) || hasWeekly(now);
        }
        return isRecent(now) && usedPercent >= 0 && (resetAt == 0 || resetAt > now);
    }

    int activePercent(long now) {
        if (!activeKnown) {
            return hasQuota(now) ? usedPercent : -1;
        }
        int s = hasSession(now) ? sessionPercent : -1;
        int w = hasWeekly(now) ? weeklyPercent : -1;
        return Math.max(s, w);
    }

    boolean hasApprovals(long now) {
        return isRecent(now) && waiting >= 0;
    }

    long validUntil(boolean includeQuota) {
        long deadline = checkedAt + STALE_AFTER_MS;
        if (!includeQuota) {
            return deadline;
        }
        if (activeKnown) {
            if (sessionPercent >= 0 && sessionResetAt > 0) {
                deadline = Math.min(deadline, sessionResetAt);
            }
            if (weeklyPercent >= 0 && weeklyResetAt > 0) {
                deadline = Math.min(deadline, weeklyResetAt);
            }
            return deadline;
        }
        return resetAt > 0 ? Math.min(deadline, resetAt) : deadline;
    }

    long nextTransitionAfter(long after) {
        long staleAt = checkedAt + STALE_AFTER_MS;
        long next = staleAt;
        if (activeKnown) {
            if (sessionPercent >= 0 && sessionResetAt > after && sessionResetAt < next) {
                next = sessionResetAt;
            }
            if (weeklyPercent >= 0 && weeklyResetAt > after && weeklyResetAt < next) {
                next = weeklyResetAt;
            }
        } else if (usedPercent >= 0 && resetAt > after && resetAt < next) {
            next = resetAt;
        }
        return next;
    }

    String checkedLabel(Context context) {
        return checkedAt <= 0 ? "" : DateFormat.getTimeFormat(context).format(new Date(checkedAt));
    }

    static WatchSummary preview() {
        return new WatchSummary(
                System.currentTimeMillis(),
                0,
                23,
                2,
                true,
                "Antigravity · Gemini",
                0,
                true,
                "Antigravity · Gemini",
                3,
                0,
                "Session",
                23,
                0,
                "Weekly");
    }
}
