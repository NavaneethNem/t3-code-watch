package dev.t3code.watch;

import android.net.Uri;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.security.SecureRandom;
import java.security.cert.Certificate;
import java.security.cert.CertificateException;
import java.security.cert.X509Certificate;
import javax.net.ssl.HttpsURLConnection;
import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLPeerUnverifiedException;
import javax.net.ssl.SSLSocketFactory;
import javax.net.ssl.TrustManager;
import javax.net.ssl.X509TrustManager;
import org.json.JSONException;
import org.json.JSONObject;

final class BridgeClient {
    static final int MAX_RESPONSE_BYTES = 1024 * 1024;
    private static final int MAX_ERROR_BYTES = 2048;
    final Enrollment enrollment;
    private final SSLSocketFactory sockets;
    private final byte[] serverPin;
    private final RelayTransport relay;
    private volatile String verifiedPublicKeyPin;

    BridgeClient(Enrollment enrollment) throws Exception {
        this.enrollment = enrollment;
        if (enrollment.relayKey != null) {
            relay = new RelayTransport(enrollment);
            sockets = null;
            serverPin = null;
            return;
        }
        relay = null;
        String expectedPin = enrollment.publicKeyPin == null ? enrollment.fingerprint : enrollment.publicKeyPin;
        serverPin = new byte[32];
        for (int i = 0; i < serverPin.length; i++) {
            serverPin[i] = (byte) Integer.parseInt(expectedPin.substring(2 * i, 2 * i + 2), 16);
        }
        SSLContext ssl = SSLContext.getInstance("TLS");
        ssl.init(null, new TrustManager[] { new X509TrustManager() {
            @Override
            public void checkServerTrusted(X509Certificate[] chain, String type) throws CertificateException {
                if (chain == null || chain.length == 0 || !matchesPin(chain[0])) {
                    throw new CertificateException("Bridge certificate mismatch");
                }
                chain[0].checkValidity();
                if (enrollment.fingerprint != null && verifiedPublicKeyPin == null) {
                    verifiedPublicKeyPin = Enrollment.hex(hash(chain[0].getPublicKey().getEncoded()));
                }
            }

            @Override
            public void checkClientTrusted(X509Certificate[] chain, String type) throws CertificateException {
                throw new CertificateException("Client certificates unsupported");
            }

            @Override
            public X509Certificate[] getAcceptedIssuers() {
                return new X509Certificate[0];
            }
        } }, new SecureRandom());
        sockets = ssl.getSocketFactory();
    }

    JSONObject state() throws Exception {
        JSONObject response = request("/v1/state", enrollment.token, null);
        if (response.optJSONArray("usage") == null || response.optJSONArray("approvals") == null) {
            throw new IOException("Invalid bridge response");
        }
        return response;
    }

    JSONObject messages(String threadId) throws Exception {
        JSONObject response = request("/v1/threads/messages/" + Uri.encode(threadId), enrollment.token, null);
        if (response.optJSONArray("messages") == null) {
            throw new IOException("Invalid messages response");
        }
        return response;
    }

    Enrollment verifiedEnrollment() {
        String pin = verifiedPublicKeyPin;
        return pin == null ? enrollment : enrollment.withPublicKeyPin(pin);
    }

    // Call only after a successful authenticated state refresh.
    BridgeClient migrateLanPin(PairingStore store) {
        Enrollment verified = verifiedEnrollment();
        if (verified != enrollment) {
            try {
                BridgeClient upgraded = new BridgeClient(verified);
                if (store.replaceLanFingerprint(enrollment, verified)) {
                    return upgraded;
                }
            } catch (Exception ignored) {
                // Keep the old pairing usable if the upgrade cannot be saved.
            }
        }
        return this;
    }

    void exchangeBootstrap() throws Exception {
        requireSuccess(request("/v1/pair", enrollment.bootstrap,
                new JSONObject().put("token", enrollment.token)));
    }

    void decide(String id, boolean approve) throws Exception {
        requireSuccess(request("/v1/approvals/decision", enrollment.token,
                new JSONObject().put("id", id).put("decision", approve ? "approve" : "deny")));
    }

    void setPermissions(String threadId, String mode) throws Exception {
        requireSuccess(request("/v1/threads/permissions", enrollment.token,
                new JSONObject().put("id", threadId).put("mode", mode)));
    }

    void setModel(String threadId, String providerId, String model, String optionId, String optionValue)
            throws Exception {
        JSONObject body = new JSONObject()
                .put("id", threadId)
                .put("provider_id", providerId)
                .put("model", model);
        if (optionId != null && !optionId.isEmpty() && optionValue != null && !optionValue.isEmpty()) {
            body.put("option_id", optionId).put("option_value", optionValue);
        }
        requireSuccess(request("/v1/threads/model", enrollment.token, body));
    }

    private void requireSuccess(JSONObject response) throws IOException {
        if (!response.optBoolean("ok", false)) {
            throw new IOException("Invalid bridge response");
        }
    }

    private JSONObject request(String path, String bearer, JSONObject body) throws Exception {
        if (relay != null) {
            return relay.request(path, bearer, body);
        }
        HttpsURLConnection connection = (HttpsURLConnection) enrollment.endpoint.resolve(path).toURL().openConnection();
        try {
            connection.setSSLSocketFactory(sockets);
            // Pairing pins the self-signed bridge at the configured host.
            connection.setHostnameVerifier((host, session) -> {
                if (!normalizedHost(host).equalsIgnoreCase(normalizedHost(enrollment.endpoint.getHost()))) {
                    return false;
                }
                try {
                    Certificate[] chain = session.getPeerCertificates();
                    return chain.length != 0 && matchesPin(chain[0]);
                } catch (SSLPeerUnverifiedException | CertificateException ex) {
                    return false;
                }
            });
            connection.setConnectTimeout(6000);
            connection.setReadTimeout(8000);
            connection.setInstanceFollowRedirects(false);
            connection.setUseCaches(false);
            connection.setRequestProperty("Accept", "application/json");
            connection.setRequestProperty("Authorization", "Bearer " + bearer);
            if (body != null) {
                byte[] bytes = body.toString().getBytes(StandardCharsets.UTF_8);
                connection.setRequestMethod("POST");
                connection.setDoOutput(true);
                connection.setRequestProperty("Content-Type", "application/json");
                connection.setFixedLengthStreamingMode(bytes.length);
                try (OutputStream out = connection.getOutputStream()) {
                    out.write(bytes);
                }
            }
            int status = connection.getResponseCode();
            if (status != 200) {
                throw HttpError.fromResponse(status, readError(connection));
            }
            try (InputStream in = connection.getInputStream()) {
                return new JSONObject(readText(in, MAX_RESPONSE_BYTES));
            }
        } finally {
            connection.disconnect();
        }
    }

    private static JSONObject readError(HttpsURLConnection connection) {
        try (InputStream in = connection.getErrorStream()) {
            return in == null ? null : new JSONObject(readText(in, MAX_ERROR_BYTES));
        } catch (IOException | JSONException ignored) {
            return null;
        }
    }

    static String readText(InputStream in, int limit) throws IOException {
        return new String(readBytes(in, limit), StandardCharsets.UTF_8);
    }

    static byte[] readBytes(InputStream in, int limit) throws IOException {
        ByteArrayOutputStream bytes = new ByteArrayOutputStream();
        byte[] buffer = new byte[4096];
        int count;
        while ((count = in.read(buffer)) != -1) {
            if (count > limit - bytes.size()) {
                throw new IOException("Bridge response is too large");
            }
            bytes.write(buffer, 0, count);
        }
        return bytes.toByteArray();
    }

    private boolean matchesPin(Certificate certificate) throws CertificateException {
        byte[] encoded = enrollment.publicKeyPin == null
                ? certificate.getEncoded() : certificate.getPublicKey().getEncoded();
        return MessageDigest.isEqual(serverPin, hash(encoded));
    }

    private static byte[] hash(byte[] encoded) throws CertificateException {
        try {
            return MessageDigest.getInstance("SHA-256").digest(encoded);
        } catch (NoSuchAlgorithmException ex) {
            throw new CertificateException("Unable to check bridge certificate", ex);
        }
    }

    private static String normalizedHost(String host) {
        return host.startsWith("[") && host.endsWith("]") ? host.substring(1, host.length() - 1) : host;
    }

    static final class HttpError extends IOException {
        final int status;
        final String code;

        private HttpError(int status, String code) {
            super("Bridge returned HTTP " + status);
            this.status = status;
            this.code = code;
        }

        static HttpError fromResponse(int status, JSONObject body) {
            String code = body == null || body.isNull("code") ? "" : body.optString("code", "");
            if (status == 409 && code.isEmpty() && body != null) {
                switch (body.optString("error", "")) {
                    case "This request is no longer pending.":
                        code = "approval_stale";
                        break;
                    case "Request expired or already received.":
                        code = "relay_request_rejected";
                        break;
                    default:
                        break;
                }
            }
            return new HttpError(status, code);
        }
    }
}
