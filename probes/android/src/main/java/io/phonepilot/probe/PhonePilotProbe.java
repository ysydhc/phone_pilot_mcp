package io.phonepilot.probe;

import android.util.Log;

import java.io.BufferedInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.lang.reflect.Method;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.RejectedExecutionException;
import java.util.concurrent.ThreadFactory;
import java.util.concurrent.ThreadPoolExecutor;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * Zero-dependency companion HTTP probe for Android Debug builds.
 *
 * <p>Neutral protocol prefix: {@code /pp/v1/...} (default port {@code 18999}, loopback only).
 * <ul>
 *   <li>{@code GET /pp/v1/ping}</li>
 *   <li>{@code POST|GET /pp/v1/coverage/dump[?reset=true]}</li>
 *   <li>{@code POST /pp/v1/ext/<action>}</li>
 * </ul>
 */
public final class PhonePilotProbe {

    public static final int DEFAULT_PORT = 18999;
    private static final String TAG = "PhonePilotProbe";
    private static final int MAX_BODY_BYTES = 2 * 1024 * 1024;
    private static final int MAX_LINE_BYTES = 16 * 1024;
    private static final int MAX_HEADER_COUNT = 64;

    public interface ExtensionHandler {
        /**
         * Handle a custom `/pp/v1/ext/<action>` JSON request and return a JSON response string.
         */
        String handle(String jsonBody) throws Exception;
    }

    private static final AtomicBoolean RUNNING = new AtomicBoolean(false);
    private static final Map<String, ExtensionHandler> EXTENSIONS = new ConcurrentHashMap<>();
    private static volatile ServerSocket serverSocket;
    private static volatile ExecutorService workerPool;
    private static volatile int activePort = DEFAULT_PORT;

    private PhonePilotProbe() {}

    public static void register(String action, ExtensionHandler handler) {
        if (action == null || action.trim().isEmpty() || handler == null) {
            return;
        }
        EXTENSIONS.put(action.trim(), handler);
    }

    public static void unregister(String action) {
        if (action != null) {
            EXTENSIONS.remove(action.trim());
        }
    }

    public static boolean isRunning() {
        return RUNNING.get();
    }

    public static int getActivePort() {
        return activePort;
    }

    public static synchronized boolean start(int port) {
        if (RUNNING.get()) {
            return true;
        }
        int targetPort = port > 0 ? port : DEFAULT_PORT;
        try {
            ServerSocket ss = new ServerSocket(targetPort, 16, InetAddress.getByName("127.0.0.1"));
            ss.setReuseAddress(true);
            serverSocket = ss;
            activePort = ss.getLocalPort();
            final AtomicInteger workerSeq = new AtomicInteger(1);
            ThreadFactory factory = runnable -> {
                Thread t = new Thread(runnable, "PhonePilotProbe-Worker-" + workerSeq.getAndIncrement());
                t.setDaemon(true);
                return t;
            };
            workerPool = new ThreadPoolExecutor(
                    2,
                    4,
                    30L,
                    TimeUnit.SECONDS,
                    new ArrayBlockingQueue<>(16),
                    factory,
                    new ThreadPoolExecutor.AbortPolicy());
            RUNNING.set(true);

            Thread acceptThread = new Thread(() -> acceptLoop(ss), "PhonePilotProbe-Accept");
            acceptThread.setDaemon(true);
            acceptThread.start();
            safeLogI("Listening on 127.0.0.1:" + activePort + " (/pp/v1)");
            return true;
        } catch (Throwable t) {
            safeLogW("Failed to bind port " + targetPort + ": " + t.getMessage());
            stop();
            return false;
        }
    }

    public static synchronized void stop() {
        RUNNING.set(false);
        ServerSocket ss = serverSocket;
        serverSocket = null;
        if (ss != null) {
            try {
                ss.close();
            } catch (IOException ignored) {
            }
        }
        ExecutorService pool = workerPool;
        workerPool = null;
        if (pool != null) {
            pool.shutdownNow();
        }
    }

    private static void acceptLoop(ServerSocket ss) {
        while (RUNNING.get() && !ss.isClosed()) {
            try {
                Socket client = ss.accept();
                ExecutorService pool = workerPool;
                if (pool != null && !pool.isShutdown()) {
                    try {
                        pool.execute(() -> handleClient(client));
                    } catch (RejectedExecutionException rejected) {
                        client.close();
                    }
                } else {
                    client.close();
                }
            } catch (IOException e) {
                if (RUNNING.get()) {
                    safeLogW("Accept error: " + e.getMessage());
                }
            }
        }
    }

    private static void handleClient(Socket socket) {
        try (Socket s = socket) {
            s.setSoTimeout(10_000);
            BufferedInputStream in = new BufferedInputStream(s.getInputStream());
            OutputStream out = s.getOutputStream();

            String requestLine = readLine(in);
            if (requestLine == null || requestLine.isEmpty()) {
                return;
            }
            String[] parts = requestLine.split(" ");
            if (parts.length < 2) {
                writeJson(out, 400, "{\"ok\":false,\"error\":\"bad_request\"}");
                return;
            }
            String method = parts[0].toUpperCase();
            String rawTarget = parts[1];
            String path = rawTarget;
            String query = "";
            int qIdx = rawTarget.indexOf('?');
            if (qIdx >= 0) {
                path = rawTarget.substring(0, qIdx);
                query = rawTarget.substring(qIdx + 1);
            }

            int contentLength = 0;
            int headerCount = 0;
            String headerLine;
            while ((headerLine = readLine(in)) != null && !headerLine.isEmpty()) {
                if (++headerCount > MAX_HEADER_COUNT) {
                    writeJson(out, 431, "{\"ok\":false,\"error\":\"too_many_headers\"}");
                    return;
                }
                int colon = headerLine.indexOf(':');
                if (colon > 0) {
                    String k = headerLine.substring(0, colon).trim().toLowerCase();
                    String v = headerLine.substring(colon + 1).trim();
                    if ("content-length".equals(k)) {
                        try {
                            contentLength = Math.min(Math.max(0, Integer.parseInt(v)), MAX_BODY_BYTES);
                        } catch (NumberFormatException ignored) {
                        }
                    }
                }
            }

            byte[] bodyBytes = new byte[contentLength];
            int readTotal = 0;
            while (readTotal < contentLength) {
                int n = in.read(bodyBytes, readTotal, contentLength - readTotal);
                if (n < 0) {
                    break;
                }
                readTotal += n;
            }
            String bodyStr = new String(bodyBytes, 0, readTotal, StandardCharsets.UTF_8);

            if ("/pp/v1/ping".equals(path) && ("GET".equals(method) || "POST".equals(method))) {
                writeJson(out, 200, buildPingJson());
                return;
            }

            if ("/pp/v1/coverage/dump".equals(path) && ("POST".equals(method) || "GET".equals(method))) {
                boolean reset = query.contains("reset=true") || query.contains("reset=1");
                byte[] execData = dumpJacocoExecutionData(reset);
                if (execData == null) {
                    writeJson(out, 200, "{\"ok\":true,\"enabled\":false,\"reason\":\"jacoco_runtime_not_present\"}");
                } else {
                    writeBinary(out, 200, "application/octet-stream", "jacoco-exec", execData);
                }
                return;
            }

            if (path.startsWith("/pp/v1/ext/") && "POST".equals(method)) {
                String action = path.substring("/pp/v1/ext/".length()).trim();
                ExtensionHandler handler = EXTENSIONS.get(action);
                if (handler == null) {
                    writeJson(out, 404, "{\"ok\":false,\"error\":\"extension_not_registered\",\"action\":\"" + escapeJson(action) + "\"}");
                    return;
                }
                try {
                    String resp = handler.handle(bodyStr);
                    writeJson(out, 200, resp == null || resp.trim().isEmpty() ? "{\"ok\":true}" : resp);
                } catch (Throwable t) {
                    writeJson(out, 500, "{\"ok\":false,\"error\":\"" + escapeJson(String.valueOf(t.getMessage())) + "\"}");
                }
                return;
            }

            writeJson(out, 404, "{\"ok\":false,\"error\":\"not_found\",\"path\":\"" + escapeJson(path) + "\"}");
        } catch (Throwable t) {
            safeLogW("Client handler error: " + t.getMessage());
        }
    }

    private static void safeLogI(String msg) {
        try {
            Log.i(TAG, msg);
        } catch (Throwable ignored) {
        }
    }

    private static void safeLogW(String msg) {
        try {
            Log.w(TAG, msg);
        } catch (Throwable ignored) {
        }
    }

    /** Reflection-based JaCoCo runtime dump so builds without JaCoCo never fail to link. */
    static byte[] dumpJacocoExecutionData(boolean reset) {
        try {
            Class<?> rtClass = Class.forName("org.jacoco.agent.rt.RT");
            Method getAgent = rtClass.getMethod("getAgent");
            Object agent = getAgent.invoke(null);
            if (agent == null) {
                return null;
            }
            Method getExecData = agent.getClass().getMethod("getExecutionData", boolean.class);
            Object data = getExecData.invoke(agent, reset);
            if (data instanceof byte[]) {
                return (byte[]) data;
            }
            return null;
        } catch (Throwable ignored) {
            return null;
        }
    }

    static boolean isJacocoPresent() {
        try {
            Class.forName("org.jacoco.agent.rt.RT");
            return true;
        } catch (Throwable ignored) {
            return false;
        }
    }

    private static String buildPingJson() {
        List<String> keys = new ArrayList<>(EXTENSIONS.keySet());
        Collections.sort(keys);
        StringBuilder extJson = new StringBuilder("[");
        for (int i = 0; i < keys.size(); i++) {
            if (i > 0) {
                extJson.append(',');
            }
            extJson.append('"').append(escapeJson(keys.get(i))).append('"');
        }
        extJson.append(']');
        return "{\"ok\":true,\"protocol\":\"pp/v1\",\"platform\":\"android\",\"port\":"
                + activePort
                + ",\"coverage_capable\":"
                + isJacocoPresent()
                + ",\"extensions\":"
                + extJson
                + "}";
    }

    private static String readLine(InputStream in) throws IOException {
        ByteArrayOutputStream buf = new ByteArrayOutputStream();
        int b;
        while ((b = in.read()) != -1) {
            if (b == '\n') {
                break;
            }
            if (b != '\r') {
                if (buf.size() >= MAX_LINE_BYTES) {
                    throw new IOException("HTTP header line exceeds max length");
                }
                buf.write(b);
            }
        }
        if (b == -1 && buf.size() == 0) {
            return null;
        }
        return buf.toString("UTF-8");
    }

    private static void writeJson(OutputStream out, int status, String json) throws IOException {
        byte[] payload = json.getBytes(StandardCharsets.UTF_8);
        String headers = "HTTP/1.1 " + status + " OK\r\n"
                + "Content-Type: application/json; charset=utf-8\r\n"
                + "Content-Length: " + payload.length + "\r\n"
                + "Connection: close\r\n\r\n";
        out.write(headers.getBytes(StandardCharsets.US_ASCII));
        out.write(payload);
        out.flush();
    }

    private static void writeBinary(
            OutputStream out,
            int status,
            String contentType,
            String coverageFormat,
            byte[] payload
    ) throws IOException {
        String headers = "HTTP/1.1 " + status + " OK\r\n"
                + "Content-Type: " + contentType + "\r\n"
                + "X-PP-Coverage-Format: " + coverageFormat + "\r\n"
                + "Content-Length: " + payload.length + "\r\n"
                + "Connection: close\r\n\r\n";
        out.write(headers.getBytes(StandardCharsets.US_ASCII));
        out.write(payload);
        out.flush();
    }

    private static String escapeJson(String s) {
        if (s == null) {
            return "";
        }
        return s.replace("\\", "\\\\").replace("\"", "\\\"").replace("\n", "\\n").replace("\r", "\\r");
    }
}
