package dev.t3code.watch;

import java.net.URI;
import java.net.URLDecoder;
import java.nio.charset.StandardCharsets;
import java.security.SecureRandom;
import java.util.HashMap;
import java.util.Map;
import org.json.JSONException;
import org.json.JSONObject;

final class Enrollment {
    final URI endpoint;
    final String fingerprint;
    final String relayKey;
    final String token;
    final String bootstrap;

    private Enrollment(String address, String fingerprint, String relayKey, String token, String bootstrap) {
        endpoint = URI.create(address);
        String path = endpoint.getRawPath();
        if (!"https".equalsIgnoreCase(endpoint.getScheme()) || endpoint.getHost() == null
                || endpoint.getRawUserInfo() != null || endpoint.getRawQuery() != null
                || endpoint.getRawFragment() != null || endpoint.getPort() > 65535
                || endpoint.getPort() == 0 || (!path.isEmpty() && !"/".equals(path))) {
            throw new IllegalArgumentException("Use the HTTPS bridge address from your computer.");
        }
        boolean relay = relayKey != null;
        if ((relay ? fingerprint != null || !relayKey.matches("[A-Za-z0-9_-]{500,640}")
                : !isKey(fingerprint)) || !isKey(token) || (bootstrap != null && !isKey(bootstrap))) {
            throw new IllegalArgumentException("Copy the full pairing code from your computer.");
        }
        this.fingerprint = fingerprint;
        this.relayKey = relayKey;
        this.token = token;
        this.bootstrap = bootstrap;
    }

    static Enrollment fromPairingCode(String code) {
        try {
            URI uri = URI.create(code.trim());
            if (!"t3watch".equals(uri.getScheme()) || !"pair".equals(uri.getRawAuthority())
                    || !"".equals(uri.getRawPath()) || uri.getRawFragment() != null
                    || uri.getRawQuery() == null) {
                throw new IllegalArgumentException();
            }
            Map<String, String> fields = new HashMap<>();
            for (String field : uri.getRawQuery().split("&")) {
                String[] pair = field.split("=", 2);
                if (pair.length != 2 || fields.put(pair[0],
                        URLDecoder.decode(pair[1], StandardCharsets.UTF_8.name())) != null) {
                    throw new IllegalArgumentException();
                }
            }
            boolean hasToken = fields.containsKey("token");
            boolean hasBootstrap = fields.containsKey("bootstrap");
            if (fields.size() != 3 || !fields.containsKey("endpoint") || hasToken == hasBootstrap) {
                throw new IllegalArgumentException();
            }
            return new Enrollment(fields.get("endpoint"), fields.get("fingerprint"), fields.get("relay_key"),
                    hasToken ? fields.get("token") : randomToken(), fields.get("bootstrap"));
        } catch (Exception ex) {
            // URI parse failures may contain the supplied pairing code.
            throw new IllegalArgumentException("Copy the full pairing code from your computer.");
        }
    }

    static Enrollment fromJson(String json) throws JSONException {
        JSONObject value = new JSONObject(json);
        return new Enrollment(
                value.getString("endpoint"),
                value.isNull("fingerprint") ? null : value.getString("fingerprint"),
                value.isNull("relay_key") ? null : value.getString("relay_key"),
                value.getString("token"),
                value.isNull("bootstrap") ? null : value.getString("bootstrap"));
    }

    JSONObject toJson() throws JSONException {
        return new JSONObject().put("endpoint", endpoint.toASCIIString()).put("fingerprint", fingerprint)
                .put("relay_key", relayKey)
                .put("token", token).put("bootstrap", bootstrap);
    }

    Enrollment complete() {
        return new Enrollment(endpoint.toASCIIString(), fingerprint, relayKey, token, null);
    }

    private static boolean isKey(String value) {
        return value != null && value.matches("[0-9a-f]{64}");
    }

    private static String randomToken() {
        byte[] bytes = new byte[32];
        new SecureRandom().nextBytes(bytes);
        char[] hex = "0123456789abcdef".toCharArray();
        char[] result = new char[bytes.length * 2];
        for (int i = 0; i < bytes.length; i++) {
            int value = bytes[i] & 0xff;
            result[2 * i] = hex[value >>> 4];
            result[2 * i + 1] = hex[value & 0xf];
        }
        return new String(result);
    }
}
