package com.voidcrew.micromaxdisplay;

import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.util.Log;

import java.io.BufferedInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.net.ServerSocket;
import java.net.Socket;
import java.net.SocketException;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Locale;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.BlockingQueue;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;

import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;

public final class UsbReceiver {

    public static final int PORT = 27183;

    private static final String TAG = "UsbReceiver";
    private static final int MAX_PACKET_SIZE = 4 * 1024 * 1024;

    // PC -> tablet: length:u32 | type:u8 | flags:u8 | reserved:u16 | payload (big-endian)
    private static final int HEADER_SIZE = 8;
    private static final int PKT_CONFIG = 1;   // w:u16 h:u16 spsLen:u16 ppsLen:u16 | SPS | PPS
    private static final int PKT_H264 = 2;     // one Annex-B access unit
    private static final int PKT_JPEG = 3;     // one JPEG image
    private static final int PKT_PING = 4;     // seq:u32, answered with TOUCH_PONG (link latency probe)
    private static final int PKT_CONTROL = 5;  // code:u8 value:u8 - settings decided on the PC
    private static final int FLAG_KEYFRAME = 1;

    // Tablet -> PC: 16 bytes, big-endian.
    // TCH1 | action:u8 | pointerId:u8 | reserved:u16 | x:f32 | y:f32
    public static final int TOUCH_HELLO = 0;
    public static final int TOUCH_DOWN = 1;
    public static final int TOUCH_MOVE = 2;
    public static final int TOUCH_UP = 3;
    public static final int TOUCH_CANCEL = 4;
    public static final int TOUCH_KEYFRAME = 5; // ask the PC for a fresh keyframe
    public static final int TOUCH_PING = 6;     // keep-alive: lets the PC detect a dead tablet
    public static final int TOUCH_PONG = 7;     // reply to PKT_PING, x = sequence number
    public static final int TOUCH_STATS = 8;    // decoder stats for the PC's log: x = latency ms, y = FPS

    // The PC streams continuously (it repeats frames even on a static screen),
    // so 6 s of silence means the cable or the PC program is gone.
    private static final int RX_TIMEOUT_MS = 6000;
    private static final long PING_INTERVAL_MS = 1000;

    private static final int TOUCH_PACKET_SIZE = 16;

    private static final int PKT_AUTH = 6;            // Wi-Fi mode: HMAC-SHA256(PIN, challenge)
    private static final int AUTH_TIMEOUT_MS = 4000;
    private static final int MAX_PIN_FAILURES = 5;
    private static final long LOCKOUT_MS = 60000;

    public static final int STATE_STARTING = 0;
    public static final int STATE_WAITING = 1;
    public static final int STATE_CONNECTED = 2;
    public static final int STATE_STREAMING = 3;
    public static final int STATE_LOST = 4;
    public static final int STATE_ERROR = 5;

    public interface Listener {
        void onStatus(String status);
        void onFrame(Bitmap frame);                       // JPEG path
        void onVideoConfig(int width, int height, byte[] sps, byte[] pps);
        void onVideoPacket(byte[] accessUnit, boolean keyframe);
        void onControl(int code, int value);              // code 1: touch input on (1) / off (0)
        void onError(String message, Exception exception);
        void onConnectionState(int state);
    }

    private final Listener listener;
    private final Object decodeLock = new Object();

    private volatile boolean running;

    private ServerSocket serverSocket;
    private Socket clientSocket;

    private Thread receiverThread;
    private Thread decoderThread;
    private volatile Thread touchWriterThread;
    private volatile Socket touchSocket;
    private volatile int displayWidth;
    private volatile int displayHeight;
    private volatile boolean networkEnabled;
    private volatile String networkPin = "";
    private int pinFailures;
    private long lockedUntil;
    private final SecureRandom random = new SecureRandom();

    private final BlockingQueue<byte[]> touchQueue =
            new ArrayBlockingQueue<byte[]>(128);

    // JPEG path, one-slot queue: only the newest compressed frame is kept.
    private byte[] latestJpeg;

    private final AtomicInteger receivedFrames = new AtomicInteger();
    private final AtomicInteger decodedFrames = new AtomicInteger();
    private final AtomicInteger replacedFrames = new AtomicInteger();
    private final AtomicLong decodeTimeNanos = new AtomicLong();

    private final BitmapFactory.Options decodeOptions = new BitmapFactory.Options();

    private final Object bitmapPoolLock = new Object();
    private final ArrayList<Bitmap> bitmapPool = new ArrayList<Bitmap>();
    private static final int MAX_BITMAP_POOL_SIZE = 3;

    public UsbReceiver(Listener listener) {
        this.listener = listener;

        decodeOptions.inPreferredConfig = Bitmap.Config.RGB_565;
        decodeOptions.inDither = false;
        decodeOptions.inSampleSize = 1;
        decodeOptions.inMutable = true;
        decodeOptions.inTempStorage = new byte[16 * 1024];
    }

    // ----------------------------------------------------------- bitmap pool

    private Bitmap acquireBitmap() {
        synchronized (bitmapPoolLock) {
            int size = bitmapPool.size();
            return size == 0 ? null : bitmapPool.remove(size - 1);
        }
    }

    public void releaseBitmap(Bitmap bitmap) {
        if (bitmap == null || bitmap.isRecycled()) {
            return;
        }

        synchronized (bitmapPoolLock) {
            if (!running || bitmapPool.size() >= MAX_BITMAP_POOL_SIZE) {
                bitmap.recycle();
                return;
            }
            bitmapPool.add(bitmap);
        }
    }

    private void clearBitmapPool() {
        synchronized (bitmapPoolLock) {
            for (int i = 0; i < bitmapPool.size(); i++) {
                Bitmap bitmap = bitmapPool.get(i);
                if (bitmap != null && !bitmap.isRecycled()) {
                    bitmap.recycle();
                }
            }
            bitmapPool.clear();
        }
    }

    /** Screen size (landscape) reported to the PC in the HELLO packet, so it can match it. */
    public void setDisplaySize(int width, int height) {
        displayWidth = width;
        displayHeight = height;
    }

    // ------------------------------------------------------------- lifecycle

    public synchronized void start() {
        if (running) {
            return;
        }
        running = true;

        decoderThread = new Thread(new Runnable() {
            @Override
            public void run() {
                jpegDecodeLoop();
            }
        }, "JpegDecoder");

        receiverThread = new Thread(new Runnable() {
            @Override
            public void run() {
                runServer();
            }
        }, "UsbReceiver");

        decoderThread.start();
        receiverThread.start();
    }

    public void stop() {
        running = false;

        synchronized (decodeLock) {
            latestJpeg = null;
            decodeLock.notifyAll();
        }

        stopTouchWriter();
        closeClient();
        closeServer();

        Thread receiver;
        Thread decoder;

        synchronized (this) {
            receiver = receiverThread;
            decoder = decoderThread;
            receiverThread = null;
            decoderThread = null;
        }

        if (receiver != null) {
            receiver.interrupt();
        }
        if (decoder != null) {
            decoder.interrupt();
        }
        clearBitmapPool();
    }

    private void runServer() {
        try {
            serverSocket = new ServerSocket(PORT);
            listener.onStatus("Listening on port " + PORT);

            while (running) {
                listener.onConnectionState(STATE_WAITING);
                listener.onStatus("Waiting for Windows...");

                boolean wasConnected = false;

                try {
                    clientSocket = serverSocket.accept();
                    clientSocket.setTcpNoDelay(true);
                    clientSocket.setSoTimeout(RX_TIMEOUT_MS);

                    // adb forward arrives from this tablet itself; anything else (Wi-Fi) needs the PIN.
                    if (!clientSocket.getInetAddress().isLoopbackAddress()
                            && !authenticate(clientSocket)) {
                        continue;                    // the finally block closes the socket
                    }

                    wasConnected = true;
                    listener.onConnectionState(STATE_CONNECTED);
                    listener.onStatus("Windows connected");

                    startTouchWriter(clientSocket);
                    receivePackets(clientSocket);

                } catch (SocketException exception) {
                    if (running) {
                        listener.onError("Receiver socket error", exception);
                    }
                } catch (IOException exception) {
                    if (running) {
                        listener.onError("Connection error", exception);
                    }
                } finally {
                    closeClient();
                }

                if (running && wasConnected) {
                    listener.onConnectionState(STATE_LOST);
                    listener.onStatus("Connection lost");

                    try {
                        Thread.sleep(1500); // let "Connection lost" be visible briefly
                    } catch (InterruptedException ignored) {
                    }
                }
            }

        } catch (IOException exception) {
            if (running) {
                listener.onConnectionState(STATE_ERROR);
                listener.onError("Unable to listen on port " + PORT, exception);
            }

        } finally {
            closeClient();
            closeServer();
            running = false;

            synchronized (decodeLock) {
                decodeLock.notifyAll();
            }
        }
    }

    // ------------------------------------------------------------ Wi-Fi access

    /**
     * Wi-Fi mode (for when USB debugging is off). Connections that come from this tablet
     * itself (adb forward) are trusted. Every other connection must prove it knows the PIN
     * before anything else happens. The PIN is never sent: the tablet sends a random
     * challenge and the PC answers with HMAC-SHA256(PIN, challenge).
     */
    public void setNetworkAccess(boolean enabled, String pin) {
        networkEnabled = enabled;
        networkPin = pin == null ? "" : pin;
    }

    private static byte[] authReply(int status) {
        // Answer to the PC's proof: "AUTH" + status (0 = accepted, 1 = wrong PIN)
        return new byte[]{'A', 'U', 'T', 'H', (byte) status};
    }

    private boolean authenticate(Socket socket) {
        try {
            String pin = networkPin;
            if (!networkEnabled || pin.length() == 0) {
                return false;                           // Wi-Fi is switched off: no answer at all
            }

            socket.setSoTimeout(AUTH_TIMEOUT_MS);
            InputStream in = socket.getInputStream();    // unbuffered: nothing may be read ahead
            OutputStream out = socket.getOutputStream();

            if (System.currentTimeMillis() < lockedUntil) {
                // Same size as a challenge, so the PC reads it the same way: "LOCK" + 16 zero bytes.
                byte[] locked = new byte[20];
                locked[0] = 'L';
                locked[1] = 'O';
                locked[2] = 'C';
                locked[3] = 'K';
                out.write(locked);
                out.flush();
                return false;
            }

            byte[] challenge = new byte[20];
            challenge[0] = 'A';
            challenge[1] = 'U';
            challenge[2] = 'T';
            challenge[3] = 'H';
            byte[] nonce = new byte[16];
            random.nextBytes(nonce);
            System.arraycopy(nonce, 0, challenge, 4, 16);
            out.write(challenge);
            out.flush();

            byte[] header = new byte[HEADER_SIZE];
            if (!readFully(in, header, 0, HEADER_SIZE)) {
                return false;
            }
            int size = ((header[0] & 0xff) << 24) | ((header[1] & 0xff) << 16)
                    | ((header[2] & 0xff) << 8) | (header[3] & 0xff);
            if ((header[4] & 0xff) != PKT_AUTH || size != 32) {
                return false;
            }
            byte[] proof = new byte[32];
            if (!readFully(in, proof, 0, 32)) {
                return false;
            }

            Mac mac = Mac.getInstance("HmacSHA256");
            mac.init(new SecretKeySpec(pin.getBytes("UTF-8"), "HmacSHA256"));
            boolean ok = MessageDigest.isEqual(mac.doFinal(nonce), proof);

            out.write(authReply(ok ? 0 : 1));
            out.flush();

            if (ok) {
                pinFailures = 0;
                socket.setSoTimeout(RX_TIMEOUT_MS);
                return true;
            }
            pinFailures++;
            if (pinFailures >= MAX_PIN_FAILURES) {
                pinFailures = 0;
                lockedUntil = System.currentTimeMillis() + LOCKOUT_MS;
            }
            return false;

        } catch (IOException exception) {
            return false;
        } catch (GeneralSecurityException exception) {
            return false;
        }
    }

    // ------------------------------------------------------------- receiving

    private void receivePackets(Socket socket) throws IOException {
        InputStream input = new BufferedInputStream(socket.getInputStream(), 64 * 1024);
        byte[] header = new byte[HEADER_SIZE];

        while (running && !socket.isClosed()) {

            if (!readFully(input, header, 0, HEADER_SIZE)) {
                return;
            }

            int size = ((header[0] & 0xff) << 24)
                    | ((header[1] & 0xff) << 16)
                    | ((header[2] & 0xff) << 8)
                    | (header[3] & 0xff);
            int type = header[4] & 0xff;
            int flags = header[5] & 0xff;

            if (size <= 0 || size > MAX_PACKET_SIZE) {
                throw new IOException("Invalid packet size: " + size);
            }

            byte[] payload = new byte[size];
            if (!readFully(input, payload, 0, size)) {
                return;
            }

            switch (type) {
                case PKT_CONFIG:
                    handleConfig(payload);
                    break;

                case PKT_H264:
                    receivedFrames.incrementAndGet();
                    listener.onVideoPacket(payload, (flags & FLAG_KEYFRAME) != 0);
                    break;

                case PKT_CONTROL:
                    if (payload.length >= 2) {
                        listener.onControl(payload[0] & 0xff, payload[1] & 0xff);
                    }
                    break;

                case PKT_PING:
                    if (payload.length >= 4) {
                        int seq = ((payload[0] & 0xff) << 24)
                                | ((payload[1] & 0xff) << 16)
                                | ((payload[2] & 0xff) << 8)
                                | (payload[3] & 0xff);
                        // Small sequence numbers survive the trip as a float exactly.
                        touchQueue.offer(createTouchPacket(TOUCH_PONG, 0, (float) seq, 0.0f));
                    }
                    break;

                case PKT_JPEG:
                    receivedFrames.incrementAndGet();
                    synchronized (decodeLock) {
                        if (latestJpeg != null) {
                            replacedFrames.incrementAndGet();
                        }
                        latestJpeg = payload;
                        decodeLock.notifyAll();
                    }
                    break;

                default:
                    Log.w(TAG, "Unknown packet type " + type);
                    break;
            }
        }
    }

    private void handleConfig(byte[] p) throws IOException {
        if (p.length < 8) {
            throw new IOException("Short config packet");
        }

        int width = ((p[0] & 0xff) << 8) | (p[1] & 0xff);
        int height = ((p[2] & 0xff) << 8) | (p[3] & 0xff);
        int spsLength = ((p[4] & 0xff) << 8) | (p[5] & 0xff);
        int ppsLength = ((p[6] & 0xff) << 8) | (p[7] & 0xff);

        if (8 + spsLength + ppsLength > p.length) {
            throw new IOException("Bad config packet");
        }

        byte[] sps = Arrays.copyOfRange(p, 8, 8 + spsLength);
        byte[] pps = Arrays.copyOfRange(p, 8 + spsLength, 8 + spsLength + ppsLength);

        Log.i(TAG, "Video config " + width + "x" + height
                + " sps=" + spsLength + " pps=" + ppsLength);
        listener.onVideoConfig(width, height, sps, pps);
    }

    // ----------------------------------------------------------------- touch

    /**
     * Queue a normalized touch event for Windows (coordinates 0..1).
     * Socket I/O is done by TouchWriter, never on the caller/UI thread.
     */
    public boolean sendTouchEvent(int action, int pointerId,
                                  float normalizedX, float normalizedY) {

        if (action < TOUCH_DOWN || action > TOUCH_CANCEL) {
            return false;
        }
        if (!running || touchSocket == null || touchSocket.isClosed()) {
            return false;
        }

        float x = Math.max(0.0f, Math.min(1.0f, normalizedX));
        float y = Math.max(0.0f, Math.min(1.0f, normalizedY));
        byte[] packet = createTouchPacket(action, pointerId, x, y);

        if (touchQueue.offer(packet)) {
            return true;
        }

        // Never block the UI thread if the bounded queue is full.
        // MOVE events are expendable; DOWN/UP/CANCEL transitions are not.
        if (action == TOUCH_MOVE) {
            return false;
        }

        byte[][] retained = new byte[touchQueue.size()][];
        int count = 0;
        byte[] queued;

        while ((queued = touchQueue.poll()) != null) {
            if (queued[4] != (byte) TOUCH_MOVE && count < retained.length) {
                retained[count++] = queued;
            }
        }
        for (int i = 0; i < count; i++) {
            touchQueue.offer(retained[i]);
        }
        return touchQueue.offer(packet);
    }

    /** Report decoder health to the PC, so it shows up in the PC's stats line (no logcat needed). */
    public void sendStats(float fps, float avgLatencyMs, int dropped) {
        if (!running || touchSocket == null || touchSocket.isClosed()) {
            return;
        }
        touchQueue.offer(createTouchPacket(
                TOUCH_STATS, Math.min(dropped, 255), avgLatencyMs, fps));
    }

    /** Ask Windows to send an IDR keyframe now (decoder start, resync, resume). */
    public void requestKeyframe() {
        if (!running || touchSocket == null || touchSocket.isClosed()) {
            return;
        }
        touchQueue.offer(createTouchPacket(TOUCH_KEYFRAME, 0, 0.0f, 0.0f));
    }

    private byte[] createTouchPacket(int action, int pointerId, float x, float y) {
        byte[] packet = new byte[TOUCH_PACKET_SIZE];

        packet[0] = 'T';
        packet[1] = 'C';
        packet[2] = 'H';
        packet[3] = '1';
        packet[4] = (byte) action;
        packet[5] = (byte) (pointerId & 0xff);

        int xBits = Float.floatToIntBits(x);
        int yBits = Float.floatToIntBits(y);

        packet[8] = (byte) (xBits >>> 24);
        packet[9] = (byte) (xBits >>> 16);
        packet[10] = (byte) (xBits >>> 8);
        packet[11] = (byte) xBits;

        packet[12] = (byte) (yBits >>> 24);
        packet[13] = (byte) (yBits >>> 16);
        packet[14] = (byte) (yBits >>> 8);
        packet[15] = (byte) yBits;

        return packet;
    }

    private void startTouchWriter(final Socket socket) {
        touchQueue.clear();
        touchSocket = socket;

        touchWriterThread = new Thread(new Runnable() {
            @Override
            public void run() {
                try {
                    OutputStream output = socket.getOutputStream();

                    // Validates the Android -> Windows direction.
                    output.write(createTouchPacket(TOUCH_HELLO, 0,
                            (float) displayWidth, (float) displayHeight));
                    output.flush();
                    Log.i(TAG, "Touch channel handshake sent");

                    long lastWrite = System.currentTimeMillis();

                    while (running && !socket.isClosed() && touchSocket == socket) {
                        byte[] packet = touchQueue.poll(500, TimeUnit.MILLISECONDS);
                        long now = System.currentTimeMillis();

                        if (packet != null) {
                            output.write(packet);
                            output.flush();
                            lastWrite = now;
                        } else if (now - lastWrite >= PING_INTERVAL_MS) {
                            output.write(createTouchPacket(TOUCH_PING, 0, 0.0f, 0.0f));
                            output.flush();
                            lastWrite = now;
                        }
                    }

                } catch (InterruptedException ignored) {
                    Thread.currentThread().interrupt();

                } catch (IOException exception) {
                    if (running && !socket.isClosed()) {
                        Log.w(TAG, "Touch channel writer stopped", exception);
                    }

                } finally {
                    if (touchSocket == socket) {
                        touchSocket = null;
                    }
                }
            }
        }, "TouchWriter");

        touchWriterThread.start();
    }

    private void stopTouchWriter() {
        touchSocket = null;
        touchQueue.clear();

        Thread writer = touchWriterThread;
        touchWriterThread = null;
        if (writer != null) {
            writer.interrupt();
        }
    }

    // ------------------------------------------------------------ JPEG decode

    private void jpegDecodeLoop() {
        long statsStart = System.nanoTime();

        while (running) {
            byte[] jpeg;

            synchronized (decodeLock) {
                while (latestJpeg == null && running) {
                    try {
                        decodeLock.wait();
                    } catch (InterruptedException exception) {
                        if (!running) {
                            return;
                        }
                    }
                }
                if (!running) {
                    return;
                }
                jpeg = latestJpeg;
                latestJpeg = null;
            }

            long decodeStart = System.nanoTime();

            Bitmap reusable = acquireBitmap();
            Bitmap frame = null;

            if (reusable != null) {
                decodeOptions.inBitmap = reusable;
                try {
                    frame = BitmapFactory.decodeByteArray(jpeg, 0, jpeg.length, decodeOptions);
                } catch (IllegalArgumentException exception) {
                    // Android 4.2 needs identical dimensions; fall back to a fresh bitmap.
                    reusable.recycle();
                } finally {
                    decodeOptions.inBitmap = null;
                }
            }

            if (frame == null) {
                decodeOptions.inBitmap = null;
                frame = BitmapFactory.decodeByteArray(jpeg, 0, jpeg.length, decodeOptions);
            }

            decodeTimeNanos.addAndGet(System.nanoTime() - decodeStart);
            decodedFrames.incrementAndGet();

            if (frame == null) {
                listener.onError("Received malformed JPEG frame", null);
                continue;
            }

            if (!running) {
                if (!frame.isRecycled()) {
                    frame.recycle();
                }
                return;
            }

            listener.onFrame(frame);

            long now = System.nanoTime();
            if (now - statsStart >= 2000000000L) {
                double seconds = (now - statsStart) / 1000000000.0;
                int rx = receivedFrames.getAndSet(0);
                int decoded = decodedFrames.getAndSet(0);
                int replaced = replacedFrames.getAndSet(0);
                long totalDecode = decodeTimeNanos.getAndSet(0);

                Log.i(TAG, String.format(Locale.US,
                        "JPEG RX: %.1f FPS | Decode: %.1f FPS | Avg decode: %.1f ms | Replaced: %d",
                        rx / seconds,
                        decoded / seconds,
                        decoded > 0 ? (totalDecode / 1000000.0) / decoded : 0.0,
                        replaced));
                statsStart = now;
            }
        }
    }

    // ---------------------------------------------------------------- helpers

    private static boolean readFully(InputStream input, byte[] buffer,
                                     int offset, int length) throws IOException {
        int done = 0;

        while (done < length) {
            int count = input.read(buffer, offset + done, length - done);
            if (count < 0) {
                return false;
            }
            done += count;
        }
        return true;
    }

    private synchronized void closeClient() {
        stopTouchWriter();

        if (clientSocket != null) {
            try {
                clientSocket.close();
            } catch (IOException ignored) {
            }
            clientSocket = null;
        }
    }

    private synchronized void closeServer() {
        if (serverSocket != null) {
            try {
                serverSocket.close();
            } catch (IOException ignored) {
            }
            serverSocket = null;
        }
    }
}