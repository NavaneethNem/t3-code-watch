package dev.t3code.watch;

import android.app.job.JobInfo;
import android.app.job.JobScheduler;
import android.content.ComponentName;
import android.content.Context;
import android.util.Log;
import java.util.concurrent.TimeUnit;

/** Schedules periodic and boot-time background checks for local watch alerts. */
final class AlertScheduler {
    private static final String TAG = "T3Watch";
    private static final int JOB_PERIODIC_ID = 1001;
    private static final int JOB_IMMEDIATE_ID = 1002;
    private static final long PERIODIC_MS = TimeUnit.MINUTES.toMillis(15);

    private AlertScheduler() {}

    static void syncSchedule(Context context, boolean paired) {
        Context app = context.getApplicationContext();
        JobScheduler scheduler = app.getSystemService(JobScheduler.class);
        if (scheduler == null) {
            return;
        }
        if (!paired || !AlertPreferences.anyEnabled(app)) {
            scheduler.cancel(JOB_PERIODIC_ID);
            scheduler.cancel(JOB_IMMEDIATE_ID);
            return;
        }
        if (scheduler.getPendingJob(JOB_PERIODIC_ID) == null) {
            try {
                JobInfo periodic = new JobInfo.Builder(
                        JOB_PERIODIC_ID, new ComponentName(app, AlertSyncJobService.class))
                        .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
                        .setPeriodic(PERIODIC_MS)
                        .setPersisted(true)
                        .build();
                scheduler.schedule(periodic);
            } catch (RuntimeException error) {
                Log.w(TAG, "Unable to schedule background alert sync", error);
            }
        }
    }

    static void scheduleImmediate(Context context) {
        Context app = context.getApplicationContext();
        if (!new PairingStore(app).hasEnrollment() || !AlertPreferences.anyEnabled(app)) {
            return;
        }
        JobScheduler scheduler = app.getSystemService(JobScheduler.class);
        if (scheduler == null || scheduler.getPendingJob(JOB_IMMEDIATE_ID) != null) {
            return;
        }
        try {
            JobInfo immediate = new JobInfo.Builder(
                    JOB_IMMEDIATE_ID, new ComponentName(app, AlertSyncJobService.class))
                    .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
                    .setMinimumLatency(2_000L)
                    .setOverrideDeadline(60_000L)
                    .build();
            scheduler.schedule(immediate);
        } catch (RuntimeException error) {
            Log.w(TAG, "Unable to schedule immediate alert sync", error);
        }
    }
}
