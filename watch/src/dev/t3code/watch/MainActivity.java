package dev.t3code.watch;

import android.Manifest;
import android.app.Activity;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.res.ColorStateList;
import android.graphics.Canvas;
import android.graphics.Paint;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.RippleDrawable;
import android.graphics.text.LineBreaker;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.provider.Settings;
import android.text.InputType;
import android.text.TextUtils;
import android.text.format.DateFormat;
import android.util.Base64;
import android.view.Gravity;
import android.view.InputDevice;
import android.view.MotionEvent;
import android.view.View;
import android.view.ViewConfiguration;
import android.view.WindowInsets;
import android.view.WindowInsetsController;
import android.view.inputmethod.InputMethodManager;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.window.OnBackInvokedDispatcher;
import java.io.FileNotFoundException;
import java.io.IOException;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.time.Instant;
import java.time.ZonedDateTime;
import java.time.format.DateTimeFormatter;
import java.util.Date;
import java.util.HashSet;
import java.util.Locale;
import java.util.Set;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import javax.net.ssl.SSLException;
import org.json.JSONArray;
import org.json.JSONObject;

public final class MainActivity extends Activity {
    private static final int BACKGROUND = 0xff090e1b;
    private static final int SURFACE = 0xff172139;
    private static final int INK = 0xfff1f5ff;
    private static final int MUTED = 0xffb8c5dc;
    private static final int CYAN = 0xff8cdfff;
    private static final int AMBER = 0xffffcf83;
    private static final int RED = 0xffffb1ad;
    private static final int USER_BUBBLE = 0xff1b3549;
    private static final long REFRESH_MS = 12_000;
    private static final int REQ_NOTIF_PERMISSION = 41;

    private enum Screen {
        START, PAIR, REPLACE_PAIRING, HOME, REQUESTS, REVIEW, CONFIRM, THREADS, THREAD, MESSAGES,
        PERMISSIONS, CONFIRM_PERMISSION, PROVIDERS, MODELS, THINKING, CONFIRM_MODEL, SETTINGS, ALERTS, FORGET
    }
    private final Handler ui = new Handler(Looper.getMainLooper());
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private final Runnable poll = () -> refresh(false);
    private final Runnable chatPoll = this::refreshMessages;
    private PairingStore store;
    private Screen screen = Screen.START;
    private ScrollView scroll;
    private BridgeClient client;
    private Enrollment enrollment;
    private Enrollment pending;
    private String pendingAssetDigest;
    private JSONObject state;
    private Request selected;
    private String pendingOpenApprovalId;
    private boolean pendingOpenLimits;
    private ThreadItem selectedThread;
    private Chat chat;
    private ProviderItem selectedProvider;
    private ModelItem selectedModel;
    private String pendingMode = "";
    private String pendingOptionValue = "";
    private String pendingOptionLabel = "";
    private EditText pairingInput;
    private String pairingText = "";
    private String connectionError = "";
    private String notice = "";
    private boolean started;
    private boolean destroyed;
    private boolean busy;
    private boolean refreshing;
    private boolean manualRefresh;
    private boolean confirmApproval;
    private long lastRefresh;
    private int homeScroll;
    private int requestScroll;
    private int threadScroll;

    @Override
    @SuppressWarnings("deprecation")
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        getWindow().setStatusBarColor(BACKGROUND);
        store = new PairingStore(this);
        handleLaunchIntent(getIntent(), false);
        render(0);
        View decor = getWindow().getDecorView();
        decor.post(() -> {
            WindowInsetsController insets = decor.getWindowInsetsController();
            if (insets != null) {
                insets.hide(WindowInsets.Type.statusBars());
                insets.setSystemBarsBehavior(WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE);
            }
        });
        if (Build.VERSION.SDK_INT >= 33) {
            getOnBackInvokedDispatcher().registerOnBackInvokedCallback(
                    OnBackInvokedDispatcher.PRIORITY_DEFAULT, this::goBack);
        }
        worker.execute(this::restorePairing);
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        handleLaunchIntent(intent, true);
    }

    @Override
    protected void onStart() {
        super.onStart();
        started = true;
        syncActiveReviewId();
        if (screen == Screen.ALERTS || screen == Screen.SETTINGS) {
            render(scroll != null ? scroll.getScrollY() : 0);
        }
        refresh(false);
        if (screen == Screen.MESSAGES) {
            refreshMessages();
        }
    }

    @Override
    protected void onStop() {
        started = false;
        syncActiveReviewId();
        ui.removeCallbacks(poll);
        ui.removeCallbacks(chatPoll);
        super.onStop();
    }

    @Override
    protected void onDestroy() {
        destroyed = true;
        AlertNotifier.setActiveReviewId(null);
        ui.removeCallbacksAndMessages(null);
        worker.shutdownNow();
        super.onDestroy();
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode == REQ_NOTIF_PERMISSION) {
            AlertScheduler.syncSchedule(this, enrollment != null);
            if (AlertNotifier.canNotify(this) && state != null) {
                AlertNotifier.onState(this, state);
            }
            if (screen == Screen.ALERTS || screen == Screen.SETTINGS) {
                render(scroll != null ? scroll.getScrollY() : 0);
            }
        }
    }

    @Override
    @SuppressWarnings("deprecation")
    public void onBackPressed() {
        goBack();
    }

    private void goBack() {
        if (busy) {
            return;
        }
        pendingOpenApprovalId = null;
        pendingOpenLimits = false;
        switch (screen) {
            case REPLACE_PAIRING:
                keepPairing();
                break;
            case CONFIRM_PERMISSION:
                navigate(Screen.PERMISSIONS);
                break;
            case CONFIRM_MODEL:
                navigate(selectedModel != null && !selectedModel.values.isEmpty() ? Screen.THINKING : Screen.MODELS);
                break;
            case THINKING:
                navigate(Screen.MODELS);
                break;
            case MODELS:
                navigate(Screen.PROVIDERS);
                break;
            case PROVIDERS:
            case PERMISSIONS:
            case MESSAGES:
                navigate(Screen.THREAD);
                break;
            case THREAD:
                navigate(visibleThreadCount() > 1 ? Screen.THREADS : Screen.HOME);
                break;
            case CONFIRM:
                navigate(Screen.REVIEW);
                break;
            case REVIEW:
                navigate(Screen.REQUESTS);
                break;
            case REQUESTS:
            case THREADS:
            case SETTINGS:
                navigate(Screen.HOME);
                break;
            case ALERTS:
            case FORGET:
                navigate(Screen.SETTINGS);
                break;
            default:
                finish();
        }
    }

    private void restorePairing() {
        try {
            Enrollment saved = store.load();
            PairingStore.Offer bundled = null;
            try {
                bundled = readBundledPairing();
            } catch (IOException | IllegalArgumentException invalidAsset) {
                if (saved == null) {
                    throw invalidAsset;
                }
            }
            if (saved != null && saved.bootstrap == null) {
                BridgeClient restored = new BridgeClient(saved);
                PairingStore.Offer offer = relayReplacement(saved, bundled);
                onUi(() -> {
                    enrollment = saved;
                    client = restored;
                    if (offer != null) {
                        pending = offer.enrollment;
                        pendingAssetDigest = offer.digest;
                        navigate(Screen.REPLACE_PAIRING);
                    } else {
                        resumePaired();
                    }
                });
                return;
            }
            Enrollment restored = bundled == null ? saved : bundled.enrollment;
            String restoredDigest = bundled == null ? null : bundled.digest;
            onUi(() -> {
                navigate(Screen.PAIR);
                if (restored != null) {
                    connect(restored, restoredDigest);
                }
            });
        } catch (Exception error) {
            onUi(() -> {
                connectionError = "Pair this watch again with a fresh pairing code.";
                navigate(Screen.PAIR);
            });
        }
    }

    private PairingStore.Offer readBundledPairing() throws Exception {
        try (InputStream asset = getAssets().open("enrollment.txt")) {
            String code = BridgeClient.readText(asset, 4096).trim();
            MessageDigest sha = MessageDigest.getInstance("SHA-256");
            String digest = Base64.encodeToString(
                    sha.digest(code.getBytes(StandardCharsets.UTF_8)), Base64.NO_WRAP);
            return store.hasImportedAsset(digest) ? null
                    : new PairingStore.Offer(Enrollment.fromPairingCode(code), digest);
        } catch (FileNotFoundException ignored) {
            return null;
        }
    }

    private PairingStore.Offer relayReplacement(Enrollment saved, PairingStore.Offer bundled) {
        if (saved.relayKey != null) {
            return null;
        }
        PairingStore.Offer staged = null;
        try {
            staged = store.loadReplacement();
        } catch (Exception ignored) {
            // A broken pending entry must not prevent using the current pairing.
        }
        PairingStore.Offer offer = bundled == null
                || (staged != null && staged.digest.equals(bundled.digest)) ? staged : bundled;
        if (offer != null && offer.enrollment.relayKey != null && !saved.endpoint.equals(offer.enrollment.endpoint)) {
            return offer;
        }
        return null;
    }

    private void resumePaired() {
        AlertScheduler.syncSchedule(this, true);
        ensureNotificationPermission();
        applyPendingLaunch();
        refresh(false);
    }

    private void keepPairing() {
        busy = true;
        render(0);
        String digest = pendingAssetDigest;
        worker.execute(() -> {
            try {
                store.dismissReplacement(digest);
                onUi(() -> {
                    busy = false;
                    pending = null;
                    pendingAssetDigest = null;
                    connectionError = "";
                    resumePaired();
                });
            } catch (IOException error) {
                onUi(() -> {
                    busy = false;
                    connectionError = "Couldn’t save this choice. Try again.";
                    render(0);
                });
            }
        });
    }

    private void pairFromInput() {
        pairingText = pairingInput.getText().toString();
        try {
            Enrollment requested = Enrollment.fromPairingCode(pairingText);
            InputMethodManager keyboard = getSystemService(InputMethodManager.class);
            if (keyboard != null) {
                keyboard.hideSoftInputFromWindow(pairingInput.getWindowToken(), 0);
            }
            connect(requested, null);
        } catch (IllegalArgumentException error) {
            connectionError = error.getMessage();
            render(scroll.getScrollY());
        }
    }

    private void connect(Enrollment requested, String assetDigest) {
        if (busy) {
            return;
        }
        boolean replacing = screen == Screen.REPLACE_PAIRING;
        busy = true;
        connectionError = "";
        pending = requested;
        pendingAssetDigest = assetDigest;
        render(0);
        worker.execute(() -> {
            try {
                BridgeClient candidate = new BridgeClient(requested);
                if (requested.bootstrap != null) {
                    if (replacing) {
                        store.stageReplacement(requested, assetDigest);
                    } else {
                        store.save(requested, assetDigest);
                    }
                    try {
                        candidate.exchangeBootstrap();
                    } catch (BridgeClient.HttpError error) {
                        if (!replacing || error.status != 401) {
                            throw error;
                        }
                        // The bridge may have accepted this staged token before the code expired.
                        candidate.state();
                    }
                } else {
                    candidate.state();
                }
                Enrollment paired = candidate.verifiedEnrollment().complete();
                BridgeClient connected = new BridgeClient(paired);
                store.save(paired, assetDigest);
                WatchSummary.clear(this);
                if (replacing) {
                    AlertNotifier.disableApprovals(this);
                    AlertNotifier.disableUsageAlerts(this);
                }
                onUi(() -> {
                    busy = false;
                    pending = null;
                    pendingAssetDigest = null;
                    pairingText = "";
                    if (replacing) {
                        clearConnectionView();
                    }
                    enrollment = paired;
                    client = connected;
                    resumePaired();
                });
            } catch (Exception error) {
                onUi(() -> {
                    busy = false;
                    connectionError = messageFor(error, true);
                    render(0);
                });
            }
        });
    }

    private void disconnect() {
        busy = true;
        render(0);
        ui.removeCallbacks(poll);
        worker.execute(() -> {
            try {
                store.forget();
                WatchSummary.clear(this);
                AlertScheduler.syncSchedule(this, false);
                AlertNotifier.clear(this);
                onUi(() -> {
                    busy = false;
                    client = null;
                    enrollment = null;
                    pending = null;
                    pendingAssetDigest = null;
                    pairingText = "";
                    clearConnectionView();
                    navigate(Screen.PAIR);
                });
            } catch (Exception error) {
                onUi(() -> {
                    busy = false;
                    connectionError = "Couldn’t remove the saved pairing. Try again.";
                    render(0);
                });
            }
        });
    }

    private void clearConnectionView() {
        state = null;
        selected = null;
        pendingOpenApprovalId = null;
        pendingOpenLimits = false;
        selectedThread = null;
        chat = null;
        selectedProvider = null;
        selectedModel = null;
        pendingMode = "";
        pendingOptionValue = "";
        pendingOptionLabel = "";
        connectionError = "";
        notice = "";
        homeScroll = 0;
        requestScroll = 0;
        threadScroll = 0;
    }

    private void refresh(boolean manual) {
        if (!started || client == null || refreshing || busy || screen == Screen.REPLACE_PAIRING) {
            return;
        }
        ui.removeCallbacks(poll);
        refreshing = true;
        manualRefresh = manual;
        if (manual && scroll != null) {
            notice = "";
            render(scroll.getScrollY());
        }
        BridgeClient active = client;
        worker.execute(() -> {
            try {
                JSONObject snapshot = active.state();
                BridgeClient upgraded = active.migrateLanPin(store);
                onUi(() -> finishRefresh(active, upgraded, snapshot, ""));
            } catch (Exception error) {
                onUi(() -> finishRefresh(active, active, null, messageFor(error, false)));
            }
        });
    }

    private void finishRefresh(BridgeClient active, BridgeClient upgraded, JSONObject snapshot, String error) {
        boolean manual = manualRefresh;
        manualRefresh = false;
        if (client != active) {
            refreshing = false;
            return;
        }
        refreshing = false;
        if (upgraded != null && upgraded != active) {
            client = upgraded;
            enrollment = upgraded.enrollment;
        }
        boolean wasConnected = fresh();
        boolean requestsChanged = !comparable(state, "approvals").equals(comparable(snapshot, "approvals"))
                || !comparable(state, "approvals_error").equals(comparable(snapshot, "approvals_error"));
        boolean threadsChanged = !comparable(state, "threads").equals(comparable(snapshot, "threads"))
                || !comparable(state, "threads_error").equals(comparable(snapshot, "threads_error"))
                || !comparable(state, "catalog").equals(comparable(snapshot, "catalog"));
        boolean limitsChanged = !comparable(state, "usage").equals(comparable(snapshot, "usage"))
                || !comparable(state, "usage_error").equals(comparable(snapshot, "usage_error"));
        boolean connectionChanged = !connectionError.equals(error);
        connectionError = error;
        if (snapshot != null) {
            state = snapshot;
            lastRefresh = SystemClock.elapsedRealtime();
            WatchSummary.record(this, snapshot);
            syncSelectedThread();
        }
        if (!busy && snapshot != null && pendingOpenApprovalId != null && requestsAvailable()) {
            Request target = findApproval(pendingOpenApprovalId);
            pendingOpenApprovalId = null;
            if (target != null) {
                notice = "";
                selected = target;
                AlertNotifier.markApprovalViewed(this, target.id);
                navigate(Screen.REVIEW);
            } else {
                selected = null;
                notice = "That request is no longer waiting.";
                navigate(Screen.REQUESTS);
            }
            schedulePoll();
            return;
        }
        if (!busy && (screen == Screen.REVIEW || screen == Screen.CONFIRM)
                && snapshot != null && requestsAvailable() && !selectionCurrent()) {
            notice = "That request is no longer waiting.";
            navigate(Screen.REQUESTS);
        } else if (!busy && isThreadSubscreen(screen)
                && snapshot != null && threadsAvailable() && !threadSelectionCurrent()) {
            notice = "That thread is no longer active.";
            navigate(Screen.THREADS);
        } else if (!busy && screen != Screen.MESSAGES && (manual || requestsChanged
                || ((screen == Screen.HOME || screen == Screen.THREADS || isThreadSubscreen(screen)) && threadsChanged)
                || (screen == Screen.HOME && limitsChanged)
                || connectionChanged || wasConnected != fresh())) {
            render(scroll.getScrollY());
        }
        schedulePoll();
    }

    private void openMessages() {
        chat = new Chat(selectedThread);
        navigate(Screen.MESSAGES);
        refreshMessages();
    }

    private void refreshMessages() {
        Chat requested = chat;
        BridgeClient active = client;
        if (!started || requested == null || active == null || requested.loading || requested.readOnly) {
            return;
        }
        ui.removeCallbacks(chatPoll);
        requested.loading = true;
        worker.execute(() -> {
            try {
                JSONObject snapshot = active.messages(requested.thread.id);
                onUi(() -> finishMessages(requested, snapshot, "", false));
            } catch (BridgeClient.HttpError error) {
                boolean readOnly = "chat_pairing_required".equals(error.code);
                String message = readOnly ? "Messages require a standard pairing." : commonHttpMessage(error, false);
                if (message == null) {
                    message = error.status == 404 ? "Chat unavailable for this thread."
                            : "Can’t refresh messages.";
                }
                String detail = message;
                boolean clear = error.status == 401 || error.status == 403 || error.status == 404;
                onUi(() -> {
                    requested.readOnly = readOnly;
                    finishMessages(requested, null, detail, clear);
                });
            } catch (Exception error) {
                onUi(() -> finishMessages(requested, null, "Can’t refresh messages.", false));
            }
        });
    }

    private void finishMessages(Chat requested, JSONObject snapshot, String error, boolean clear) {
        if (chat != requested || screen != Screen.MESSAGES) {
            return;
        }
        requested.loading = false;
        JSONObject next = snapshot != null || clear ? snapshot : requested.snapshot;
        if (!comparable(next, "messages").equals(comparable(requested.snapshot, "messages"))
                || !comparable(next, "has_older").equals(comparable(requested.snapshot, "has_older"))
                || !error.equals(requested.error)) {
            boolean follow = requested.snapshot == null || !scroll.canScrollVertically(1);
            requested.snapshot = next;
            requested.error = error;
            render(follow ? -1 : scroll.getScrollY());
        }
        if (started && !requested.readOnly) {
            ui.postDelayed(chatPoll, REFRESH_MS);
        }
    }

    private static boolean isThreadSubscreen(Screen current) {
        return current == Screen.THREAD || current == Screen.PERMISSIONS || current == Screen.CONFIRM_PERMISSION
                || current == Screen.PROVIDERS || current == Screen.MODELS
                || current == Screen.THINKING || current == Screen.CONFIRM_MODEL;
    }

    private void schedulePoll() {
        ui.removeCallbacks(poll);
        if (started && client != null) {
            ui.postDelayed(poll, REFRESH_MS);
        }
    }

    private void decide() {
        if (busy || !requestsAvailable() || !selectionCurrent()
                || (confirmApproval ? !selected.canApprove : !selected.canDeny)) {
            notice = "Refresh the request before sending a decision.";
            render(scroll.getScrollY());
            return;
        }
        busy = true;
        ui.removeCallbacks(poll);
        render(scroll.getScrollY());
        BridgeClient active = client;
        Request request = selected;
        boolean approve = confirmApproval;
        worker.execute(() -> {
            try {
                active.decide(request.id, approve);
                onUi(() -> finishDecision(request, approve ? "Command approved once." : "Command denied.", true));
            } catch (BridgeClient.HttpError error) {
                boolean remove = error.status == 409 && ("approval_stale".equals(error.code)
                        || "approval_unsupported".equals(error.code) || error.code.isEmpty());
                String message = commonHttpMessage(error, false);
                if (message == null) {
                    if (remove) {
                        message = "approval_unsupported".equals(error.code)
                                ? "That decision is unavailable for this request."
                                : "That request is no longer waiting.";
                    } else {
                        message = "Couldn’t send the decision. Refresh to check the request.";
                    }
                }
                String finalMessage = message;
                onUi(() -> finishDecision(request, finalMessage, remove));
            } catch (Exception error) {
                onUi(() -> finishDecision(request,
                        "Decision status is unknown. Refresh to check the request.", false));
            }
        });
    }

    private void finishDecision(Request request, String message, boolean remove) {
        busy = false;
        if (remove && state != null) {
            AlertNotifier.markApprovalViewed(this, request.id);
            JSONArray queue = state.optJSONArray("approvals");
            if (queue != null) {
                for (int i = queue.length() - 1; i >= 0; i--) {
                    JSONObject item = queue.optJSONObject(i);
                    if (item != null && request.id.equals(string(item, "id"))) {
                        queue.remove(i);
                    }
                }
            }
        } else {
            lastRefresh = -REFRESH_MS * 4;
        }
        selected = null;
        notice = message;
        navigate(Screen.REQUESTS);
        refresh(false);
        schedulePoll();
    }

    private boolean fresh() {
        return state != null && connectionError.isEmpty()
                && SystemClock.elapsedRealtime() - lastRefresh < REFRESH_MS * 3;
    }

    private boolean requestsAvailable() {
        return fresh() && string(state, "approvals_error").isEmpty();
    }

    private boolean threadsAvailable() {
        return fresh() && string(state, "threads_error").isEmpty();
    }

    private int visibleThreadCount() {
        JSONArray threads = state == null ? null : state.optJSONArray("threads");
        if (!threadsAvailable() || threads == null) {
            return 0;
        }
        int count = 0;
        for (int i = 0; i < threads.length(); i++) {
            if (ThreadItem.from(threads.optJSONObject(i)) != null) {
                count++;
            }
        }
        return count;
    }

    private ThreadItem singleVisibleThread() {
        JSONArray threads = state == null ? null : state.optJSONArray("threads");
        if (!threadsAvailable() || threads == null) {
            return null;
        }
        ThreadItem found = null;
        for (int i = 0; i < threads.length(); i++) {
            ThreadItem item = ThreadItem.from(threads.optJSONObject(i));
            if (item != null) {
                if (found != null) {
                    return null;
                }
                found = item;
            }
        }
        return found;
    }

    private void syncSelectedThread() {
        if (selectedThread == null || state == null) {
            return;
        }
        JSONArray threads = state.optJSONArray("threads");
        if (threads == null) {
            return;
        }
        for (int i = 0; i < threads.length(); i++) {
            ThreadItem item = ThreadItem.from(threads.optJSONObject(i));
            if (item != null && selectedThread.id.equals(item.id)) {
                selectedThread = item;
                return;
            }
        }
    }

    private boolean threadSelectionCurrent() {
        if (selectedThread == null) {
            return false;
        }
        JSONArray threads = state == null ? null : state.optJSONArray("threads");
        if (threads != null) {
            for (int i = 0; i < threads.length(); i++) {
                ThreadItem item = ThreadItem.from(threads.optJSONObject(i));
                if (item != null && selectedThread.id.equals(item.id)) {
                    return true;
                }
            }
        }
        return false;
    }

    private void applyPermissions() {
        if (busy || !threadsAvailable() || !threadSelectionCurrent() || pendingMode.isEmpty()) {
            notice = "Refresh threads before updating permissions.";
            render(scroll.getScrollY());
            return;
        }
        busy = true;
        ui.removeCallbacks(poll);
        render(scroll.getScrollY());
        BridgeClient active = client;
        ThreadItem thread = selectedThread;
        String targetMode = pendingMode;
        worker.execute(() -> {
            try {
                active.setPermissions(thread.id, targetMode);
                onUi(() -> finishPermissions(thread, targetMode, "Permissions set to " + modeLabel(targetMode) + ".", true));
            } catch (BridgeClient.HttpError error) {
                String message = commonHttpMessage(error, false);
                if (message == null) {
                    message = error.status == 409 ? "That thread is no longer active."
                            : "Couldn’t update permissions. Refresh to check the thread.";
                }
                String finalMessage = message;
                onUi(() -> finishPermissions(thread, targetMode, finalMessage, false));
            } catch (Exception error) {
                onUi(() -> finishPermissions(thread, targetMode,
                        "Permission status is unknown. Refresh to check the thread.", false));
            }
        });
    }

    private void finishPermissions(ThreadItem thread, String targetMode, String message, boolean updated) {
        busy = false;
        pendingMode = "";
        if (updated && state != null) {
            JSONArray threads = state.optJSONArray("threads");
            if (threads != null) {
                for (int i = 0; i < threads.length(); i++) {
                    JSONObject item = threads.optJSONObject(i);
                    if (item != null && thread.id.equals(string(item, "id"))) {
                        try {
                            item.put("runtime_mode", targetMode);
                        } catch (Exception ignored) {
                            // Server refresh immediately follows.
                        }
                    }
                }
            }
            syncSelectedThread();
        } else {
            lastRefresh = -REFRESH_MS * 4;
        }
        notice = message;
        navigate(Screen.PERMISSIONS);
        refresh(false);
        schedulePoll();
    }

    private void applyModel() {
        if (busy || !threadsAvailable() || !threadSelectionCurrent()
                || selectedProvider == null || selectedModel == null) {
            notice = "Refresh threads before switching models.";
            render(scroll.getScrollY());
            return;
        }
        busy = true;
        ui.removeCallbacks(poll);
        render(scroll.getScrollY());
        BridgeClient active = client;
        ThreadItem thread = selectedThread;
        ProviderItem provider = selectedProvider;
        ModelItem model = selectedModel;
        String optionId = model.optionId;
        String optionValue = pendingOptionValue;
        String optionLabel = pendingOptionLabel;
        worker.execute(() -> {
            try {
                active.setModel(thread.id, provider.id, model.id, optionId, optionValue);
                String desc = model.name + (optionLabel.isEmpty() ? "" : " (" + optionLabel + ")");
                onUi(() -> finishModel(thread, provider, model, optionValue, optionLabel,
                        "Model set to " + desc + ".", true));
            } catch (BridgeClient.HttpError error) {
                String message = commonHttpMessage(error, false);
                if (message == null) {
                    message = error.status == 409 ? "That thread is no longer active."
                            : error.status == 400 ? "That model or thinking level is unavailable."
                            : "Couldn’t switch models. Refresh to check the thread.";
                }
                String finalMessage = message;
                onUi(() -> finishModel(thread, provider, model, optionValue, optionLabel, finalMessage, false));
            } catch (Exception error) {
                onUi(() -> finishModel(thread, provider, model, optionValue, optionLabel,
                        "Model update status is unknown. Refresh to check the thread.", false));
            }
        });
    }

    private void finishModel(ThreadItem thread, ProviderItem provider, ModelItem model,
            String optionValue, String optionLabel, String message, boolean updated) {
        busy = false;
        pendingOptionValue = "";
        pendingOptionLabel = "";
        if (updated && state != null) {
            JSONArray threads = state.optJSONArray("threads");
            if (threads != null) {
                for (int i = 0; i < threads.length(); i++) {
                    JSONObject item = threads.optJSONObject(i);
                    if (item != null && thread.id.equals(string(item, "id"))) {
                        try {
                            item.put("provider_id", provider.id);
                            item.put("provider_name", provider.name);
                            item.put("model", model.id);
                            item.put("model_name", model.name);
                            if (!model.optionId.isEmpty() && !optionValue.isEmpty()) {
                                item.put("option_id", model.optionId);
                                item.put("option_value", optionValue);
                                item.put("thinking_label", optionLabel);
                            } else {
                                item.remove("option_id");
                                item.remove("option_value");
                                item.remove("thinking_label");
                            }
                        } catch (Exception ignored) {
                            // Server refresh immediately follows.
                        }
                    }
                }
            }
            syncSelectedThread();
        } else {
            lastRefresh = -REFRESH_MS * 4;
        }
        notice = message;
        navigate(Screen.THREAD);
        refresh(false);
        schedulePoll();
    }

    private void handleLaunchIntent(Intent intent, boolean warm) {
        if (intent == null) {
            return;
        }
        String action = intent.getAction();
        if (AlertNotifier.ACTION_REVIEW_APPROVAL.equals(action)) {
            String id = intent.getStringExtra(AlertNotifier.EXTRA_APPROVAL_ID);
            if (id != null && !id.isEmpty()) {
                pendingOpenLimits = false;
                pendingOpenApprovalId = id;
                if (warm && client != null && !busy && screen != Screen.REPLACE_PAIRING) {
                    applyPendingLaunch();
                    if (started && !refreshing) {
                        refresh(false);
                    }
                }
            }
        } else if (AlertNotifier.ACTION_OPEN_LIMITS.equals(action)) {
            pendingOpenApprovalId = null;
            pendingOpenLimits = true;
            if (warm && client != null && !busy && screen != Screen.REPLACE_PAIRING) {
                applyPendingLaunch();
                if (started && !refreshing) {
                    refresh(false);
                }
            }
        }
    }

    private void applyPendingLaunch() {
        if (pendingOpenApprovalId != null) {
            Request cached = requestsAvailable() ? findApproval(pendingOpenApprovalId) : null;
            if (cached != null) {
                notice = "";
                selected = cached;
                AlertNotifier.markApprovalViewed(this, cached.id);
                navigate(Screen.REVIEW);
                return;
            }
            notice = "";
            selected = null;
            navigate(Screen.REQUESTS);
            return;
        }
        if (pendingOpenLimits) {
            pendingOpenLimits = false;
            notice = "";
            homeScroll = 0;
            navigate(Screen.HOME);
            return;
        }
        navigate(Screen.HOME);
    }

    private Request findApproval(String id) {
        if (id == null || id.isEmpty() || state == null) {
            return null;
        }
        JSONArray queue = state.optJSONArray("approvals");
        if (queue == null) {
            return null;
        }
        for (int i = 0; i < queue.length(); i++) {
            Request item = Request.from(queue.optJSONObject(i));
            if (item != null && id.equals(item.id)) {
                return item;
            }
        }
        return null;
    }

    private void syncActiveReviewId() {
        boolean viewing = started && (screen == Screen.REVIEW || screen == Screen.CONFIRM) && selected != null;
        AlertNotifier.setActiveReviewId(viewing ? selected.id : null);
    }

    private void ensureNotificationPermission() {
        if (Build.VERSION.SDK_INT < 33 || AlertNotifier.canNotify(this) || AlertPreferences.permissionAsked(this)) {
            return;
        }
        AlertPreferences.markPermissionAsked(this);
        requestPermissions(new String[] { Manifest.permission.POST_NOTIFICATIONS }, REQ_NOTIF_PERMISSION);
    }

    private void requestOrOpenNotificationSettings() {
        if (Build.VERSION.SDK_INT >= 33
                && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            if (!AlertPreferences.permissionAsked(this)
                    || shouldShowRequestPermissionRationale(Manifest.permission.POST_NOTIFICATIONS)) {
                AlertPreferences.markPermissionAsked(this);
                requestPermissions(new String[] { Manifest.permission.POST_NOTIFICATIONS }, REQ_NOTIF_PERMISSION);
                return;
            }
        }
        Intent intent = new Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS)
                .putExtra(Settings.EXTRA_APP_PACKAGE, getPackageName());
        try {
            startActivity(intent);
        } catch (RuntimeException ignored) {
            // Notification settings unavailable on this device image.
        }
    }

    private boolean selectionCurrent() {
        if (selected == null) {
            return false;
        }
        JSONArray queue = state == null ? null : state.optJSONArray("approvals");
        if (queue != null) {
            for (int i = 0; i < queue.length(); i++) {
                Request current = Request.from(queue.optJSONObject(i));
                if (current != null && selected.sameCommand(current)) {
                    return true;
                }
            }
        }
        return false;
    }

    private void navigate(Screen next) {
        boolean leavingChat = screen == Screen.MESSAGES && next != Screen.MESSAGES;
        if (leavingChat) {
            chat = null;
            ui.removeCallbacks(chatPoll);
        }
        if (screen == Screen.HOME && scroll != null) {
            homeScroll = scroll.getScrollY();
        }
        if (screen == Screen.REQUESTS && scroll != null) {
            requestScroll = scroll.getScrollY();
        }
        if (screen == Screen.THREADS && scroll != null) {
            threadScroll = scroll.getScrollY();
        }
        screen = next;
        int y = next == Screen.HOME ? homeScroll : next == Screen.REQUESTS ? requestScroll
                : next == Screen.THREADS ? threadScroll : 0;
        render(y);
    }

    private void render(int scrollY) {
        syncActiveReviewId();
        scroll = new ScrollView(this);
        scroll.setBackgroundColor(BACKGROUND);
        scroll.setVerticalScrollBarEnabled(false);
        scroll.setFocusable(true);
        scroll.setOnGenericMotionListener((view, event) -> {
            if (event.getAction() != MotionEvent.ACTION_SCROLL
                    || !event.isFromSource(InputDevice.SOURCE_ROTARY_ENCODER)) {
                return false;
            }
            float factor = ViewConfiguration.get(this).getScaledVerticalScrollFactor();
            scroll.smoothScrollBy(0, Math.round(-event.getAxisValue(MotionEvent.AXIS_SCROLL) * factor));
            return true;
        });
        LinearLayout panel = new LinearLayout(this);
        panel.setOrientation(LinearLayout.VERTICAL);
        boolean round = getResources().getConfiguration().isScreenRound();
        if (screen == Screen.PAIR) {
            panel.setPadding(dp(round ? 28 : 20), dp(round ? 26 : 20), dp(round ? 28 : 20), dp(round ? 28 : 24));
        } else if (screen == Screen.MESSAGES) {
            panel.setPadding(dp(round ? 30 : 18), dp(4), dp(round ? 30 : 18), dp(round ? 30 : 12));
        } else {
            panel.setPadding(dp(round ? 30 : 20), dp(round ? 36 : 24), dp(round ? 30 : 20), dp(round ? 46 : 28));
        }
        scroll.addView(panel);
        pairingInput = null;
        switch (screen) {
            case START:
                heading(panel, "T3 Code");
                center(panel, "Opening…", 13, MUTED);
                break;
            case PAIR:
                showPairing(panel);
                break;
            case REPLACE_PAIRING:
                showReplacePairing(panel);
                break;
            case HOME:
                showHome(panel);
                break;
            case REQUESTS:
                showRequests(panel);
                break;
            case REVIEW:
            case CONFIRM:
                showReview(panel);
                break;
            case THREADS:
                showThreads(panel);
                break;
            case THREAD:
                showThread(panel);
                break;
            case MESSAGES:
                showMessages(panel);
                break;
            case PERMISSIONS:
                showPermissions(panel);
                break;
            case CONFIRM_PERMISSION:
                showConfirmPermission(panel);
                break;
            case PROVIDERS:
                showProviders(panel);
                break;
            case MODELS:
                showModels(panel);
                break;
            case THINKING:
                showThinking(panel);
                break;
            case CONFIRM_MODEL:
                showConfirmModel(panel);
                break;
            case SETTINGS:
                showSettings(panel);
                break;
            case ALERTS:
                showAlerts(panel);
                break;
            case FORGET:
                showForget(panel);
                break;
        }
        if (screen == Screen.MESSAGES) {
            LinearLayout conversation = new LinearLayout(this);
            conversation.setOrientation(LinearLayout.VERTICAL);
            conversation.setBackgroundColor(BACKGROUND);
            conversation.setPadding(0, dp(round ? 15 : 4), 0, 0);
            String title = threadTitle(chat.thread);
            Button back = button(conversation, "‹  " + title, BACKGROUND, INK, this::goBack);
            back.setSingleLine(true);
            back.setEllipsize(TextUtils.TruncateAt.END);
            back.setContentDescription("Back to thread. " + title);
            LinearLayout.LayoutParams header = (LinearLayout.LayoutParams) back.getLayoutParams();
            header.setMargins(dp(round ? 24 : 12), 0, dp(round ? 24 : 12), 0);
            conversation.addView(scroll, new LinearLayout.LayoutParams(-1, 0, 1));
            setContentView(conversation);
        } else {
            setContentView(scroll);
        }
        if (screen != Screen.PAIR) {
            scroll.requestFocus();
        } else {
            panel.setFocusableInTouchMode(true);
            panel.requestFocus();
        }
        ScrollView rendered = scroll;
        if (scrollY < 0) {
            rendered.post(() -> rendered.scrollTo(0, panel.getHeight()));
        } else if (scrollY > 0) {
            rendered.post(() -> rendered.scrollTo(0, scrollY));
        }
    }

    private void showPairing(LinearLayout panel) {
        heading(panel, "T3 Code");
        center(panel, "Pair this watch", 14, CYAN);
        gap(panel, 4);
        if (busy) {
            center(panel, "Connecting securely…", 13, MUTED);
            return;
        }
        if (!connectionError.isEmpty()) {
            center(panel, connectionError, 12, AMBER);
            gap(panel, 4);
        }
        if (pending != null) {
            button(panel, "Retry pairing", CYAN, BACKGROUND, () -> connect(pending, pendingAssetDigest));
            button(panel, "Use another code", SURFACE, INK, this::disconnect);
            return;
        }
        center(panel, "Paste pairing code from computer.", 12, MUTED);
        pairingInput = new EditText(this);
        pairingInput.setSingleLine(true);
        pairingInput.setSaveEnabled(false);
        pairingInput.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD
                | InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS);
        pairingInput.setTextColor(INK);
        pairingInput.setHintTextColor(MUTED);
        pairingInput.setTextSize(13);
        pairingInput.setHint("Pairing code");
        pairingInput.setText(pairingText);
        pairingInput.setSelectAllOnFocus(true);
        pairingInput.setContentDescription("Pairing code");
        pairingInput.setMinHeight(dp(44));
        panel.addView(pairingInput, new LinearLayout.LayoutParams(-1, -2));
        button(panel, "Connect watch", CYAN, BACKGROUND, this::pairFromInput);
    }

    private void showReplacePairing(LinearLayout panel) {
        heading(panel, "Switch to relay?");
        if (busy) {
            center(panel, "Updating pairing…", 13, MUTED);
            return;
        }
        center(panel, pending.endpoint.getAuthority(), 12, MUTED);
        center(panel, "Use T3 Code away from home.", 13, MUTED);
        if (!connectionError.isEmpty()) {
            center(panel, connectionError, 12, AMBER);
        }
        button(panel, connectionError.isEmpty() ? "Switch to relay" : "Retry relay",
                CYAN, BACKGROUND, () -> connect(pending, pendingAssetDigest));
        button(panel, "Keep current pairing", SURFACE, INK, this::keepPairing);
    }

    private void showHome(LinearLayout panel) {
        heading(panel, "T3 Code");
        String connection = fresh() ? "● Connected" : connectionError.isEmpty() ? "Checking connection…" : "● Offline";
        center(panel, connection, 12, fresh() ? CYAN : MUTED);
        gap(panel, 7);
        JSONArray requests = state == null ? null : state.optJSONArray("approvals");
        int count = 0;
        if (requestsAvailable() && requests != null) {
            for (int i = 0; i < requests.length(); i++) {
                if (Request.from(requests.optJSONObject(i)) != null) {
                    count++;
                }
            }
        }
        String approvals = count == 0 ? "Command approvals" : count == 1 ? "1 command to review" : count + " commands to review";
        button(panel, approvals, count == 0 ? SURFACE : AMBER, count == 0 ? INK : BACKGROUND,
                () -> navigate(Screen.REQUESTS));
        int threadCount = visibleThreadCount();
        ThreadItem singleThread = threadCount == 1 ? singleVisibleThread() : null;
        String threadsLabel = singleThread != null
                ? "Thread · " + (singleThread.modelSummary().isEmpty()
                        ? modeShortLabel(singleThread.runtimeMode) : singleThread.modelSummary())
                : "Threads";
        button(panel, threadsLabel, SURFACE, INK, () -> {
            notice = "";
            if (singleThread != null) {
                selectedThread = singleThread;
                navigate(Screen.THREAD);
            } else {
                navigate(Screen.THREADS);
            }
        });
        if (!connectionError.isEmpty()) {
            center(panel, connectionError, 12, AMBER);
        }
        gap(panel, 11);
        TextView title = left(panel, "Model limits", 16, INK);
        title.setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
        title.setAccessibilityHeading(true);
        JSONArray usage = state == null ? null : state.optJSONArray("usage");
        String usageError = string(state, "usage_error");
        if (!usageError.isEmpty()) {
            left(panel, "Usage temporarily unavailable", 12, AMBER);
        } else if (usage == null || usage.length() == 0) {
            left(panel, "No limit data yet", 12, MUTED);
        }
        if (usage != null) {
            if (!fresh()) {
                left(panel, "Last seen limits", 12, AMBER);
            }
            for (int i = 0; i < usage.length(); i++) {
                JSONObject limit = usage.optJSONObject(i);
                if (limit != null) {
                    showLimit(panel, limit);
                }
            }
        }
        gap(panel, 8);
        button(panel, refreshing ? "Refreshing…" : "Refresh", SURFACE, INK, () -> refresh(true));
        button(panel, "Settings", SURFACE, INK, () -> navigate(Screen.SETTINGS));
    }

    private void showLimit(LinearLayout panel, JSONObject limit) {
        gap(panel, 10);
        String provider = string(limit, "provider");
        String model = string(limit, "model");
        String label = string(limit, "label");
        String subject = model.isEmpty() ? provider : model;
        if (!subject.isEmpty()) {
            left(panel, display(subject), 14, INK).setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
        }
        if (!label.isEmpty() && !label.equalsIgnoreCase(subject)) {
            left(panel, display(label), 12, MUTED);
        }
        double value = limit.optDouble("used_percent", Double.NaN);
        String status = string(limit, "status");
        if (Double.isFinite(value) && value >= 0) {
            int color = value >= 95 ? RED : value >= 80 ? AMBER : CYAN;
            String amount = new java.text.DecimalFormat("0.#").format(value) + "% used";
            left(panel, amount, 16, color);
            LinearLayout.LayoutParams barParams = new LinearLayout.LayoutParams(-1, dp(5));
            barParams.setMargins(0, dp(3), 0, dp(2));
            panel.addView(new UsageBar(this, (float) Math.min(value / 100, 1), color), barParams);
        } else if (label.isEmpty()) {
            left(panel, "Usage unavailable", 12, MUTED);
        }
        String reset = localTime(string(limit, "resets_at"));
        if (!reset.isEmpty()) {
            left(panel, "Resets " + reset, 12, MUTED);
        }
        if ("stale".equalsIgnoreCase(status)) {
            String observed = localTime(string(limit, "observed_at"));
            left(panel, observed.isEmpty() ? "Stale reading" : "Last updated " + observed, 12, AMBER);
        }
    }

    private void showRequests(LinearLayout panel) {
        heading(panel, "Approvals");
        if (!notice.isEmpty()) {
            center(panel, notice, 13, CYAN);
            gap(panel, 6);
        }
        JSONArray requests = state == null ? null : state.optJSONArray("approvals");
        if (!requestsAvailable() || requests == null) {
            center(panel, connectionError.isEmpty() ? "Waiting for approval status…" : connectionError, 13, AMBER);
            if (fresh() && !string(state, "approvals_error").isEmpty()) {
                center(panel, "T3 Code couldn’t load command requests.", 13, MUTED);
            }
        } else {
            int visible = 0;
            for (int i = 0; i < requests.length(); i++) {
                Request request = Request.from(requests.optJSONObject(i));
                if (request == null) {
                    continue;
                }
                visible++;
                button(panel, request.thread.isEmpty() ? "Review command" : display(request.thread),
                        SURFACE, INK, () -> {
                            notice = "";
                            selected = request;
                            AlertNotifier.markApprovalViewed(this, request.id);
                            navigate(Screen.REVIEW);
                        }).setMaxLines(2);
                TextView preview = left(panel, exactCommand(request.command), 12, MUTED);
                preview.setMaxLines(2);
                preview.setEllipsize(android.text.TextUtils.TruncateAt.END);
                gap(panel, 5);
            }
            if (visible == 0) {
                center(panel, "No commands waiting", 13, MUTED);
            }
        }
        button(panel, refreshing ? "Refreshing…" : "Refresh", SURFACE, INK, () -> refresh(true));
        button(panel, "Back to limits", SURFACE, INK, () -> navigate(Screen.HOME));
    }

    private void showReview(LinearLayout panel) {
        heading(panel, screen == Screen.REVIEW ? "Review command" : confirmApproval ? "Confirm approval" : "Confirm denial");
        if (selected == null) {
            center(panel, "That request is no longer waiting.", 13, AMBER);
            button(panel, "Back to approvals", SURFACE, INK, () -> navigate(Screen.REQUESTS));
            return;
        }
        if (!selected.thread.isEmpty()) {
            center(panel, display(selected.thread), 13, MUTED);
        }
        if (!selected.requestedAt.isEmpty()) {
            String time = localTime(selected.requestedAt);
            if (!time.isEmpty()) {
                center(panel, "Requested " + time, 11, MUTED);
            }
        }
        gap(panel, 8);
        TextView code = left(panel, exactCommand(selected.command), 13, INK);
        code.setTypeface(Typeface.MONOSPACE);
        code.setTextDirection(View.TEXT_DIRECTION_LTR);
        code.setBackground(shape(SURFACE, 13));
        code.setPadding(dp(10), dp(8), dp(10), dp(8));
        if (!selected.detail.isEmpty()) {
            gap(panel, 6);
            left(panel, display(selected.detail), 12, MUTED);
        }
        if (!selected.cwd.isEmpty()) {
            gap(panel, 6);
            left(panel, "Session workspace", 12, MUTED);
            left(panel, exactCommand(selected.cwd), 12, INK).setTextDirection(View.TEXT_DIRECTION_LTR);
        }
        gap(panel, 5);
        if (!notice.isEmpty()) {
            center(panel, notice, 13, AMBER);
        }
        if (busy) {
            center(panel, "Sending decision…", 13, MUTED);
            return;
        }
        if (!requestsAvailable() || !selectionCurrent()) {
            center(panel, "Waiting for a current request.", 13, AMBER);
            button(panel, "Refresh", SURFACE, INK, () -> refresh(true));
        } else if (screen == Screen.REVIEW) {
            if (selected.canApprove) {
                button(panel, "Approve once", CYAN, BACKGROUND, () -> {
                    confirmApproval = true;
                    navigate(Screen.CONFIRM);
                });
            }
            if (selected.canDeny) {
                button(panel, "Deny command", SURFACE, RED, () -> {
                    confirmApproval = false;
                    navigate(Screen.CONFIRM);
                });
            }
        } else {
            String text = confirmApproval ? "Allow this command to run once." : "Reject this command in T3 Code.";
            center(panel, text, 13, MUTED);
            button(panel, confirmApproval ? "Confirm approval" : "Confirm denial",
                    confirmApproval ? CYAN : RED, BACKGROUND, this::decide);
        }
        button(panel, screen == Screen.REVIEW ? "Back to approvals" : "Cancel", SURFACE, INK, this::goBack);
    }

    private void showThreads(LinearLayout panel) {
        heading(panel, "Threads");
        if (!notice.isEmpty()) {
            center(panel, notice, 13, CYAN);
            gap(panel, 6);
        }
        JSONArray threads = state == null ? null : state.optJSONArray("threads");
        if (!threadsAvailable() || threads == null) {
            center(panel, connectionError.isEmpty() ? "Waiting for threads…" : connectionError, 13, AMBER);
            if (fresh() && !string(state, "threads_error").isEmpty()) {
                center(panel, "T3 Code couldn’t load threads.", 13, MUTED);
            }
        } else {
            int visible = 0;
            boolean recentHeading = false;
            for (int i = 0; i < threads.length(); i++) {
                ThreadItem thread = ThreadItem.from(threads.optJSONObject(i));
                if (thread == null) {
                    continue;
                }
                if (thread.recent && !recentHeading) {
                    gap(panel, 6);
                    left(panel, "Recent threads", 12, MUTED).setAccessibilityHeading(true);
                    recentHeading = true;
                }
                visible++;
                button(panel, threadTitle(thread), SURFACE, INK, () -> {
                            notice = "";
                            selectedThread = thread;
                            navigate(Screen.THREAD);
                        }).setMaxLines(2);
                String summary = (thread.working ? "● Working · " : "")
                        + (thread.modelSummary().isEmpty() ? "" : thread.modelSummary() + " · ")
                        + modeShortLabel(thread.runtimeMode);
                left(panel, summary, 12, thread.working ? CYAN : MUTED);
                gap(panel, 5);
            }
            if (visible == 0) {
                center(panel, "No threads yet", 13, MUTED);
            }
        }
        button(panel, refreshing ? "Refreshing…" : "Refresh", SURFACE, INK, () -> refresh(true));
        button(panel, "Back to limits", SURFACE, INK, () -> navigate(Screen.HOME));
    }

    private void showThread(LinearLayout panel) {
        heading(panel, "Thread");
        if (selectedThread == null) {
            center(panel, "That thread is no longer active.", 13, AMBER);
            button(panel, "Back", SURFACE, INK, () -> navigate(Screen.HOME));
            return;
        }
        center(panel, threadTitle(selectedThread), 13, MUTED).setMaxLines(2);
        String modelText = selectedThread.modelSummary().isEmpty() ? "Unknown" : selectedThread.modelSummary();
        String statusLine = (selectedThread.working ? "● Working · " : "") + modelText
                + " · " + modeShortLabel(selectedThread.runtimeMode);
        center(panel, statusLine, 12, selectedThread.working ? CYAN : MUTED);
        if (!notice.isEmpty()) {
            gap(panel, 4);
            center(panel, notice, 13, CYAN);
        }
        gap(panel, 5);
        button(panel, "Messages", CYAN, BACKGROUND, this::openMessages);
        button(panel, "Model & thinking", SURFACE, INK, () -> {
            notice = "";
            navigate(Screen.PROVIDERS);
        });
        button(panel, "Permissions", SURFACE, INK, () -> {
            notice = "";
            navigate(Screen.PERMISSIONS);
        });
        button(panel, visibleThreadCount() > 1 ? "Choose thread" : "Back to limits", SURFACE, INK, this::goBack);
    }

    private static String threadTitle(ThreadItem thread) {
        return thread.title.isEmpty() ? "Untitled thread" : display(thread.title);
    }

    private void showMessages(LinearLayout panel) {
        if (chat.snapshot == null) {
            if (chat.error.isEmpty()) {
                center(panel, "Loading messages…", 13, MUTED);
            }
        } else {
            showMessageBubbles(panel);
        }
        if (!chat.error.isEmpty()) {
            center(panel, chat.error, 12, AMBER);
            if (!chat.readOnly) {
                button(panel, "Retry", SURFACE, INK, this::refreshMessages);
            }
        }
    }

    private void showMessageBubbles(LinearLayout panel) {
        JSONArray messages = chat.snapshot.optJSONArray("messages");
        if (messages.length() == 0) {
            center(panel, "No messages yet", 13, MUTED);
            return;
        }
        if (chat.snapshot.optBoolean("has_older")) {
            center(panel, "Recent messages", 12, MUTED);
            gap(panel, 8);
        }
        for (int i = 0; i < messages.length(); i++) {
            JSONObject message = messages.optJSONObject(i);
            String role = string(message, "role");
            String id = string(message, "id");
            String body = string(message, "text");
            if (!id.isEmpty() && !body.isEmpty() && ("user".equals(role) || "assistant".equals(role))) {
                chatBubble(panel, id, "user".equals(role), body);
            }
        }
    }

    private void chatBubble(LinearLayout panel, String id, boolean user, String body) {
        Chat current = chat;
        boolean expanded = current.expanded.contains(id);
        LinearLayout bubble = new LinearLayout(this);
        bubble.setOrientation(LinearLayout.VERTICAL);
        bubble.setPadding(dp(10), dp(7), dp(10), dp(8));
        bubble.setBackground(shape(user ? USER_BUBBLE : SURFACE, 14));
        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(-1, -2);
        params.setMarginStart(user ? dp(16) : 0);
        params.setMarginEnd(user ? 0 : dp(7));
        params.bottomMargin = dp(6);
        panel.addView(bubble, params);

        String author = user ? "You" : "Agent";
        TextView caption = left(bubble, author, 11, user ? CYAN : MUTED);
        caption.setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
        caption.setSingleLine(true);
        caption.setEllipsize(TextUtils.TruncateAt.END);
        gap(bubble, 3);
        TextView text = left(bubble, body, 13, INK);
        text.setBreakStrategy(LineBreaker.BREAK_STRATEGY_SIMPLE);
        if (!expanded) {
            text.setMaxLines(4);
            text.setEllipsize(TextUtils.TruncateAt.END);
        }
        text.addOnLayoutChangeListener((view, left, top, right, bottom, oldLeft, oldTop, oldRight, oldBottom) -> {
            android.text.Layout layout = text.getLayout();
            boolean clipped = layout != null && layout.getLineCount() > 0
                    && layout.getEllipsisCount(layout.getLineCount() - 1) > 0;
            if (expanded || clipped) {
                caption.setText(author + (expanded ? "  ▴" : "  ▾"));
                text.setOnClickListener(tapped -> {
                    if (chat != current) {
                        return;
                    }
                    if (expanded) {
                        current.expanded.remove(id);
                    } else {
                        current.expanded.add(id);
                    }
                    render(Math.min(scroll.getScrollY(), bubble.getTop()));
                });
            }
        });
    }

    private void showPermissions(LinearLayout panel) {
        heading(panel, "Permissions");
        if (selectedThread == null) {
            center(panel, "That thread is no longer active.", 13, AMBER);
            button(panel, "Back", SURFACE, INK, () -> navigate(Screen.HOME));
            return;
        }
        center(panel, selectedThread.title.isEmpty() ? "Untitled thread" : display(selectedThread.title), 13, MUTED)
                .setMaxLines(2);
        center(panel, "Current: " + modeLabel(selectedThread.runtimeMode), 12, CYAN);
        gap(panel, 4);
        if (!notice.isEmpty()) {
            center(panel, notice, 13, CYAN);
            gap(panel, 4);
        }
        if (busy) {
            center(panel, "Updating permissions…", 13, MUTED);
            return;
        }
        if (!threadsAvailable() || !threadSelectionCurrent()) {
            center(panel, "Waiting for current thread status.", 13, AMBER);
            button(panel, "Refresh", SURFACE, INK, () -> refresh(true));
        } else {
            addModeButton(panel, "approval-required", "Supervised");
            addModeButton(panel, "auto-accept-edits", "Auto-accept edits");
            addModeButton(panel, "full-access", "Full access");
        }
        button(panel, "Back to thread", SURFACE, INK, this::goBack);
    }

    private void addModeButton(LinearLayout panel, String mode, String label) {
        boolean current = mode.equals(selectedThread.runtimeMode);
        int bg = current ? CYAN : SURFACE;
        int fg = current ? BACKGROUND : ("full-access".equals(mode) ? AMBER : INK);
        String text = current ? "● " + label : label;
        button(panel, text, bg, fg, () -> {
            if (current) {
                notice = "Already set to " + label + ".";
                render(scroll.getScrollY());
                return;
            }
            notice = "";
            pendingMode = mode;
            navigate(Screen.CONFIRM_PERMISSION);
        });
    }

    private void showConfirmPermission(LinearLayout panel) {
        heading(panel, "Confirm mode");
        if (selectedThread == null || pendingMode.isEmpty()) {
            navigate(Screen.THREADS);
            return;
        }
        center(panel, selectedThread.title.isEmpty() ? "Untitled thread" : display(selectedThread.title), 13, MUTED)
                .setMaxLines(2);
        gap(panel, 4);
        center(panel, "Switch to " + modeLabel(pendingMode) + "?", 14, INK);
        String detail = "full-access".equals(pendingMode) ? "Edits and commands will run without asking."
                : "auto-accept-edits".equals(pendingMode) ? "Edits auto-approve; commands still ask."
                : "Ask before edits and commands.";
        center(panel, detail, 12, "full-access".equals(pendingMode) ? AMBER : MUTED);
        gap(panel, 4);
        if (busy) {
            center(panel, "Updating permissions…", 13, MUTED);
            return;
        }
        int confirmBg = "full-access".equals(pendingMode) ? AMBER : CYAN;
        button(panel, "Confirm", confirmBg, BACKGROUND, this::applyPermissions);
        button(panel, "Cancel", SURFACE, INK, this::goBack);
    }

    private void showProviders(LinearLayout panel) {
        heading(panel, "Provider");
        if (selectedThread == null) {
            navigate(Screen.THREADS);
            return;
        }
        String current = selectedThread.modelSummary();
        if (!current.isEmpty()) {
            center(panel, "Current: " + current, 12, CYAN);
        }
        gap(panel, 4);
        JSONArray catalog = state == null ? null : state.optJSONArray("catalog");
        if (!threadsAvailable() || catalog == null) {
            center(panel, connectionError.isEmpty() ? "Waiting for model catalog…" : connectionError, 13, AMBER);
            button(panel, "Refresh", SURFACE, INK, () -> refresh(true));
        } else {
            int visible = 0;
            for (int i = 0; i < catalog.length(); i++) {
                ProviderItem provider = ProviderItem.from(catalog.optJSONObject(i));
                if (provider == null || selectedThread.isProviderDisabled(provider.id)) {
                    continue;
                }
                visible++;
                boolean active = provider.id.equals(selectedThread.providerId);
                button(panel, (active ? "● " : "") + display(provider.name),
                        active ? CYAN : SURFACE, active ? BACKGROUND : INK, () -> {
                            notice = "";
                            selectedProvider = provider;
                            navigate(Screen.MODELS);
                        });
            }
            if (visible == 0) {
                center(panel, "No providers available", 13, MUTED);
            }
        }
        button(panel, "Back to thread", SURFACE, INK, this::goBack);
    }

    private void showModels(LinearLayout panel) {
        if (selectedThread == null || selectedProvider == null) {
            navigate(Screen.PROVIDERS);
            return;
        }
        heading(panel, display(selectedProvider.name));
        center(panel, "Choose model", 12, MUTED);
        gap(panel, 4);
        for (int i = 0; i < selectedProvider.models.size(); i++) {
            ModelItem model = selectedProvider.models.get(i);
            boolean active = selectedProvider.id.equals(selectedThread.providerId)
                    && model.id.equals(selectedThread.model);
            button(panel, (active ? "● " : "") + display(model.name),
                    active ? CYAN : SURFACE, active ? BACKGROUND : INK, () -> {
                        notice = "";
                        selectedModel = model;
                        if (model.values.isEmpty()) {
                            pendingOptionValue = "";
                            pendingOptionLabel = "";
                            navigate(Screen.CONFIRM_MODEL);
                        } else {
                            navigate(Screen.THINKING);
                        }
                    }).setMaxLines(2);
        }
        button(panel, "Back to providers", SURFACE, INK, this::goBack);
    }

    private void showThinking(LinearLayout panel) {
        if (selectedThread == null || selectedProvider == null || selectedModel == null) {
            navigate(Screen.MODELS);
            return;
        }
        heading(panel, selectedModel.optionLabel.isEmpty() ? "Thinking" : display(selectedModel.optionLabel));
        center(panel, display(selectedModel.name), 13, MUTED).setMaxLines(2);
        gap(panel, 4);
        boolean sameModel = selectedProvider.id.equals(selectedThread.providerId)
                && selectedModel.id.equals(selectedThread.model);
        for (int i = 0; i < selectedModel.values.size(); i++) {
            OptionValue val = selectedModel.values.get(i);
            boolean active = sameModel && val.id.equals(selectedThread.optionValue);
            button(panel, (active ? "● " : "") + display(val.label),
                    active ? CYAN : SURFACE, active ? BACKGROUND : INK, () -> {
                        notice = "";
                        pendingOptionValue = val.id;
                        pendingOptionLabel = val.label;
                        navigate(Screen.CONFIRM_MODEL);
                    });
        }
        button(panel, "Back to models", SURFACE, INK, this::goBack);
    }

    private void showConfirmModel(LinearLayout panel) {
        heading(panel, "Confirm model");
        if (selectedThread == null || selectedProvider == null || selectedModel == null) {
            navigate(Screen.THREADS);
            return;
        }
        TextView threadTitle = center(panel,
                selectedThread.title.isEmpty() ? "Untitled thread" : display(selectedThread.title), 12, MUTED);
        threadTitle.setMaxLines(1);
        threadTitle.setEllipsize(android.text.TextUtils.TruncateAt.END);
        gap(panel, 3);
        String target = display(selectedModel.name)
                + (pendingOptionLabel.isEmpty() ? "" : " (" + display(pendingOptionLabel) + ")");
        center(panel, "Switch to " + target + "?", 14, INK);
        String detail = selectedThread.working ? "Applies on the next turn."
                : display(selectedProvider.name);
        center(panel, detail, 12, selectedThread.working ? AMBER : MUTED);
        gap(panel, 3);
        if (busy) {
            center(panel, "Switching model…", 13, MUTED);
            return;
        }
        button(panel, "Confirm", CYAN, BACKGROUND, this::applyModel);
        button(panel, "Cancel", SURFACE, INK, this::goBack);
    }

    private void showSettings(LinearLayout panel) {
        heading(panel, "Settings");
        center(panel, enrollment == null ? "" : enrollment.endpoint.getAuthority(), 13, MUTED);
        if (!connectionError.isEmpty()) {
            gap(panel, 5);
            center(panel, connectionError, 12, AMBER);
        }
        gap(panel, 4);
        boolean permOk = AlertNotifier.canNotify(this);
        boolean anyAlert = AlertPreferences.anyEnabled(this);
        String alertStatus = !permOk ? "Alerts · Allow" : anyAlert ? "Alerts · On" : "Alerts · Off";
        button(panel, alertStatus, !permOk ? AMBER : SURFACE, !permOk ? BACKGROUND : INK, () -> {
            notice = "";
            navigate(Screen.ALERTS);
        });
        button(panel, "Forget pairing", SURFACE, RED, () -> navigate(Screen.FORGET));
        button(panel, "Back to limits", SURFACE, INK, () -> navigate(Screen.HOME));
    }

    private void showAlerts(LinearLayout panel) {
        heading(panel, "Alerts");
        boolean permOk = AlertNotifier.canNotify(this);
        if (!permOk) {
            center(panel, "Watch notifications are blocked.", 12, AMBER);
            gap(panel, 4);
            button(panel, "Enable notifications", CYAN, BACKGROUND, this::requestOrOpenNotificationSettings);
        } else {
            center(panel, "Checked via Tile, watch face, and periodic sync.", 12, MUTED);
            gap(panel, 4);
        }
        boolean approvalsOn = AlertPreferences.approvalsEnabled(this);
        button(panel, "Approvals · " + (approvalsOn ? "On" : "Off"),
                approvalsOn && permOk ? CYAN : SURFACE, approvalsOn && permOk ? BACKGROUND : INK, () -> {
                    boolean next = !AlertPreferences.approvalsEnabled(this);
                    AlertPreferences.setApprovalsEnabled(this, next);
                    if (!next) {
                        AlertNotifier.disableApprovals(this);
                    } else if (state != null) {
                        AlertNotifier.onState(this, state);
                    }
                    AlertScheduler.syncSchedule(this, enrollment != null);
                    render(scroll.getScrollY());
                });
        boolean usageOn = AlertPreferences.usageEnabled(this);
        button(panel, "90% limits · " + (usageOn ? "On" : "Off"),
                usageOn && permOk ? CYAN : SURFACE, usageOn && permOk ? BACKGROUND : INK, () -> {
                    boolean next = !AlertPreferences.usageEnabled(this);
                    AlertPreferences.setUsageEnabled(this, next);
                    if (!next) {
                        AlertNotifier.disableUsageAlerts(this);
                    } else if (state != null) {
                        AlertNotifier.onState(this, state);
                    }
                    AlertScheduler.syncSchedule(this, enrollment != null);
                    render(scroll.getScrollY());
                });
        button(panel, "Back to settings", SURFACE, INK, this::goBack);
    }

    private void showForget(LinearLayout panel) {
        heading(panel, "Forget pairing?");
        if (busy) {
            center(panel, "Removing pairing…", 13, MUTED);
            return;
        }
        center(panel, "You’ll need a new code to reconnect.", 13, MUTED);
        button(panel, "Forget pairing", RED, BACKGROUND, this::disconnect);
        button(panel, "Keep pairing", SURFACE, INK, this::goBack);
    }

    private void heading(LinearLayout panel, String value) {
        TextView heading = center(panel, value, 21, INK);
        heading.setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
        heading.setLetterSpacing(-0.035f);
        heading.setAccessibilityHeading(true);
        gap(panel, 3);
    }

    private TextView center(LinearLayout panel, String value, int size, int color) {
        TextView label = left(panel, value, size, color);
        label.setGravity(Gravity.CENTER);
        return label;
    }

    private TextView left(LinearLayout panel, String value, int size, int color) {
        TextView label = new TextView(this);
        label.setText(value);
        label.setTextSize(size);
        label.setTextColor(color);
        label.setIncludeFontPadding(false);
        label.setLineSpacing(dp(2), 1);
        panel.addView(label, new LinearLayout.LayoutParams(-1, -2));
        return label;
    }

    private Button button(LinearLayout panel, String title, int background, int ink, Runnable action) {
        Button button = new Button(this);
        button.setText(title);
        button.setAllCaps(false);
        button.setTextColor(ink);
        button.setTextSize(14);
        button.setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
        button.setLetterSpacing(0);
        button.setGravity(Gravity.CENTER);
        button.setMinHeight(dp(48));
        button.setMinimumHeight(dp(48));
        button.setPadding(dp(9), dp(5), dp(9), dp(5));
        button.setElevation(0);
        button.setStateListAnimator(null);
        button.setBackground(new RippleDrawable(ColorStateList.valueOf(0x307fafd6),
                shape(background, 24), null));
        button.setOnClickListener(view -> action.run());
        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(-1, -2);
        params.setMargins(0, dp(4), 0, dp(2));
        panel.addView(button, params);
        return button;
    }

    private GradientDrawable shape(int color, int radius) {
        GradientDrawable shape = new GradientDrawable();
        shape.setColor(color);
        shape.setCornerRadius(dp(radius));
        return shape;
    }

    private void gap(LinearLayout panel, int height) {
        panel.addView(new View(this), new LinearLayout.LayoutParams(1, dp(height)));
    }

    private int dp(int value) {
        return Math.round(getResources().getDisplayMetrics().density * value);
    }

    private void onUi(Runnable work) {
        ui.post(() -> {
            if (!destroyed) {
                work.run();
            }
        });
    }

    private String localTime(String value) {
        try {
            long milliseconds;
            if (value.matches("[0-9]{10,13}")) {
                milliseconds = Long.parseLong(value) * (value.length() == 13 ? 1 : 1000);
            } else {
                milliseconds = Instant.parse(value).toEpochMilli();
            }
            Date date = new Date(milliseconds);
            if (ZonedDateTime.now().toLocalDate().equals(Instant.ofEpochMilli(milliseconds)
                    .atZone(java.time.ZoneId.systemDefault()).toLocalDate())) {
                return DateFormat.getTimeFormat(this).format(date);
            }
            return Instant.ofEpochMilli(milliseconds).atZone(java.time.ZoneId.systemDefault())
                    .format(DateTimeFormatter.ofPattern("EEE, MMM d", Locale.getDefault()))
                    + " " + DateFormat.getTimeFormat(this).format(date);
        } catch (Exception error) {
            return "";
        }
    }

    private static String comparable(JSONObject value, String key) {
        return value == null || value.isNull(key) ? "" : String.valueOf(value.opt(key));
    }

    private static String string(JSONObject value, String key) {
        return value == null || value.isNull(key) ? "" : value.optString(key, "");
    }

    private static String display(String value) {
        return value.replaceAll("[\\p{Cf}\\p{Cc}]", " ");
    }

    private static String exactCommand(String value) {
        StringBuilder result = new StringBuilder(value.length());
        for (int offset = 0; offset < value.length();) {
            int point = value.codePointAt(offset);
            offset += Character.charCount(point);
            if (point == '\n') {
                result.append("↵\n");
            } else if (point < 32 || point > 126) {
                result.append("⟦U+").append(Integer.toHexString(point).toUpperCase(Locale.ROOT)).append('⟧');
            } else {
                result.appendCodePoint(point);
            }
        }
        return result.toString();
    }

    private static String commonHttpMessage(BridgeClient.HttpError error, boolean pairing) {
        if ("relay_clock_skew".equals(error.code)) {
            return "Watch time differs from host. Check the watch clock.";
        }
        if ("watch_read_only".equals(error.code)) {
            return "This watch is paired as read-only.";
        }
        if ("relay_replay".equals(error.code) || "relay_busy".equals(error.code)
                || "relay_request_rejected".equals(error.code)) {
            return "Relay is busy. Refresh and try again.";
        }
        if (error.status == 401 || error.status == 403) {
            return pairing ? "This code has expired or already been used. Get a fresh code."
                    : "Pairing expired. Forget it in Settings and reconnect.";
        }
        return null;
    }

    private static String messageFor(Exception error, boolean pairing) {
        if (error instanceof SSLException) {
            return "Secure connection failed. Check the certificate pin and watch time.";
        }
        if (error instanceof BridgeClient.HttpError) {
            String message = commonHttpMessage((BridgeClient.HttpError) error, pairing);
            if (message != null) {
                return message;
            }
        }
        return "Can’t reach the bridge. Check the computer and watch network.";
    }

    private static final class Request {
        final String id;
        final String thread;
        final String command;
        final String cwd;
        final String requestedAt;
        final String detail;
        final boolean canApprove;
        final boolean canDeny;

        private Request(JSONObject value) {
            id = string(value, "id");
            thread = string(value, "thread");
            command = string(value, "command");
            cwd = string(value, "cwd");
            requestedAt = string(value, "requested_at");
            detail = string(value, "detail");
            canApprove = value != null && value.optBoolean("can_approve", true);
            canDeny = value != null && value.optBoolean("can_deny", true);
        }

        static Request from(JSONObject value) {
            Request request = new Request(value);
            return request.id.isEmpty() || request.command.isEmpty() || (!request.canApprove && !request.canDeny)
                    ? null : request;
        }

        boolean sameCommand(Request other) {
            return id.equals(other.id) && command.equals(other.command) && cwd.equals(other.cwd)
                    && thread.equals(other.thread) && requestedAt.equals(other.requestedAt) && detail.equals(other.detail)
                    && canApprove == other.canApprove && canDeny == other.canDeny;
        }
    }

    private static String modeLabel(String mode) {
        if ("approval-required".equals(mode)) {
            return "Supervised";
        }
        if ("auto-accept-edits".equals(mode)) {
            return "Auto-accept edits";
        }
        if ("full-access".equals(mode)) {
            return "Full access";
        }
        return mode == null || mode.isEmpty() ? "Unknown" : mode;
    }

    private static String modeShortLabel(String mode) {
        if ("auto-accept-edits".equals(mode)) {
            return "Auto-edits";
        }
        return modeLabel(mode);
    }

    private static final class Chat {
        final ThreadItem thread;
        final Set<String> expanded = new HashSet<>();
        JSONObject snapshot;
        String error = "";
        boolean loading;
        boolean readOnly;

        Chat(ThreadItem thread) {
            this.thread = thread;
        }
    }

    private static final class ThreadItem {
        final String id;
        final String title;
        final String runtimeMode;
        final String providerId;
        final String providerName;
        final String model;
        final String modelName;
        final String optionId;
        final String optionValue;
        final String thinkingLabel;
        final java.util.Set<String> disabledProviders;
        final boolean working;
        final boolean recent;

        private ThreadItem(JSONObject value) {
            id = string(value, "id");
            title = string(value, "title");
            runtimeMode = string(value, "runtime_mode");
            providerId = string(value, "provider_id");
            providerName = string(value, "provider_name");
            model = string(value, "model");
            modelName = string(value, "model_name");
            optionId = string(value, "option_id");
            optionValue = string(value, "option_value");
            thinkingLabel = string(value, "thinking_label");
            java.util.Set<String> disabled = new java.util.HashSet<>();
            JSONArray disabledList = value == null ? null : value.optJSONArray("disabled_providers");
            if (disabledList != null) {
                for (int i = 0; i < disabledList.length(); i++) {
                    String pid = disabledList.optString(i, "");
                    if (!pid.isEmpty()) {
                        disabled.add(pid);
                    }
                }
            }
            disabledProviders = disabled;
            working = value != null && value.optBoolean("working", false);
            recent = value != null && value.optBoolean("recent", false);
        }

        static ThreadItem from(JSONObject value) {
            ThreadItem item = new ThreadItem(value);
            return item.id.isEmpty() ? null : item;
        }

        boolean isProviderDisabled(String id) {
            return disabledProviders.contains(id);
        }

        String modelSummary() {
            String base = modelName.isEmpty() ? model : modelName;
            if (base.isEmpty()) {
                return "";
            }
            return thinkingLabel.isEmpty() ? base : base + " · " + thinkingLabel;
        }
    }

    private static final class OptionValue {
        final String id;
        final String label;

        OptionValue(String id, String label) {
            this.id = id;
            this.label = label;
        }
    }

    private static final class ModelItem {
        final String id;
        final String name;
        final String optionId;
        final String optionLabel;
        final java.util.List<OptionValue> values;

        private ModelItem(JSONObject value) {
            id = string(value, "id");
            name = string(value, "name");
            JSONObject opt = value == null ? null : value.optJSONObject("option");
            optionId = string(opt, "id");
            optionLabel = string(opt, "label");
            java.util.List<OptionValue> list = new java.util.ArrayList<>();
            JSONArray arr = opt == null ? null : opt.optJSONArray("values");
            if (arr != null) {
                for (int i = 0; i < arr.length(); i++) {
                    JSONObject item = arr.optJSONObject(i);
                    String vid = string(item, "id");
                    String vlabel = string(item, "label");
                    if (!vid.isEmpty()) {
                        list.add(new OptionValue(vid, vlabel.isEmpty() ? vid : vlabel));
                    }
                }
            }
            values = list;
        }

        static ModelItem from(JSONObject value) {
            ModelItem item = new ModelItem(value);
            return item.id.isEmpty() ? null : item;
        }
    }

    private static final class ProviderItem {
        final String id;
        final String name;
        final java.util.List<ModelItem> models;

        private ProviderItem(JSONObject value) {
            id = string(value, "id");
            name = string(value, "name");
            java.util.List<ModelItem> list = new java.util.ArrayList<>();
            JSONArray arr = value == null ? null : value.optJSONArray("models");
            if (arr != null) {
                for (int i = 0; i < arr.length(); i++) {
                    ModelItem model = ModelItem.from(arr.optJSONObject(i));
                    if (model != null) {
                        list.add(model);
                    }
                }
            }
            models = list;
        }

        static ProviderItem from(JSONObject value) {
            ProviderItem item = new ProviderItem(value);
            return item.id.isEmpty() || item.models.isEmpty() ? null : item;
        }
    }

    private final class UsageBar extends View {
        private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
        private final float ratio;
        private final int color;

        UsageBar(Context context, float ratio, int color) {
            super(context);
            this.ratio = ratio;
            this.color = color;
            setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_NO);
        }

        @Override
        protected void onDraw(Canvas canvas) {
            super.onDraw(canvas);
            float radius = getHeight() / 2f;
            paint.setColor(SURFACE);
            canvas.drawRoundRect(0, 0, getWidth(), getHeight(), radius, radius, paint);
            if (ratio > 0) {
                paint.setColor(color);
                canvas.drawRoundRect(0, 0, getWidth() * ratio, getHeight(), radius, radius, paint);
            }
        }
    }
}
