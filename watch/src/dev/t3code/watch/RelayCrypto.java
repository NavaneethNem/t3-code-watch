package dev.t3code.watch;

import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.SecureRandom;
import java.security.interfaces.RSAPublicKey;
import java.security.spec.MGF1ParameterSpec;
import javax.crypto.Cipher;
import javax.crypto.spec.GCMParameterSpec;
import javax.crypto.spec.OAEPParameterSpec;
import javax.crypto.spec.PSource;
import javax.crypto.spec.SecretKeySpec;

final class RelayCrypto {
    private static final byte VERSION = 1;
    static final int NONCE_SIZE = 12;
    private static final int TAG_SIZE = 16;
    private static final byte[] REQUEST = "t3-watch-relay:v1:request".getBytes(StandardCharsets.US_ASCII);
    private static final byte[] RESPONSE = "t3-watch-relay:v1:response".getBytes(StandardCharsets.US_ASCII);
    private static final OAEPParameterSpec OAEP = new OAEPParameterSpec(
            "SHA-256", "MGF1", MGF1ParameterSpec.SHA256, PSource.PSpecified.DEFAULT);

    private RelayCrypto() {}

    static byte[] wrapRequest(RSAPublicKey publicKey, byte[] material, byte[] nonce,
            byte[] plaintext, SecureRandom random) throws GeneralSecurityException {
        Cipher rsa = Cipher.getInstance("RSA/ECB/OAEPPadding");
        rsa.init(Cipher.ENCRYPT_MODE, publicKey, OAEP, random);
        byte[] wrapped = rsa.doFinal(material);
        Cipher encrypt = aes(Cipher.ENCRYPT_MODE, material, nonce, REQUEST);
        byte[] encrypted = encrypt.doFinal(plaintext);
        return ByteBuffer.allocate(1 + wrapped.length + nonce.length + encrypted.length)
                .put(VERSION).put(wrapped).put(nonce).put(encrypted).array();
    }

    static byte[] openResponse(byte[] material, byte[] envelope) throws GeneralSecurityException {
        int ciphertextOffset = 1 + NONCE_SIZE;
        if (envelope.length < ciphertextOffset + TAG_SIZE || envelope[0] != VERSION) {
            throw new GeneralSecurityException("Invalid relay response.");
        }
        byte[] nonce = new byte[NONCE_SIZE];
        System.arraycopy(envelope, 1, nonce, 0, nonce.length);
        Cipher decrypt = aes(Cipher.DECRYPT_MODE, material, nonce, RESPONSE);
        return decrypt.doFinal(envelope, ciphertextOffset, envelope.length - ciphertextOffset);
    }

    private static Cipher aes(int mode, byte[] material, byte[] nonce, byte[] context)
            throws GeneralSecurityException {
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(mode, new SecretKeySpec(material, "AES"), new GCMParameterSpec(TAG_SIZE * 8, nonce));
        cipher.updateAAD(context);
        return cipher;
    }
}
