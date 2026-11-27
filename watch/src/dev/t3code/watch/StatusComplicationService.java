package dev.t3code.watch;

import android.app.PendingIntent;
import android.content.Intent;
import android.os.Handler;
import android.os.Looper;
import android.os.RemoteException;
import androidx.wear.watchface.complications.data.ComplicationData;
import androidx.wear.watchface.complications.data.ComplicationText;
import androidx.wear.watchface.complications.data.ComplicationType;
import androidx.wear.watchface.complications.data.LongTextComplicationData;
import androidx.wear.watchface.complications.data.PlainComplicationText;
import androidx.wear.watchface.complications.data.ShortTextComplicationData;
import androidx.wear.watchface.complications.datasource.ComplicationDataTimeline;
import androidx.wear.watchface.complications.datasource.ComplicationDataSourceService;
import androidx.wear.watchface.complications.datasource.ComplicationRequest;
import androidx.wear.watchface.complications.datasource.TimeInterval;
import androidx.wear.watchface.complications.datasource.TimelineEntry;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;

public final class StatusComplicationService extends ComplicationDataSourceService {
    private final Handler main = new Handler(Looper.getMainLooper());

    @Override
    public void onComplicationRequest(ComplicationRequest request, ComplicationRequestListener listener) {
        if (request.isImmediateResponseRequired()) {
            deliver(request.getComplicationType(), WatchSummary.cached(this), listener);
            return;
        }
        WatchSummary.forSurface(this).whenComplete((summary, error) -> main.post(() ->
                deliver(request.getComplicationType(), error == null ? summary : WatchSummary.cached(this), listener)));
    }

    @Override
    public ComplicationData getPreviewData(ComplicationType type) {
        return data(type, WatchSummary.preview(), System.currentTimeMillis(), true);
    }

    private void deliver(ComplicationType type, WatchSummary summary, ComplicationRequestListener listener) {
        long now = System.currentTimeMillis();
        ComplicationData current = data(type, summary, now, false);
        try {
            if (current == null || (!summary.hasQuota(now) && !summary.hasApprovals(now))) {
                listener.onComplicationData(current);
                return;
            }
            long staleAt = summary.validUntil(false);
            List<TimelineEntry> entries = new ArrayList<>(3);
            long cursor = now;
            long start = now - 1000;
            while (cursor < staleAt) {
                long next = summary.nextTransitionAfter(cursor);
                if (next <= cursor) {
                    break;
                }
                entries.add(entry(start, next, data(type, summary, cursor, false)));
                start = next;
                cursor = next;
            }
            listener.onComplicationDataTimeline(new ComplicationDataTimeline(data(type, summary, staleAt, false), entries));
        } catch (RemoteException ignored) {
            // The face stopped listening while the request was being fulfilled.
        }
    }

    private static TimelineEntry entry(long start, long end, ComplicationData data) {
        return new TimelineEntry(new TimeInterval(Instant.ofEpochMilli(start), Instant.ofEpochMilli(end)), data);
    }

    private ComplicationData data(ComplicationType type, WatchSummary summary, long now, boolean preview) {
        boolean quota = summary.hasQuota(now);
        boolean queue = summary.hasApprovals(now);
        boolean activeQueue = queue && summary.waiting > 0;
        int activePct = summary.activePercent(now);
        String amount = "";
        if (quota) {
            if (summary.activeKnown) {
                boolean hasS = summary.hasSession(now);
                boolean hasW = summary.hasWeekly(now);
                String prefix = summary.activeTitle.isEmpty() ? "" : summary.activeTitle + " · ";
                if (hasS && hasW) {
                    String longWindow = "Monthly".equalsIgnoreCase(summary.weeklyLabel) ? "mo" : "wk";
                    amount = prefix + summary.sessionPercent + "% ses · " + summary.weeklyPercent + "% " + longWindow;
                } else if (hasS) {
                    amount = prefix + summary.sessionPercent + "% " + summary.sessionLabel;
                } else if (hasW) {
                    amount = prefix + summary.weeklyPercent + "% " + summary.weeklyLabel;
                }
            } else {
                amount = summary.highestLabel.isEmpty() ? summary.usedPercent + "% used"
                        : summary.usedPercent + "% · " + summary.highestLabel;
            }
        }
        String waiting = queue ? (summary.waiting == 1 ? "1 waiting" : summary.waiting + " waiting") : "";
        String description;
        if (queue && quota) {
            description = activeQueue ? waiting + " · " + amount : amount + " · " + waiting;
        } else if (quota) {
            description = amount;
        } else if (queue) {
            description = waiting;
        } else {
            description = !summary.paired ? "Pair this watch" : "Status unavailable";
        }
        String checked = preview ? "" : summary.checkedLabel(this);
        ComplicationText accessible = text("T3 Code. " + description
                + (checked.isEmpty() ? "" : ". Last checked " + checked) + ". Tap to open.");
        PendingIntent tap = preview ? null : openApp();
        boolean showShortQuota = quota && !activeQueue && activePct >= 0;
        if (type == ComplicationType.SHORT_TEXT) {
            String label = activeQueue ? (summary.waiting > 99 ? "99+ req" : summary.waiting + " wait")
                    : showShortQuota ? activePct + "%" : queue ? "0 wait"
                    : !summary.paired ? "Pair" : "Stale";
            return new ShortTextComplicationData.Builder(text(label), accessible).setTitle(text("T3"))
                    .setTapAction(tap).build();
        }
        if (type == ComplicationType.LONG_TEXT) {
            String title = checked.isEmpty() ? "T3 Code" : "T3 · " + checked;
            return new LongTextComplicationData.Builder(text(description), accessible).setTitle(text(title))
                    .setTapAction(tap).build();
        }
        return null;
    }

    private PendingIntent openApp() {
        Intent launch = new Intent(this, MainActivity.class)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TOP | Intent.FLAG_ACTIVITY_SINGLE_TOP);
        return PendingIntent.getActivity(this, 0, launch, PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
    }

    private static ComplicationText text(String value) {
        return new PlainComplicationText.Builder(value).build();
    }
}
