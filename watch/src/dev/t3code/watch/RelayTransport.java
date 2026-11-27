package dev.t3code.watch;

import android.util.Base64;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.KeyFactory;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.security.interfaces.RSAPublicKey;
import java.security.spec.MGF1ParameterSpec;
import java.security.spec.X509EncodedKeySpec;
import java.util.UUID;
import javax.crypto.Cipher;
import javax.crypto.spec.GCMParameterSpec;
import javax.crypto.spec.OAEPParameterSpec;
import javax.crypto.spec.PSource;
import javax.crypto.spec.SecretKeySpec;
import javax.net.ssl.HttpsURLConnection;
import javax.net.ssl.SSLPeerUnverifiedException;
import org.json.JSONObject;

final class RelayTransport {
    private static final byte VERSION = 1;
    private static final int NONCE_SIZE = 12;
    private static final byte[] REQUEST = "t3-watch-relay:v1:request".getBytes(StandardCharsets.US_ASCII);
    private static final byte[] RESPONSE = "t3-watch-relay:v1:response".getBytes(StandardCharsets.US_ASCII);
    private static final byte[] ACCESS = "t3-watch-relay:v1:access\0".getBytes(StandardCharsets.US_ASCII);
    private static final OAEPParameterSpec OAEP = new OAEPParameterSpec(
            "SHA-256", "MGF1", MGF1ParameterSpec.SHA256, PSource.PSpecified.DEFAULT);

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
        MessageDigest digest = MessageDigest.getInstance("SHA-256");
        digest.update(ACCESS);
        relayAccess = hex(digest.digest(encoded));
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
        byte[] nonce = new byte[NONCE_SIZE];
        random.nextBytes(material);
        random.nextBytes(nonce);
        SecretKeySpec key = new SecretKeySpec(material, "AES");

        Cipher rsa = Cipher.getInstance("RSA/ECB/OAEPPadding");
        rsa.init(Cipher.ENCRYPT_MODE, publicKey, OAEP, random);
        byte[] wrapped = rsa.doFinal(material);
        Cipher encrypt = aes(Cipher.ENCRYPT_MODE, key, nonce, REQUEST);
        byte[] encrypted = encrypt.doFinal(message.toString().getBytes(StandardCharsets.UTF_8));
        byte[] packet = ByteBuffer.allocate(1 + wrapped.length + nonce.length + encrypted.length)
                .put(VERSION).put(wrapped).put(nonce).put(encrypted).array();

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
            connection.setRequestProperty("User-Agent", "T3-Code-Watch/1.1");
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
            JSONObject checked = decrypt(key, id, reply);
            int status = checked.getInt("status");
            if (status != 200) {
                throw new BridgeClient.HttpError(status);
            }
            return checked.getJSONObject("data");
        } finally {
            connection.disconnect();
        }
    }

    private JSONObject decrypt(SecretKeySpec key, String id, byte[] message) throws Exception {
        if (message.length < 29 || message[0] != VERSION) {
            throw new SSLPeerUnverifiedException("Invalid relay response.");
        }
        byte[] nonce = new byte[NONCE_SIZE];
        System.arraycopy(message, 1, nonce, 0, nonce.length);
        try {
            Cipher decrypt = aes(Cipher.DECRYPT_MODE, key, nonce, RESPONSE);
            byte[] plain = decrypt.doFinal(message, nonce.length + 1, message.length - nonce.length - 1);
            JSONObject response = new JSONObject(new String(plain, StandardCharsets.UTF_8));
            if (!id.equals(response.getString("id"))) {
                throw new SSLPeerUnverifiedException("Relay response did not match this request.");
            }
            return response;
        } catch (GeneralSecurityException error) {
            throw new SSLPeerUnverifiedException("Relay response could not be verified.");
        }
    }

    private static Cipher aes(int mode, SecretKeySpec key, byte[] nonce, byte[] context)
            throws GeneralSecurityException {
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(mode, key, new GCMParameterSpec(128, nonce));
        cipher.updateAAD(context);
        return cipher;
    }

    private static String hex(byte[] bytes) {
        String alphabet = "0123456789abcdef";
        StringBuilder result = new StringBuilder(bytes.length * 2);
        for (byte value : bytes) {
            result.append(alphabet.charAt((value >>> 4) & 15));
            result.append(alphabet.charAt(value & 15));
        }
        return result.toString();
    }
}
