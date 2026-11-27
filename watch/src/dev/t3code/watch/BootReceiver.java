package dev.t3code.watch;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

/** Restores background alert checks after watch reboot or app update. */
public final class BootReceiver extends BroadcastReceiver {
    @Override
    public void onReceive(Context context, Intent intent) {
        if (intent == null) {
            return;
        }
        String action = intent.getAction();
        if (!Intent.ACTION_BOOT_COMPLETED.equals(action)
                && !Intent.ACTION_MY_PACKAGE_REPLACED.equals(action)) {
            return;
        }
        boolean paired = new PairingStore(context).hasEnrollment();
        AlertScheduler.syncSchedule(context, paired);
        if (paired) {
            AlertScheduler.scheduleImmediate(context);
        }
    }
}
