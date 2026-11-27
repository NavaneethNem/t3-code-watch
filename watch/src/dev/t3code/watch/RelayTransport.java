package dev.t3code.watch;

import android.util.Base64;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.KeyFactory;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.security.interfaces.RSAPublicKey;
import java.security.spec.X509EncodedKeySpec;
import java.util.UUID;
import javax.net.ssl.HttpsURLConnection;
import javax.net.ssl.SSLPeerUnverifiedException;
import org.json.JSONObject;

final class RelayTransport {
    private static final byte[] ACCESS = "t3-watch-relay:v1:access\0".getBytes(StandardCharsets.US_ASCII);

    private final Enrollment enrollment;
    private final RSAPublicKey publicKey;
    private final String relayAccess;
    private final SecureRandom random = new SecureRandom();

    RelayTransport(Enrollment enrollment) throws GeneralSecurityException {
        this.enrollment = enrollment;
        byte[] encoded = Base64.decode(enrollment.relayKey, Base64.URL_SAFE | Base64.NO_WRAP);
        publicKey = (RSAPublicKey) KeyFactory.getInstance("RSA").generatePublic(new X509EncodedKeySpec(encoded));
        if (publicKey.getModulus().bitLength() != 3072) {
            throw new GeneralSecurityException("The relay pairing key is invalid.");
        }
        if (enrollment.relayAccess != null) {
            relayAccess = enrollment.relayAccess;
        } else {
            MessageDigest digest = MessageDigest.getInstance("SHA-256");
            digest.update(ACCESS);
            relayAccess = Enrollment.hex(digest.digest(encoded));
        }
    }

    JSONObject request(String path, String bearer, JSONObject body) throws Exception {
        String id = UUID.randomUUID().toString();
        JSONObject message = new JSONObject()
                .put("id", id)
                .put("ts", System.currentTimeMillis() / 1000L)
                .put("path", path)
                .put("token", bearer)
                .put("body", body);
        byte[] material = new byte[32];
        byte[] nonce = new byte[RelayCrypto.NONCE_SIZE];
        random.nextBytes(material);
        random.nextBytes(nonce);
        byte[] packet = RelayCrypto.wrapRequest(publicKey, material, nonce,
                message.toString().getBytes(StandardCharsets.UTF_8), random);

        HttpsURLConnection connection = (HttpsURLConnection) enrollment.endpoint
                .resolve("/v1/rpc").toURL().openConnection();
        try {
            connection.setConnectTimeout(6000);
            connection.setReadTimeout(18000);
            connection.setInstanceFollowRedirects(false);
            connection.setUseCaches(false);
            connection.setRequestMethod("POST");
            connection.setDoOutput(true);
            connection.setRequestProperty("Content-Type", "application/octet-stream");
            connection.setRequestProperty("User-Agent", "T3-Code-Watch/" + BuildConfig.VERSION_NAME);
            connection.setRequestProperty("Authorization", "Bearer " + relayAccess);
            connection.setFixedLengthStreamingMode(packet.length);
            try (OutputStream out = connection.getOutputStream()) {
                out.write(packet);
            }
            if (connection.getResponseCode() != 200) {
                throw new IOException("The remote watch relay is unavailable.");
            }
            byte[] reply;
            try (InputStream in = connection.getInputStream()) {
                reply = BridgeClient.readBytes(in, BridgeClient.MAX_RESPONSE_BYTES);
            }
            JSONObject checked = decrypt(material, id, reply);
            int status = checked.getInt("status");
            if (status != 200) {
                throw BridgeClient.HttpError.fromResponse(status, checked.optJSONObject("data"));
            }
            return checked.getJSONObject("data");
        } finally {
            connection.disconnect();
        }
    }

    private JSONObject decrypt(byte[] material, String id, byte[] message) throws Exception {
        try {
            byte[] plain = RelayCrypto.openResponse(material, message);
            JSONObject response = new JSONObject(new String(plain, StandardCharsets.UTF_8));
            if (!id.equals(response.getString("id"))) {
                throw new SSLPeerUnverifiedException("Relay response did not match this request.");
            }
            return response;
        } catch (GeneralSecurityException error) {
            throw new SSLPeerUnverifiedException("Relay response could not be verified.");
        }
    }

}
