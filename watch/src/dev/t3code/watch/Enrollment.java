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
    final String publicKeyPin;
    final String relayKey;
    final String relayAccess;
    final String token;
    final String bootstrap;

    private Enrollment(String address, String fingerprint, String publicKeyPin, String relayKey,
            String relayAccess, String token, String bootstrap) {
        endpoint = URI.create(address);
        String path = endpoint.getRawPath();
        if (!"https".equalsIgnoreCase(endpoint.getScheme()) || endpoint.getHost() == null
                || endpoint.getRawUserInfo() != null || endpoint.getRawQuery() != null
                || endpoint.getRawFragment() != null || endpoint.getPort() > 65535
                || endpoint.getPort() == 0 || (!path.isEmpty() && !"/".equals(path))) {
            throw new IllegalArgumentException("Use the HTTPS bridge address from your computer.");
        }
        boolean relay = relayKey != null;
        boolean validLanPin = publicKeyPin == null ? isKey(fingerprint)
                : fingerprint == null && isKey(publicKeyPin);
        boolean validTransport = relay
                ? fingerprint == null && publicKeyPin == null && relayKey.matches("[A-Za-z0-9_-]{500,640}")
                        && (relayAccess == null || isKey(relayAccess))
                : relayAccess == null && validLanPin;
        if (!validTransport || !isKey(token) || (bootstrap != null && !isKey(bootstrap))) {
            throw new IllegalArgumentException("Copy the full pairing code from your computer.");
        }
        this.fingerprint = fingerprint;
        this.publicKeyPin = publicKeyPin;
        this.relayKey = relayKey;
        this.relayAccess = relayAccess;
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
            int expectedFields = fields.containsKey("relay_access") ? 4 : 3;
            if (fields.size() != expectedFields || !fields.containsKey("endpoint") || hasToken == hasBootstrap) {
                throw new IllegalArgumentException();
            }
            return new Enrollment(fields.get("endpoint"), fields.get("fingerprint"), fields.get("public_key_pin"),
                    fields.get("relay_key"), fields.get("relay_access"),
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
                nullableString(value, "fingerprint"), nullableString(value, "public_key_pin"),
                nullableString(value, "relay_key"), nullableString(value, "relay_access"),
                value.getString("token"),
                nullableString(value, "bootstrap"));
    }

    JSONObject toJson() throws JSONException {
        return new JSONObject().put("endpoint", endpoint.toASCIIString()).put("fingerprint", fingerprint)
                .put("public_key_pin", publicKeyPin).put("relay_key", relayKey).put("relay_access", relayAccess)
                .put("token", token).put("bootstrap", bootstrap);
    }

    Enrollment complete() {
        return new Enrollment(endpoint.toASCIIString(), fingerprint, publicKeyPin, relayKey, relayAccess, token, null);
    }

    Enrollment withPublicKeyPin(String pin) {
        return new Enrollment(endpoint.toASCIIString(), null, pin, null, null, token, bootstrap);
    }

    private static String nullableString(JSONObject value, String name) throws JSONException {
        return value.isNull(name) ? null : value.getString(name);
    }

    private static boolean isKey(String value) {
        return value != null && value.matches("[0-9a-f]{64}");
    }

    private static String randomToken() {
        byte[] bytes = new byte[32];
        new SecureRandom().nextBytes(bytes);
        return hex(bytes);
    }

    static String hex(byte[] bytes) {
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
