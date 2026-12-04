package com.voidcrew.micromaxdisplay;

import android.app.Activity;
import android.content.Context;
import android.content.SharedPreferences;
import android.content.pm.ActivityInfo;
import android.graphics.Bitmap;
import android.graphics.Color;
import android.graphics.PixelFormat;
import android.graphics.Point;
import android.net.wifi.WifiManager;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.view.Gravity;
import android.view.MotionEvent;
import android.view.SurfaceHolder;
import android.view.SurfaceView;
import android.view.View;
import android.view.ViewGroup;
import android.view.Window;
import android.view.WindowManager;
import android.widget.FrameLayout;
import android.widget.ImageButton;
import android.widget.TextView;

import java.net.Inet4Address;
import java.net.InetAddress;
import java.net.NetworkInterface;
import java.util.Collections;

public final class MainActivity extends Activity implements UsbReceiver.Listener {

    private final Handler mainHandler = new Handler();
    private final Object frameLock = new Object();

    private AppSettings settings;
    private WifiManager.WifiLock wifiLock;
    private SharedPreferences uiPrefs;

    private FrameLayout root;
    private FrameRenderer renderer;
    private SurfaceView videoView;
    private VideoDecoder videoDecoder;
    private boolean videoMode = false;
    private IdleView idleView;
    private TextView statusView;
    private FrameLayout exitOverlay;
    private TextView fullscreenLabel;
    private UsbReceiver receiver;

    private View nightOverlay;
    private SettingsPanel settingsPanel;
    private ImageButton settingsButton;
    private int lastOverlayColor = 0;

    private Bitmap pendingFrame;
    private boolean frameUpdatePosted = false;
    private volatile boolean destroyed = false;

    private boolean idleShowing = false;
    private volatile int connState = UsbReceiver.STATE_STARTING;

    // Two screen modes:
    //   NORMAL  both system bars visible, the app fits between them
    //   FULL    the app covers the whole display, bars included (see enterOverlay)
    private static final int SCREEN_NORMAL = 0;
    private static final int SCREEN_FULL = 1;
    private int screenMode = SCREEN_FULL;

    // FULL mode: the whole UI (root) lives in its own window above the system bars.
    // Set by the PC (tray "Touch input"). Off = view only: touches are not forwarded.
    private volatile boolean touchAllowed = true;

    private boolean overlayActive = false;
    private boolean overlayUnavailable = false;
    private boolean dimmedNow = false;

    private interface TouchTarget {
        boolean dispatch(MotionEvent event);
    }

    // Touches that arrive through the normal activity window.
    private final TouchTarget activityTarget = new TouchTarget() {
        @Override
        public boolean dispatch(MotionEvent event) {
            return MainActivity.super.dispatchTouchEvent(event);
        }
    };

    /**
     * The UI's root view. In FULL mode it sits in its own window, where the activity's
     * dispatchTouchEvent() is not involved, so it feeds the same touch logic itself.
     */
    private final class TouchRoot extends FrameLayout {
        private final TouchTarget selfTarget = new TouchTarget() {
            @Override
            public boolean dispatch(MotionEvent event) {
                return TouchRoot.super.dispatchTouchEvent(event);
            }
        };

        TouchRoot(Context context) {
            super(context);
        }

        @Override
        public boolean dispatchTouchEvent(MotionEvent event) {
            if (!overlayActive) {
                return super.dispatchTouchEvent(event);
            }
            return processTouch(event, selfTarget);
        }
    }
    // Tracks the window flag so it is only changed when the mode changes.
    private boolean windowFullscreenSet = false;

    // ---- top-edge swipe that opens the menu ----
    //
    // A touch that starts in the top strip is HELD back from Windows until we
    // know what it is:
    //   - swipe down past the threshold -> open the menu, Windows never sees it
    //   - tap / sideways / upward move   -> release the held DOWN, normal touch
    // Without this, every menu swipe was also sent to the desktop as a drag.
    private static final int EDGE_NONE = 0;
    private static final int EDGE_HOLD = 1;
    private static final int EDGE_SWIPE = 2;

    private int edgeState = EDGE_NONE;
    private boolean heldDownValid = false;
    private int heldPointerId;
    private float heldX;
    private float heldY;

    private float swipeStartX;
    private float swipeStartY;

    private int topEdgePx;
    private int swipeThresholdPx;
    private int edgeSlopPx;

    private static final int TOP_EDGE_DP = 40;
    private static final int SWIPE_THRESHOLD_DP = 64;
    private static final int EDGE_SLOP_DP = 16;

    private static final long OVERLAY_TIMEOUT = 3000;
    private static final long NIGHT_TICK_MS = 15000;

    private static final float IDLE_MARGIN_FULLSCREEN = 0.05f;
    private static final float IDLE_MARGIN_WITH_BARS = 0.01f;

    private final Runnable rehideSystemUiRunnable = new Runnable() {
        @Override
        public void run() {
            forceHideSystemUi();
        }
    };

    private final Runnable hideOverlayRunnable = new Runnable() {
        @Override
        public void run() {
            hideExitOverlay();
        }
    };

    private final Runnable nightTick = new Runnable() {
        @Override
        public void run() {
            if (destroyed) {
                return;
            }
            applyNightFilter();
            mainHandler.postDelayed(this, NIGHT_TICK_MS);
        }
    };

    private final Runnable fadeStatusRunnable = new Runnable() {
        @Override
        public void run() {
            if (statusView == null) {
                return;
            }
            statusView.animate()
                    .alpha(0f)
                    .setDuration(500)
                    .withEndAction(new Runnable() {
                        @Override
                        public void run() {
                            if (statusView != null) {
                                statusView.setVisibility(View.GONE);
                            }
                        }
                    });
        }
    };

    private final Runnable frameUpdateRunnable = new Runnable() {
        @Override
        public void run() {
            Bitmap frame;

            synchronized (frameLock) {
                frame = pendingFrame;
                pendingFrame = null;
                frameUpdatePosted = false;
            }

            if (frame == null) {
                return;
            }

            if (destroyed || renderer == null || !isLinkUp()) {
                releaseFrame(frame);
                return;
            }

            if (videoMode) {
                exitVideoMode(); // the PC switched to --codec jpeg
            }

            markStreaming();
            renderer.displayFrame(frame);
        }
    };

    @Override
    public void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        settings = AppSettings.get(this);

        uiPrefs = getSharedPreferences(AppSettings.PREFS, MODE_PRIVATE);
        // "screen_mode" replaces the old on/off "fullscreen" preference.
        screenMode = uiPrefs.getInt("screen_mode",
                uiPrefs.getBoolean("fullscreen", true) ? SCREEN_FULL : SCREEN_NORMAL);
        if (screenMode != SCREEN_FULL) {
            screenMode = SCREEN_NORMAL;   // the short-lived "no status bar" mode is gone
        }

        topEdgePx = dp(TOP_EDGE_DP);
        swipeThresholdPx = dp(SWIPE_THRESHOLD_DP);
        edgeSlopPx = dp(EDGE_SLOP_DP);

        requestWindowFeature(Window.FEATURE_NO_TITLE);
        setRequestedOrientation(ActivityInfo.SCREEN_ORIENTATION_LANDSCAPE);

        applyFullscreen();
        applyKeepAwake();

        // The system showed the navigation bar again (on Android 4.x every touch does):
        // hide it once more. Only in FULL mode, and only when it is really visible.
        getWindow().getDecorView().setOnSystemUiVisibilityChangeListener(
                new View.OnSystemUiVisibilityChangeListener() {
                    @Override
                    public void onSystemUiVisibilityChange(int visibility) {
                        if (screenMode != SCREEN_FULL || overlayActive || destroyed) {
                            return;
                        }
                        if ((visibility & View.SYSTEM_UI_FLAG_HIDE_NAVIGATION) == 0) {
                            scheduleHideSystemUi(80);
                        }
                    }
                });

        root = new TouchRoot(this);
        root.setBackgroundColor(Color.BLACK); // letterbox bars around the video

        videoDecoder = new VideoDecoder(new VideoDecoder.Listener() {
            @Override
            public void onFirstFrame() {
                mainHandler.post(new Runnable() {
                    @Override
                    public void run() {
                        markStreaming();
                    }
                });
            }

            @Override
            public void onNeedKeyframe() {
                UsbReceiver r = receiver;
                if (r != null) {
                    r.requestKeyframe();
                }
            }

            @Override
            public void onStats(float fps, float avgLatencyMs, int dropped) {
                UsbReceiver r = receiver;
                if (r != null) {
                    r.sendStats(fps, avgLatencyMs, dropped);
                }
            }

            @Override
            public void onDecoderError(String message) {
                updateStatus(message);
            }
        });

        // Hardware video goes to this surface; it sits below everything else.
        videoView = new SurfaceView(this);
        videoView.getHolder().addCallback(new SurfaceHolder.Callback() {
            @Override
            public void surfaceCreated(SurfaceHolder holder) {
                videoDecoder.setSurface(holder.getSurface());
            }

            @Override
            public void surfaceChanged(SurfaceHolder holder, int format, int w, int h) {
            }

            @Override
            public void surfaceDestroyed(SurfaceHolder holder) {
                videoDecoder.clearSurface();
            }
        });
        root.addView(videoView, matchParent());

        renderer = new FrameRenderer(this, new FrameRenderer.FrameReleaser() {
            @Override
            public void release(Bitmap bitmap) {
                releaseFrame(bitmap);
            }
        });
        renderer.setScaleMode(settings.scaleMode);
        renderer.setDestinationListener(new FrameRenderer.DestinationListener() {
            @Override
            public void onDestinationChanged(float left, float top, float right, float bottom) {
                layoutVideoView(left, top, right, bottom);
            }
        });
        renderer.setTouchListener(new FrameRenderer.TouchListener() {
            @Override
            public void onTouch(int action, int pointerId, float x, float y) {
                handleRendererTouch(action, pointerId, x, y);
            }
        });
        root.addView(renderer, matchParent());

        idleView = new IdleView(this, settings);
        idleView.setSafeBottomFraction(
                screenMode == SCREEN_FULL ? IDLE_MARGIN_FULLSCREEN : IDLE_MARGIN_WITH_BARS);
        idleView.setDimListener(new IdleView.DimListener() {
            @Override
            public void onDimChanged(boolean dimmed) {
                applyBacklight(dimmed);
                updateGear();
            }
        });
        root.addView(idleView, matchParent());

        statusView = new TextView(this);
        statusView.setText("Starting receiver...");
        statusView.setTextColor(0xffffffff);
        statusView.setTextSize(16.0f);
        statusView.setGravity(Gravity.CENTER);
        statusView.setPadding(dp(8), dp(6), dp(8), dp(6));
        statusView.setBackgroundColor(0xaa000000);
        root.addView(statusView, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.WRAP_CONTENT,
                FrameLayout.LayoutParams.WRAP_CONTENT,
                Gravity.TOP | Gravity.CENTER_HORIZONTAL));

        nightOverlay = new View(this);
        nightOverlay.setVisibility(View.GONE);
        root.addView(nightOverlay, matchParent());

        createExitOverlay();

        settingsButton = new ImageButton(this);
        settingsButton.setImageResource(android.R.drawable.ic_menu_preferences);
        settingsButton.setBackgroundColor(0x00000000);
        settingsButton.setAlpha(0.7f);
        settingsButton.setContentDescription("Settings");
        settingsButton.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View view) {
                settingsPanel.show();
            }
        });

        FrameLayout.LayoutParams gearParams = new FrameLayout.LayoutParams(
                dp(52), dp(52), Gravity.TOP | Gravity.LEFT);
        gearParams.leftMargin = dp(12);
        gearParams.topMargin = dp(12);
        root.addView(settingsButton, gearParams);

        settingsPanel = new SettingsPanel(this, settings, new SettingsPanel.Listener() {
            @Override
            public void onSettingsChanged() {
                applySettings();
            }
        });
        root.addView(settingsPanel, matchParent());

        setContentView(root);

        applyNightFilter();
        mainHandler.postDelayed(nightTick, NIGHT_TICK_MS);

        receiver = new UsbReceiver(this);
        android.util.DisplayMetrics real = new android.util.DisplayMetrics();
        getWindowManager().getDefaultDisplay().getRealMetrics(real);
        receiver.setDisplaySize(Math.max(real.widthPixels, real.heightPixels),
                Math.min(real.widthPixels, real.heightPixels));
        applyNetwork();
        receiver.start();

        showIdle();
    }

    private static FrameLayout.LayoutParams matchParent() {
        return new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT);
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }

    // ------------------------------------------------------------------ video

    /** Switch to hardware video: transparent touch layer over the SurfaceView. */
    private void enterVideoMode(int width, int height) {
        videoMode = true;
        if (renderer != null) {
            renderer.setVideoMode(true, width, height);
        }
    }

    private void exitVideoMode() {
        videoMode = false;
        if (videoDecoder != null) {
            videoDecoder.reset();
        }
        if (renderer != null) {
            renderer.setVideoMode(false, 0, 0);
        }
        if (videoView != null) {
            videoView.setLayoutParams(matchParent());
        }
    }

    /** Place the video surface exactly where the picture should appear (FIT/FILL/STRETCH). */
    private void layoutVideoView(float left, float top, float right, float bottom) {
        if (!videoMode || videoView == null) {
            return;
        }

        FrameLayout.LayoutParams params = new FrameLayout.LayoutParams(
                Math.round(right - left), Math.round(bottom - top),
                Gravity.TOP | Gravity.LEFT);
        params.leftMargin = Math.round(left);
        params.topMargin = Math.round(top);
        videoView.setLayoutParams(params);
    }

    /** First picture is visible: leave the idle screen. */
    private void markStreaming() {
        if (destroyed || idleView == null || !isLinkUp()) {
            return;
        }

        if (connState != UsbReceiver.STATE_STREAMING) {
            connState = UsbReceiver.STATE_STREAMING;
            idleView.setState(UsbReceiver.STATE_STREAMING);
        }
        hideIdle();
    }

    private boolean isLinkUp() {
        int state = connState;
        return state == UsbReceiver.STATE_CONNECTED
                || state == UsbReceiver.STATE_STREAMING;
    }

    // ------------------------------------------------------------- full screen

    /**
     * Applies the current screen mode.
     * Window flags are only touched when they really change, because changing them
     * forces a re-layout (that was the idle-screen flicker).
     *
     * FULL puts the app's own window above the system bars (enterOverlay). The activity
     * underneath also asks the system to hide the bars, which is all that is left if the
     * overlay cannot be created.
     */
    private void applyFullscreen() {
        View decor = getWindow().getDecorView();
        boolean full = screenMode == SCREEN_FULL;

        if (full && !windowFullscreenSet) {
            getWindow().addFlags(WindowManager.LayoutParams.FLAG_FULLSCREEN);
            windowFullscreenSet = true;
        } else if (!full && windowFullscreenSet) {
            getWindow().clearFlags(WindowManager.LayoutParams.FLAG_FULLSCREEN);
            windowFullscreenSet = false;
        }

        if (full) {
            forceHideSystemUi();
            if (hasWindowFocus()) {
                enterOverlay();
            }
        } else {
            exitOverlay();
            mainHandler.removeCallbacks(rehideSystemUiRunnable);
            decor.setSystemUiVisibility(View.SYSTEM_UI_FLAG_VISIBLE);
        }
    }

    private WindowManager overlayManager() {
        return (WindowManager) getApplicationContext().getSystemService(Context.WINDOW_SERVICE);
    }

    /**
     * Why an overlay: Android before 4.4 cannot keep the system bars hidden. Every touch
     * brings the navigation bar back, it covers part of the picture and takes the touches
     * near it, so things at the bottom edge (the Windows taskbar) cannot be used.
     * Kiosk apps solve this by placing their own window above the bars. The bars may
     * still pop up underneath, but nobody can see or touch them.
     *
     * Needs  <uses-permission android:name="android.permission.SYSTEM_ALERT_WINDOW" />
     * in AndroidManifest.xml. Without it this fails and the flag-based hiding remains.
     */
    private void enterOverlay() {
        if (overlayActive || overlayUnavailable || destroyed || root == null
                || !(root.getParent() instanceof ViewGroup)) {
            return;
        }

        ViewGroup oldParent = (ViewGroup) root.getParent();
        Point size = new Point();
        getWindowManager().getDefaultDisplay().getRealSize(size);

        WindowManager.LayoutParams params = new WindowManager.LayoutParams(
                size.x, size.y,
                WindowManager.LayoutParams.TYPE_SYSTEM_ERROR,
                WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN
                        | WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS
                        | WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE
                        | WindowManager.LayoutParams.FLAG_FULLSCREEN
                        | WindowManager.LayoutParams.FLAG_HARDWARE_ACCELERATED,
                PixelFormat.TRANSLUCENT);
        params.gravity = Gravity.TOP | Gravity.LEFT;
        params.x = 0;
        params.y = 0;
        params.screenBrightness = dimmedNow
                ? 0.03f
                : WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_NONE;

        oldParent.removeView(root);
        try {
            overlayManager().addView(root, params);
            overlayActive = true;
        } catch (RuntimeException exception) {
            overlayUnavailable = true;
            setContentView(root);
            updateStatus("Full screen cover unavailable: add the SYSTEM_ALERT_WINDOW "
                    + "permission to AndroidManifest.xml");
        }
    }

    private void exitOverlay() {
        if (!overlayActive) {
            return;
        }
        overlayActive = false;   // first: touches go back to the activity path

        try {
            overlayManager().removeViewImmediate(root);
        } catch (RuntimeException ignored) {
        }
        if (!destroyed) {
            setContentView(root);
        }
    }

    private int fullscreenFlags() {
        int flags = View.SYSTEM_UI_FLAG_FULLSCREEN
                | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                | View.SYSTEM_UI_FLAG_LAYOUT_STABLE;

        if (Build.VERSION.SDK_INT >= 19) {
            flags |= View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY;
        }
        return flags;
    }

    /**
     * Ask the system to hide the bars of the activity window (the fallback when the
     * overlay is unavailable).
     *
     * Before Android 4.4 the system clears "hide navigation" on every touch, and it does
     * NOT change the flags the app has set. Setting the same flags again is therefore a
     * no-op and the bar stays on screen. Reporting a different value first, and the real
     * one a moment later, makes the system act on it.
     */
    private void forceHideSystemUi() {
        if (screenMode != SCREEN_FULL || destroyed) {
            return;
        }

        final View decor = getWindow().getDecorView();
        boolean navigationVisible = (decor.getWindowSystemUiVisibility()
                & View.SYSTEM_UI_FLAG_HIDE_NAVIGATION) == 0;

        if (Build.VERSION.SDK_INT >= 19 || overlayActive || !navigationVisible) {
            decor.setSystemUiVisibility(fullscreenFlags());
            return;
        }

        decor.setSystemUiVisibility(
                fullscreenFlags() & ~View.SYSTEM_UI_FLAG_HIDE_NAVIGATION);
        mainHandler.postDelayed(new Runnable() {
            @Override
            public void run() {
                if (!destroyed && screenMode == SCREEN_FULL) {
                    getWindow().getDecorView().setSystemUiVisibility(fullscreenFlags());
                }
            }
        }, 40);
    }

    private void scheduleHideSystemUi(long delayMs) {
        mainHandler.removeCallbacks(rehideSystemUiRunnable);
        mainHandler.postDelayed(rehideSystemUiRunnable, delayMs);
    }

    private void setScreenMode(int mode) {
        screenMode = mode;
        uiPrefs.edit().putInt("screen_mode", mode).apply();
        applyFullscreen();
        updateFullscreenLabel();

        if (idleView != null) {
            idleView.setSafeBottomFraction(
                    mode == SCREEN_FULL ? IDLE_MARGIN_FULLSCREEN : IDLE_MARGIN_WITH_BARS);
        }
    }

    private int nextScreenMode() {
        return screenMode == SCREEN_FULL ? SCREEN_NORMAL : SCREEN_FULL;
    }

    private void updateFullscreenLabel() {
        if (fullscreenLabel != null) {
            fullscreenLabel.setText(screenMode == SCREEN_FULL ? "Exit full screen" : "Full screen");
        }
    }

    // ---------------------------------------------------------------- settings

    private void applySettings() {
        if (renderer != null) {
            renderer.setScaleMode(settings.scaleMode);
        }
        applyNetwork();
        applyNightFilter();
        applyKeepAwake();
        if (idleView != null) {
            idleView.invalidate();
        }
    }

    private void applyNightFilter() {
        if (nightOverlay == null) {
            return;
        }

        int color = settings.nightOverlayColor(System.currentTimeMillis());
        if (color == lastOverlayColor) {
            return;
        }
        lastOverlayColor = color;

        if (color == 0) {
            nightOverlay.setVisibility(View.GONE);
        } else {
            nightOverlay.setBackgroundColor(color);
            nightOverlay.setVisibility(View.VISIBLE);
        }
    }

    private void applyKeepAwake() {
        boolean keep;
        switch (settings.keepAwake) {
            case AppSettings.AWAKE_ALWAYS:
                keep = true;
                break;
            case AppSettings.AWAKE_CONNECTED:
                keep = isLinkUp();
                break;
            default:
                keep = false;
                break;
        }

        if (keep) {
            getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        } else {
            getWindow().clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        }
    }

    private void applyBacklight(boolean dimmed) {
        dimmedNow = dimmed;
        float level = dimmed ? 0.03f : WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_NONE;

        WindowManager.LayoutParams lp = getWindow().getAttributes();
        lp.screenBrightness = level;
        getWindow().setAttributes(lp);

        if (overlayActive && root != null) {   // the overlay is the topmost window: it decides
            try {
                WindowManager.LayoutParams overlayParams =
                        (WindowManager.LayoutParams) root.getLayoutParams();
                overlayParams.screenBrightness = level;
                overlayManager().updateViewLayout(root, overlayParams);
            } catch (RuntimeException ignored) {
            }
        }
    }

    private void updateGear() {
        if (settingsButton == null) {
            return;
        }
        boolean show = idleShowing && (idleView == null || !idleView.isDimmed());
        settingsButton.setVisibility(show ? View.VISIBLE : View.GONE);
    }

    // -------------------------------------------------------------- idle / status

    private void showStatusBriefly() {
        if (statusView == null) {
            return;
        }
        mainHandler.removeCallbacks(fadeStatusRunnable);
        statusView.animate().cancel();
        statusView.setAlpha(1f);
        statusView.setVisibility(View.VISIBLE);
        mainHandler.postDelayed(fadeStatusRunnable, 2000);
    }

    private void showIdle() {
        if (idleView == null) {
            return;
        }
        idleShowing = true;
        idleView.animate().cancel();
        idleView.setAlpha(1f);
        idleView.setVisibility(View.VISIBLE);
        idleView.resetActivity();
        idleView.start();

        mainHandler.removeCallbacks(fadeStatusRunnable);
        statusView.animate().cancel();
        statusView.setVisibility(View.GONE);

        updateGear();
    }

    private void hideIdle() {
        if (idleView == null || !idleShowing) {
            return;
        }
        idleShowing = false;
        showStatusBriefly();

        idleView.resetActivity();
        updateGear();

        idleView.animate()
                .alpha(0f)
                .setDuration(400)
                .withEndAction(new Runnable() {
                    @Override
                    public void run() {
                        if (!idleShowing && idleView != null) {
                            idleView.stop();
                            idleView.setVisibility(View.GONE);
                        }
                    }
                });
    }

    // --------------------------------------------------------------- lifecycle

    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (hasFocus) {
            applyFullscreen();
        }
    }

    @Override
    public void onBackPressed() {
        if (settingsPanel != null && settingsPanel.isShowing()) {
            settingsPanel.hide();
            return;
        }
        super.onBackPressed();
    }

    @Override
    protected void onPause() {
        // A finger may still be down when we lose the screen: release it on
        // Windows too, otherwise the desktop is left with a stuck mouse button.
        edgeState = EDGE_NONE;
        heldDownValid = false;
        if (renderer != null) {
            renderer.cancelAllTouches();
        }

        // Never leave a window above the system bars when another app is in front.
        exitOverlay();

        if (idleView != null) {
            idleView.stop();
        }
        super.onPause();
    }

    @Override
    protected void onResume() {
        super.onResume();
        applyFullscreen();
        applyNightFilter();
        if (idleView != null && idleShowing) {
            idleView.start();
        }
    }

    private void releaseFrame(Bitmap frame) {
        if (frame == null || frame.isRecycled()) {
            return;
        }

        if (receiver != null) {
            receiver.releaseBitmap(frame);
        } else {
            frame.recycle();
        }
    }

    // ------------------------------------------------------------ exit overlay

    private TextView menuLabel(String text, int gravity) {
        TextView label = new TextView(this);
        label.setText(text);
        label.setTextColor(0xffffffff);
        label.setTextSize(16);
        label.setGravity(gravity);
        label.setPadding(dp(20), 0, dp(20), 0);
        label.setClickable(true);
        return label;
    }

    private void createExitOverlay() {
        exitOverlay = new FrameLayout(this);
        exitOverlay.setBackgroundColor(0xdd202020);
        // Consume touches on empty parts of the bar so they never reach the desktop.
        exitOverlay.setClickable(true);
        exitOverlay.setVisibility(View.GONE);

        // Left: Settings.
        TextView settingsLabel = menuLabel("Settings", Gravity.CENTER_VERTICAL);
        settingsLabel.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View view) {
                hideExitOverlay();
                settingsPanel.show();
            }
        });
        exitOverlay.addView(settingsLabel, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.WRAP_CONTENT,
                FrameLayout.LayoutParams.MATCH_PARENT,
                Gravity.LEFT | Gravity.CENTER_VERTICAL));

        // Center: Full screen toggle.
        fullscreenLabel = menuLabel("", Gravity.CENTER);
        fullscreenLabel.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View view) {
                hideExitOverlay();
                setScreenMode(nextScreenMode());
            }
        });
        updateFullscreenLabel();
        exitOverlay.addView(fullscreenLabel, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.WRAP_CONTENT,
                FrameLayout.LayoutParams.MATCH_PARENT,
                Gravity.CENTER));

        // Right: Exit.
        ImageButton exitButton = new ImageButton(this);
        exitButton.setImageResource(android.R.drawable.ic_menu_close_clear_cancel);
        exitButton.setBackgroundColor(0x00000000);
        exitButton.setContentDescription("Exit application");
        exitButton.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View view) {
                finish();
            }
        });

        FrameLayout.LayoutParams buttonParams = new FrameLayout.LayoutParams(
                dp(48), dp(48), Gravity.RIGHT | Gravity.CENTER_VERTICAL);
        buttonParams.rightMargin = dp(12);
        exitOverlay.addView(exitButton, buttonParams);

        TextView exitLabel = new TextView(this);
        exitLabel.setText("Exit");
        exitLabel.setTextColor(0xffffffff);
        exitLabel.setTextSize(16);
        exitLabel.setGravity(Gravity.CENTER_VERTICAL);

        FrameLayout.LayoutParams labelParams = new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.WRAP_CONTENT,
                FrameLayout.LayoutParams.MATCH_PARENT,
                Gravity.RIGHT | Gravity.CENTER_VERTICAL);
        labelParams.rightMargin = dp(64);
        exitOverlay.addView(exitLabel, labelParams);

        root.addView(exitOverlay, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT, dp(56), Gravity.TOP));
    }

    private void showExitOverlay() {
        if (exitOverlay == null) {
            return;
        }

        updateFullscreenLabel();
        mainHandler.removeCallbacks(hideOverlayRunnable);

        exitOverlay.animate().cancel();
        exitOverlay.setAlpha(1.0f);
        exitOverlay.setVisibility(View.VISIBLE);

        mainHandler.postDelayed(hideOverlayRunnable, OVERLAY_TIMEOUT);
    }

    private void hideExitOverlay() {
        mainHandler.removeCallbacks(hideOverlayRunnable);

        if (exitOverlay == null || exitOverlay.getVisibility() != View.VISIBLE) {
            return;
        }

        exitOverlay.animate().cancel();
        exitOverlay.animate()
                .alpha(0.0f)
                .setDuration(450)
                .withEndAction(new Runnable() {
                    @Override
                    public void run() {
                        if (exitOverlay != null) {
                            exitOverlay.setVisibility(View.GONE);
                            exitOverlay.setAlpha(1.0f);
                        }
                    }
                });
    }

    private boolean overlayVisible() {
        return exitOverlay != null && exitOverlay.getVisibility() == View.VISIBLE;
    }

    // ------------------------------------------------------------------- touch

    // Y relative to the app's own content area, so the top-edge swipe keeps
    // working when a system bar is visible above it.
    private float contentY(MotionEvent event) {
        if (root == null) {
            return event.getY();
        }
        int[] loc = new int[2];
        root.getLocationOnScreen(loc);
        return event.getRawY() - loc[1];
    }

    /** Called by FrameRenderer for every accepted touch; forwards it to Windows. */
    private void handleRendererTouch(int action, int pointerId, float x, float y) {
        if (receiver == null || !isLinkUp() || !touchAllowed) {
            return;
        }

        switch (edgeState) {
            case EDGE_SWIPE:
                return; // menu gesture: keep it away from the desktop

            case EDGE_HOLD:
                if (action == FrameRenderer.TOUCH_DOWN && !heldDownValid) {
                    heldPointerId = pointerId;
                    heldX = x;
                    heldY = y;
                    heldDownValid = true;
                }
                return;

            default:
                receiver.sendTouchEvent(action, pointerId, x, y);
        }
    }

    /** The touch turned out not to be a menu swipe: send the DOWN we held back. */
    private void releaseEdgeHold() {
        edgeState = EDGE_NONE;

        if (heldDownValid && receiver != null && isLinkUp()) {
            receiver.sendTouchEvent(
                    FrameRenderer.TOUCH_DOWN, heldPointerId, heldX, heldY);
        }
        heldDownValid = false;
    }

    @Override
    public boolean dispatchTouchEvent(MotionEvent event) {
        if (overlayActive) {
            return super.dispatchTouchEvent(event);   // the overlay is on top; nothing real arrives here
        }
        return processTouch(event, activityTarget);
    }

    private boolean processTouch(MotionEvent event, TouchTarget target) {
        int action = event.getActionMasked();

        switch (action) {
            case MotionEvent.ACTION_DOWN:
                if (idleView != null) {
                    idleView.wake();
                }
                swipeStartX = event.getRawX();
                swipeStartY = contentY(event);
                heldDownValid = false;
                edgeState = (swipeStartY <= topEdgePx
                        && !overlayVisible()
                        && (settingsPanel == null || !settingsPanel.isShowing()))
                        ? EDGE_HOLD : EDGE_NONE;
                break;

            case MotionEvent.ACTION_POINTER_DOWN:
                // A second finger means this is a real touch, not a menu swipe.
                if (edgeState == EDGE_HOLD) {
                    releaseEdgeHold();
                }
                break;

            case MotionEvent.ACTION_MOVE:
                if (edgeState == EDGE_HOLD) {
                    float dy = contentY(event) - swipeStartY;
                    float dx = Math.abs(event.getRawX() - swipeStartX);

                    if (dy >= swipeThresholdPx && dy > dx) {
                        edgeState = EDGE_SWIPE;
                        heldDownValid = false;
                        showExitOverlay();
                    } else if (dx > edgeSlopPx || dy < -edgeSlopPx
                            || (dy > edgeSlopPx && dy <= dx)) {
                        releaseEdgeHold();
                    }
                }
                break;

            case MotionEvent.ACTION_UP:
                // Finger lifted without a swipe: it was a tap at the top edge.
                if (edgeState == EDGE_HOLD) {
                    releaseEdgeHold();
                }
                break;

            default:
                break;
        }

        boolean handled = target.dispatch(event);

        // Android 4.x: a touch brings the navigation bar back. Look again once the finger
        // is up (the system listener below is not always called) and hide it if needed.
        if (action == MotionEvent.ACTION_UP && screenMode == SCREEN_FULL
                && !overlayActive && Build.VERSION.SDK_INT < 19
                && (getWindow().getDecorView().getWindowSystemUiVisibility()
                & View.SYSTEM_UI_FLAG_HIDE_NAVIGATION) == 0) {
            scheduleHideSystemUi(120);
        }

        if (action == MotionEvent.ACTION_UP || action == MotionEvent.ACTION_CANCEL) {
            edgeState = EDGE_NONE;
            heldDownValid = false;

            if (idleView != null) {
                idleView.clearSwallow();
            }
        }

        return handled;
    }

    // ------------------------------------------------------- UsbReceiver.Listener

    @Override
    public void onStatus(final String status) {
        updateStatus(withNetworkInfo(status));
    }

    @Override
    public void onConnectionState(final int state) {
        connState = state;

        if (state == UsbReceiver.STATE_CONNECTED) {
            touchAllowed = true;   // until the PC says otherwise (an older PC program never will)
        }

        if (state != UsbReceiver.STATE_CONNECTED
                && state != UsbReceiver.STATE_STREAMING
                && videoDecoder != null) {
            videoDecoder.reset();
        }

        mainHandler.post(new Runnable() {
            @Override
            public void run() {
                if (destroyed || idleView == null) {
                    return;
                }

                // The link dropped: make sure no finger is left "down" on the desktop.
                if (state != UsbReceiver.STATE_CONNECTED
                        && state != UsbReceiver.STATE_STREAMING
                        && renderer != null) {
                    renderer.cancelAllTouches();
                }

                idleView.setState(state);
                applyKeepAwake();
                showIdle();
            }
        });
    }

    @Override
    public void onVideoConfig(final int width, final int height, byte[] sps, byte[] pps) {
        mainHandler.post(new Runnable() {
            @Override
            public void run() {
                if (!destroyed) {
                    enterVideoMode(width, height);
                }
            }
        });

        // Runs on the network thread, so the decoder is ready before the first IDR is read.
        videoDecoder.onConfig(width, height, sps, pps);
    }

    @Override
    public void onControl(int code, int value) {
        if (code == 1) {   // touch input on/off, chosen in the PC tray
            boolean allowed = value != 0;
            boolean changed = allowed != touchAllowed;
            touchAllowed = allowed;

            if (changed || !allowed) {
                updateStatus(allowed ? "Touch on" : "Touch off (view only)");
            }
        }
    }

    @Override
    public void onVideoPacket(byte[] accessUnit, boolean keyframe) {
        videoDecoder.submit(accessUnit, keyframe);
    }

    @Override
    public void onFrame(final Bitmap frame) {
        if (frame == null || frame.isRecycled()) {
            return;
        }

        synchronized (frameLock) {
            if (destroyed) {
                releaseFrame(frame);
                return;
            }

            if (pendingFrame != null && pendingFrame != frame
                    && !pendingFrame.isRecycled()) {
                releaseFrame(pendingFrame);
            }

            pendingFrame = frame;

            if (!frameUpdatePosted) {
                frameUpdatePosted = true;
                mainHandler.post(frameUpdateRunnable);
            }
        }
    }

    @Override
    public void onError(final String message, Exception exception) {
        updateStatus(message);
    }

    @Override
    protected void onDestroy() {
        destroyed = true;

        try {
            if (wifiLock != null && wifiLock.isHeld()) {
                wifiLock.release();
            }
        } catch (RuntimeException ignored) {
        }
        wifiLock = null;

        if (overlayActive) {
            overlayActive = false;
            try {
                overlayManager().removeViewImmediate(root);
            } catch (RuntimeException ignored) {
            }
        }

        mainHandler.removeCallbacksAndMessages(null);

        if (idleView != null) {
            idleView.stop();
        }

        if (receiver != null) {
            receiver.stop();
            receiver = null;
        }

        if (videoDecoder != null) {
            videoDecoder.release();
        }

        synchronized (frameLock) {
            if (pendingFrame != null && !pendingFrame.isRecycled()) {
                releaseFrame(pendingFrame);
            }
            pendingFrame = null;
        }

        if (renderer != null) {
            renderer.shutdown();
            renderer = null;
        }

        super.onDestroy();
    }

    // ------------------------------------------------------------ Wi-Fi mode

    /** Tells the receiver whether Wi-Fi connections are allowed and keeps the Wi-Fi radio awake. */
    private void applyNetwork() {
        boolean on = settings.wifiEnabled;
        if (on) {
            settings.ensurePin();
        }
        UsbReceiver r = receiver;
        if (r != null) {
            r.setNetworkAccess(on, settings.wifiPin);
        }
        try {
            if (on && wifiLock == null) {
                WifiManager wm = (WifiManager) getApplicationContext().getSystemService(Context.WIFI_SERVICE);
                if (wm != null) {
                    // Without this the Wi-Fi chip naps between packets and adds jumps of latency.
                    wifiLock = wm.createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "P280Display");
                    wifiLock.setReferenceCounted(false);
                    wifiLock.acquire();
                }
            } else if (!on && wifiLock != null) {
                if (wifiLock.isHeld()) {
                    wifiLock.release();
                }
                wifiLock = null;
            }
        } catch (RuntimeException ignored) {
        }
        if (connState == UsbReceiver.STATE_WAITING) {
            updateStatus(withNetworkInfo("Waiting for Windows..."));
        }
    }

    /** "Waiting for Windows...  Wi-Fi 192.168.1.23  PIN 482913" when Wi-Fi mode is on. */
    private String withNetworkInfo(String status) {
        if (settings == null || !settings.wifiEnabled || status == null
                || !status.startsWith("Waiting")) {
            return status;
        }
        StringBuilder addresses = new StringBuilder();
        try {
            for (NetworkInterface face : Collections.list(NetworkInterface.getNetworkInterfaces())) {
                if (!face.isUp() || face.isLoopback()) {
                    continue;
                }
                for (InetAddress address : Collections.list(face.getInetAddresses())) {
                    if (address instanceof Inet4Address && !address.isLoopbackAddress()) {
                        if (addresses.length() > 0) {
                            addresses.append(", ");
                        }
                        addresses.append(address.getHostAddress());
                    }
                }
            }
        } catch (Exception ignored) {
        }
        String where = addresses.length() > 0 ? addresses.toString() : "not on a network";
        return status + "   Wi-Fi " + where + "   PIN " + settings.wifiPin;
    }

    private void updateStatus(final String status) {
        if (destroyed) {
            return;
        }

        mainHandler.post(new Runnable() {
            @Override
            public void run() {
                if (!destroyed && statusView != null) {
                    statusView.setText(status);
                    if (!idleShowing) {
                        showStatusBriefly();
                    }
                    if (idleView != null) {
                        idleView.setStatus(status);
                    }
                }
            }
        });
    }
}