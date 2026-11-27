package dev.t3code.watch;

import static androidx.wear.protolayout.ColorBuilders.argb;
import static androidx.wear.protolayout.DimensionBuilders.dp;
import static androidx.wear.protolayout.DimensionBuilders.expand;
import static androidx.wear.protolayout.DimensionBuilders.sp;
import static androidx.wear.protolayout.LayoutElementBuilders.FONT_WEIGHT_MEDIUM;
import static androidx.wear.protolayout.LayoutElementBuilders.HORIZONTAL_ALIGN_CENTER;
import static androidx.wear.protolayout.LayoutElementBuilders.TEXT_ALIGN_CENTER;
import static androidx.wear.protolayout.LayoutElementBuilders.VERTICAL_ALIGN_CENTER;

import androidx.concurrent.futures.CallbackToFutureAdapter;
import androidx.wear.protolayout.ActionBuilders.AndroidActivity;
import androidx.wear.protolayout.ActionBuilders.LaunchAction;
import androidx.wear.protolayout.LayoutElementBuilders.Box;
import androidx.wear.protolayout.LayoutElementBuilders.Column;
import androidx.wear.protolayout.LayoutElementBuilders.FontStyle;
import androidx.wear.protolayout.LayoutElementBuilders.Layout;
import androidx.wear.protolayout.LayoutElementBuilders.Row;
import androidx.wear.protolayout.LayoutElementBuilders.Spacer;
import androidx.wear.protolayout.LayoutElementBuilders.Text;
import androidx.wear.protolayout.ModifiersBuilders.Background;
import androidx.wear.protolayout.ModifiersBuilders.Clickable;
import androidx.wear.protolayout.ModifiersBuilders.Corner;
import androidx.wear.protolayout.ModifiersBuilders.Modifiers;
import androidx.wear.protolayout.ModifiersBuilders.Semantics;
import androidx.wear.protolayout.ResourceBuilders.Resources;
import androidx.wear.protolayout.TimelineBuilders.TimeInterval;
import androidx.wear.protolayout.TimelineBuilders.Timeline;
import androidx.wear.protolayout.TimelineBuilders.TimelineEntry;
import androidx.wear.tiles.RequestBuilders.ResourcesRequest;
import androidx.wear.tiles.RequestBuilders.TileRequest;
import androidx.wear.tiles.TileBuilders.Tile;
import androidx.wear.tiles.TileService;
import com.google.common.util.concurrent.ListenableFuture;
import java.util.concurrent.TimeUnit;

public final class StatusTileService extends TileService {
    private static final long REFRESH_MS = TimeUnit.MINUTES.toMillis(1);
    private static final String RESOURCES = "1";
    private static final int BACKGROUND = 0xff090e1b;
    private static final int INK = 0xfff1f5ff;
    private static final int MUTED = 0xffb8c5dc;
    private static final int CYAN = 0xff8cdfff;
    private static final int AMBER = 0xffffcf83;
    private static final int RED = 0xffffb1ad;

    @Override
    protected ListenableFuture<Tile> onTileRequest(TileRequest request) {
        return CallbackToFutureAdapter.getFuture(completer -> {
            WatchSummary.forSurface(this).whenComplete((result, error) -> {
                try {
                    completer.set(tile(error == null ? result : WatchSummary.cached(this)));
                } catch (RuntimeException renderError) {
                    completer.setException(renderError);
                }
            });
            return "T3 Code status tile";
        });
    }

    @Override
    protected ListenableFuture<Resources> onTileResourcesRequest(ResourcesRequest request) {
        return CallbackToFutureAdapter.getFuture(completer -> {
            completer.set(new Resources.Builder().setVersion(RESOURCES).build());
            return "T3 Code tile resources";
        });
    }

    private Tile tile(WatchSummary summary) {
        long now = System.currentTimeMillis();
        Timeline.Builder timeline = new Timeline.Builder();
        long staleAt = summary.validUntil(false);
        if ((summary.hasQuota(now) || summary.hasApprovals(now)) && staleAt > now) {
            long cursor = now;
            long start = now - 1000;
            while (cursor < staleAt) {
                long next = summary.nextTransitionAfter(cursor);
                if (next <= cursor) {
                    break;
                }
                timeline.addTimelineEntry(new TimelineEntry.Builder().setLayout(layout(summary, cursor))
                        .setValidity(new TimeInterval.Builder().setStartMillis(start).setEndMillis(next).build())
                        .build());
                start = next;
                cursor = next;
            }
            timeline.addTimelineEntry(new TimelineEntry.Builder().setLayout(layout(summary, staleAt))
                    .setValidity(new TimeInterval.Builder().setStartMillis(staleAt)
                            .setEndMillis(staleAt + TimeUnit.DAYS.toMillis(365)).build())
                    .build());
        } else {
            timeline.addTimelineEntry(new TimelineEntry.Builder().setLayout(layout(summary, now)).build());
        }
        return new Tile.Builder().setResourcesVersion(RESOURCES).setTileTimeline(timeline.build())
                .setFreshnessIntervalMillis(REFRESH_MS).build();
    }

    private Layout layout(WatchSummary summary, long now) {
        Column.Builder center = new Column.Builder().setWidth(dp(156))
                .setHorizontalAlignment(HORIZONTAL_ALIGN_CENTER);
        center.addContent(text("T3 Code", 16, INK))
                .addContent(gap(2));
        if (!summary.paired) {
            center.addContent(text("Pair this watch", 15, INK));
        } else if (summary.activeKnown) {
            if (!summary.activeTitle.isEmpty()) {
                center.addContent(text(summary.activeTitle, 11, CYAN))
                        .addContent(gap(4));
            }
            boolean hasSession = summary.hasSession(now);
            boolean hasWeekly = summary.hasWeekly(now);
            if (hasSession && hasWeekly) {
                Row.Builder row = new Row.Builder().setVerticalAlignment(VERTICAL_ALIGN_CENTER);
                row.addContent(metricColumn(summary.sessionPercent, summary.sessionLabel))
                        .addContent(horizontalGap(8))
                        .addContent(metricColumn(summary.weeklyPercent, summary.weeklyLabel));
                center.addContent(row.build());
            } else if (hasSession) {
                center.addContent(text(summary.sessionPercent + "%", 30, quotaColor(summary.sessionPercent)))
                        .addContent(text(summary.sessionLabel, 11, MUTED));
            } else if (hasWeekly) {
                center.addContent(text(summary.weeklyPercent + "%", 30, quotaColor(summary.weeklyPercent)))
                        .addContent(text(summary.weeklyLabel, 11, MUTED));
            } else {
                String label = summary.isRecent(now) ? "Limits unavailable" : "Status unavailable";
                center.addContent(text(label, 14, INK));
            }
        } else if (summary.hasQuota(now)) {
            int value = summary.usedPercent;
            String quotaLabel = summary.highestLabel.isEmpty() ? "Highest quota used" : summary.highestLabel;
            center.addContent(text(value + "%", 31, quotaColor(value)))
                    .addContent(text(quotaLabel, 11, MUTED));
        } else {
            String label = summary.isRecent(now) ? "Limits unavailable" : "Status unavailable";
            center.addContent(text(label, 15, INK));
        }
        if (summary.hasApprovals(now)) {
            int count = summary.waiting;
            String label = count == 1 ? "1 command waiting" : count + " commands waiting";
            center.addContent(gap(4)).addContent(text(label, 12, count == 0 ? MUTED : AMBER));
        } else if (summary.paired && summary.isRecent(now)) {
            center.addContent(gap(4)).addContent(text("Queue unavailable", 12, MUTED));
        }
        if (summary.checkedAt > 0) {
            String label = (summary.isRecent(now) ? "Checked " : "Last checked ") + summary.checkedLabel(this);
            center.addContent(gap(2)).addContent(text(label, 11, summary.isRecent(now) ? MUTED : AMBER));
        }
        center.addContent(gap(6)).addContent(openButton());
        Box root = new Box.Builder().setWidth(expand()).setHeight(expand())
                .setHorizontalAlignment(HORIZONTAL_ALIGN_CENTER).setVerticalAlignment(VERTICAL_ALIGN_CENTER)
                .setModifiers(new Modifiers.Builder().setBackground(new Background.Builder()
                        .setColor(argb(BACKGROUND)).build()).build())
                .addContent(center.build()).build();
        return new Layout.Builder().setRoot(root).build();
    }

    private Column metricColumn(int value, String label) {
        return new Column.Builder().setWidth(dp(74))
                .setHorizontalAlignment(HORIZONTAL_ALIGN_CENTER)
                .addContent(text(value + "%", 24, quotaColor(value)))
                .addContent(text(label, 11, MUTED))
                .build();
    }

    private static int quotaColor(int value) {
        return value >= 95 ? RED : value >= 80 ? AMBER : CYAN;
    }

    private Box openButton() {
        LaunchAction launch = new LaunchAction.Builder().setAndroidActivity(new AndroidActivity.Builder()
                .setPackageName(getPackageName()).setClassName(MainActivity.class.getName()).build()).build();
        return new Box.Builder().setWidth(dp(108)).setHeight(dp(48))
                .setHorizontalAlignment(HORIZONTAL_ALIGN_CENTER).setVerticalAlignment(VERTICAL_ALIGN_CENTER)
                .setModifiers(new Modifiers.Builder()
                        .setClickable(new Clickable.Builder().setId("open_t3").setOnClick(launch).build())
                        .setSemantics(new Semantics.Builder().setContentDescription("Open T3 Code").build())
                        .setBackground(new Background.Builder().setColor(argb(CYAN))
                                .setCorner(new Corner.Builder().setRadius(dp(24)).build()).build())
                        .build())
                .addContent(text("Open app", 13, BACKGROUND)).build();
    }

    private static Text text(String value, int size, int color) {
        return new Text.Builder().setText(value).setMaxLines(2).setMultilineAlignment(TEXT_ALIGN_CENTER)
                .setFontStyle(new FontStyle.Builder().setSize(sp(size)).setColor(argb(color))
                        .setWeight(FONT_WEIGHT_MEDIUM).build())
                .build();
    }

    private static Spacer gap(int size) {
        return new Spacer.Builder().setHeight(dp(size)).build();
    }

    private static Spacer horizontalGap(int size) {
        return new Spacer.Builder().setWidth(dp(size)).build();
    }
}
