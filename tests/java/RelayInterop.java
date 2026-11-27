package dev.t3code.watch;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.security.KeyFactory;
import java.security.SecureRandom;
import java.security.interfaces.RSAPublicKey;
import java.security.spec.X509EncodedKeySpec;
import java.util.Base64;

/** Invokes the watch's production relay codec from the Python interoperability tests. */
public final class RelayInterop {
    private static byte[] bytes(BufferedReader input) throws Exception {
        return Base64.getDecoder().decode(input.readLine());
    }

    public static void main(String[] args) throws Exception {
        try (BufferedReader input = new BufferedReader(
                new InputStreamReader(System.in, StandardCharsets.US_ASCII))) {
            byte[] result;
            switch (input.readLine()) {
                case "wrap":
                    X509EncodedKeySpec key = new X509EncodedKeySpec(bytes(input));
                    RSAPublicKey publicKey = (RSAPublicKey) KeyFactory.getInstance("RSA").generatePublic(key);
                    result = RelayCrypto.wrapRequest(
                            publicKey, bytes(input), bytes(input), bytes(input), new SecureRandom());
                    break;
                case "open":
                    result = RelayCrypto.openResponse(bytes(input), bytes(input));
                    break;
                default:
                    throw new IllegalArgumentException("Unknown test operation");
            }
            System.out.println(Base64.getEncoder().encodeToString(result));
        }
    }
}
