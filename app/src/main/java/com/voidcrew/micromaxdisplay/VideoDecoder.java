package com.voidcrew.micromaxdisplay;

import android.media.MediaCodec;
import android.media.MediaFormat;
import android.util.Log;
import android.view.Surface;

import java.nio.ByteBuffer;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.BlockingQueue;
import java.util.concurrent.TimeUnit;

/**
 * Hardware H.264 decoder that renders straight to a Surface.
 *
 * The decoder runs only while it has BOTH a valid Surface and a stream
 * config (SPS/PPS), so it survives the activity pausing/resuming: when the
 * Surface comes back it restarts and asks the PC for a keyframe.
 */
public final class VideoDecoder {

    public interface Listener {
        void onFirstFrame();               // first picture is on screen
        void onNeedKeyframe();             // ask the PC for an IDR
        void onStats(float fps, float avgLatencyMs, int dropped);   // every ~2 s
        void onDecoderError(String message);
    }

    private static final String TAG = "VideoDecoder";
    private static final String MIME = "video/avc";

    private static final int QUEUE_CAPACITY = 6;          // ~200 ms at 30 fps
    private static final long INPUT_TIMEOUT_US = 10000;
    private static final long KEYFRAME_REQUEST_GAP_MS = 500;

    private static final class Unit {
        final byte[] data;
        final long arrivalUs;   // used as the presentation time, to measure decoder latency

        Unit(byte[] data, long arrivalUs) {
            this.data = data;
            this.arrivalUs = arrivalUs;
        }
    }

    private final Listener listener;
    private final BlockingQueue<Unit> queue = new ArrayBlockingQueue<Unit>(QUEUE_CAPACITY);
    private final Object lock = new Object();

    // Guarded by lock.
    private Surface surface;
    private boolean haveConfig;
    private int width;
    private int height;
    private byte[] sps;
    private byte[] pps;
    private MediaCodec codec;
    private Thread thread;

    private volatile boolean running;
    private volatile boolean needKeyframe = true;
    private volatile boolean firstFrameReported;
    private volatile long lastKeyframeRequestMs;

    // Statistics (decoder thread only).
    private int framesShown;
    private int framesDropped;

    public VideoDecoder(Listener listener) {
        this.listener = listener;
    }

    // ------------------------------------------------------------ lifecycle

    public void setSurface(Surface newSurface) {
        synchronized (lock) {
            surface = newSurface;
            restartLocked();
        }
    }

    public void clearSurface() {
        synchronized (lock) {
            surface = null;
            stopLocked();
        }
    }

    public void onConfig(int w, int h, byte[] spsData, byte[] ppsData) {
        synchronized (lock) {
            width = w;
            height = h;
            sps = spsData;
            pps = ppsData;
            haveConfig = true;
            restartLocked();
        }
    }

    /** Connection dropped: forget queued data and wait for a keyframe. */
    public void reset() {
        queue.clear();
        needKeyframe = true;
        firstFrameReported = false;
    }

    public void release() {
        synchronized (lock) {
            surface = null;
            haveConfig = false;
            stopLocked();
        }
    }

    private void restartLocked() {
        stopLocked();
        if (haveConfig && surface != null && surface.isValid()) {
            startLocked();
        }
    }

    private void startLocked() {
        try {
            MediaFormat format = MediaFormat.createVideoFormat(MIME, width, height);
            format.setByteBuffer("csd-0", ByteBuffer.wrap(sps));
            format.setByteBuffer("csd-1", ByteBuffer.wrap(pps));
            format.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, width * height);

            MediaCodec created = MediaCodec.createDecoderByType(MIME);
            try {
                created.configure(format, surface, null, 0);
                created.start();
            } catch (RuntimeException exception) {
                created.release();
                throw exception;
            }
            codec = created;

        } catch (Exception exception) {
            Log.e(TAG, "Unable to start decoder", exception);
            listener.onDecoderError("Video decoder failed: " + exception.getMessage());
            return;
        }

        queue.clear();
        needKeyframe = true;
        firstFrameReported = false;
        framesShown = 0;
        framesDropped = 0;
        running = true;

        final MediaCodec active = codec;
        thread = new Thread(new Runnable() {
            @Override
            public void run() {
                decodeLoop(active);
            }
        }, "VideoDecoder");
        thread.start();

        // The PC may have already sent a keyframe we could not use.
        requestKeyframe();
        Log.i(TAG, "Decoder started " + width + "x" + height);
    }

    private void stopLocked() {
        running = false;

        Thread t = thread;
        thread = null;
        if (t != null) {
            t.interrupt();
            try {
                t.join(1000);
            } catch (InterruptedException exception) {
                Thread.currentThread().interrupt();
            }
        }

        MediaCodec c = codec;
        codec = null;
        if (c != null) {
            try {
                c.stop();
            } catch (Exception ignored) {
            }
            try {
                c.release();
            } catch (Exception ignored) {
            }
        }

        queue.clear();
    }

    // ---------------------------------------------------------------- input

    /** Called from the network thread for every access unit. */
    public void submit(byte[] accessUnit, boolean keyframe) {
        if (!running) {
            return;
        }

        if (needKeyframe) {
            if (!keyframe) {
                requestKeyframe();   // rate limited
                return;
            }
            queue.clear();           // anything older than this IDR is useless
            needKeyframe = false;
        }

        if (!queue.offer(new Unit(accessUnit, System.nanoTime() / 1000L))) {
            // Decoder is behind. Drop everything and resync on the next IDR
            // rather than letting latency grow.
            queue.clear();
            framesDropped++;
            needKeyframe = true;
            requestKeyframe();
        }
    }

    private void requestKeyframe() {
        long now = System.currentTimeMillis();
        if (now - lastKeyframeRequestMs >= KEYFRAME_REQUEST_GAP_MS) {
            lastKeyframeRequestMs = now;
            listener.onNeedKeyframe();
        }
    }

    // --------------------------------------------------------------- decode

    private void decodeLoop(MediaCodec c) {
        ByteBuffer[] inputBuffers = c.getInputBuffers();
        MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
        long statsStart = System.nanoTime();
        long latencySumUs = 0;
        long latencyMaxUs = 0;
        int latencyCount = 0;

        try {
            while (running) {
                Unit unit = queue.poll(4, TimeUnit.MILLISECONDS);

                if (unit != null) {
                    int index = c.dequeueInputBuffer(INPUT_TIMEOUT_US);

                    if (index >= 0) {
                        ByteBuffer buffer = inputBuffers[index];
                        buffer.clear();

                        if (unit.data.length <= buffer.capacity()) {
                            buffer.put(unit.data);
                            c.queueInputBuffer(index, 0, unit.data.length,
                                    unit.arrivalUs, 0);
                        } else {
                            c.queueInputBuffer(index, 0, 0, 0, 0);
                            needKeyframe = true;
                            requestKeyframe();
                        }
                    } else {
                        // No free input buffer: the decoder is stalled.
                        framesDropped++;
                        needKeyframe = true;
                        requestKeyframe();
                    }
                }

                for (;;) {
                    int out = c.dequeueOutputBuffer(info, 0);

                    if (out >= 0) {
                        boolean endOfStream =
                                (info.flags & MediaCodec.BUFFER_FLAG_END_OF_STREAM) != 0;
                        c.releaseOutputBuffer(out, !endOfStream); // render immediately
                        framesShown++;

                        // Time from "packet arrived" to "picture handed to the screen".
                        long latencyUs = System.nanoTime() / 1000L - info.presentationTimeUs;
                        if (latencyUs >= 0 && latencyUs < 10000000L) {
                            latencySumUs += latencyUs;
                            latencyCount++;
                            if (latencyUs > latencyMaxUs) {
                                latencyMaxUs = latencyUs;
                            }
                        }

                        if (!firstFrameReported) {
                            firstFrameReported = true;
                            listener.onFirstFrame();
                        }
                    } else if (out == MediaCodec.INFO_OUTPUT_BUFFERS_CHANGED) {
                        c.getOutputBuffers();
                    } else if (out == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                        Log.i(TAG, "Output format: " + c.getOutputFormat());
                    } else {
                        break; // INFO_TRY_AGAIN_LATER
                    }
                }

                long now = System.nanoTime();
                if (now - statsStart >= 2000000000L) {
                    float fps = framesShown * 1000000000f / (now - statsStart);
                    float avgMs = latencyCount > 0 ? latencySumUs / (float) latencyCount / 1000f : 0f;

                    Log.i(TAG, "Decode: " + Math.round(fps)
                            + " FPS | dropped/resync: " + framesDropped
                            + " | in-decoder latency avg " + Math.round(avgMs)
                            + " ms, max " + (latencyMaxUs / 1000) + " ms");
                    listener.onStats(fps, avgMs, framesDropped);
                    framesShown = 0;
                    framesDropped = 0;
                    latencySumUs = 0;
                    latencyMaxUs = 0;
                    latencyCount = 0;
                    statsStart = now;
                }
            }

        } catch (InterruptedException ignored) {
            // stopLocked() asked us to exit

        } catch (IllegalStateException exception) {
            if (running) {
                Log.e(TAG, "Decoder stopped unexpectedly", exception);
                listener.onDecoderError("Video decoder error");
            }
        }
    }
}