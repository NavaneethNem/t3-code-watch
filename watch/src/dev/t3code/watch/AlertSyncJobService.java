package dev.t3code.watch;

import android.app.job.JobParameters;
import android.app.job.JobService;
import java.util.concurrent.CompletableFuture;

/** Periodic OS-scheduled background check so approvals and 90% usage alerts fire reliably. */
public final class AlertSyncJobService extends JobService {
    private volatile CompletableFuture<WatchSummary> inFlight;

    @Override
    public boolean onStartJob(JobParameters params) {
        if (!new PairingStore(this).hasEnrollment()
                || !AlertPreferences.anyEnabled(this)
                || !AlertNotifier.canNotify(this)) {
            return false;
        }
        CompletableFuture<WatchSummary> pending = WatchSummary.refreshBackground(this);
        inFlight = pending;
        pending.whenComplete((summary, error) -> {
            if (inFlight == pending) {
                inFlight = null;
            }
            jobFinished(params, false);
        });
        return true;
    }

    @Override
    public boolean onStopJob(JobParameters params) {
        CompletableFuture<WatchSummary> pending = inFlight;
        inFlight = null;
        return pending != null && !pending.isDone();
    }
}
