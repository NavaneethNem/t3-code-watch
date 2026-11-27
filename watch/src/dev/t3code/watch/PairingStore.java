package dev.t3code.watch;

import android.content.Context;
import android.content.SharedPreferences;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.security.KeyStore;
import java.util.Collections;
import java.util.HashSet;
import java.util.Set;
import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;

final class PairingStore {
    private static final String KEY_ALIAS = "dev.t3code.watch.pairing";
    private static final String CIPHER = "AES/GCM/NoPadding";
    private static final int IV_BYTES = 12;
    private static final Object STORE_LOCK = new Object();
    private final SharedPreferences preferences;

    static final class Offer {
        final Enrollment enrollment;
        final String digest;

        Offer(Enrollment enrollment, String digest) {
            this.enrollment = enrollment;
            this.digest = digest;
        }
    }

    PairingStore(Context context) {
        preferences = context.getSharedPreferences("pairing", Context.MODE_PRIVATE);
    }

    boolean hasEnrollment() {
        return preferences.contains("enrollment");
    }

    Enrollment load() throws Exception {
        return load("enrollment");
    }

    Offer loadReplacement() throws Exception {
        synchronized (STORE_LOCK) {
            Enrollment replacement = load("replacement");
            String digest = preferences.getString("replacement_digest", null);
            return replacement == null || digest == null ? null : new Offer(replacement, digest);
        }
    }

    private Enrollment load(String entry) throws Exception {
        String stored = preferences.getString(entry, null);
        if (stored == null) {
            return null;
        }
        byte[] bytes = Base64.decode(stored, Base64.NO_WRAP);
        if (bytes.length < IV_BYTES + 16) {
            throw new IOException("Invalid pairing data");
        }
        Cipher cipher = Cipher.getInstance(CIPHER);
        cipher.init(Cipher.DECRYPT_MODE, key(false), new GCMParameterSpec(128, bytes, 0, IV_BYTES));
        return Enrollment.fromJson(new String(cipher.doFinal(bytes, IV_BYTES, bytes.length - IV_BYTES),
                StandardCharsets.UTF_8));
    }

    void save(Enrollment enrollment, String assetDigest) throws Exception {
        synchronized (STORE_LOCK) {
            SharedPreferences.Editor change = clearReplacement()
                    .putString("enrollment", encrypt(enrollment));
            markImported(change, assetDigest);
            if (!change.commit()) {
                throw new IOException("Unable to save pairing data");
            }
        }
    }

    boolean replaceLanFingerprint(Enrollment expected, Enrollment upgraded) throws Exception {
        synchronized (STORE_LOCK) {
            Enrollment saved = load();
            if (saved == null || saved.bootstrap != null || !saved.endpoint.equals(expected.endpoint)
                    || !saved.token.equals(expected.token)) {
                return false;
            }
            if (upgraded.publicKeyPin.equals(saved.publicKeyPin)) {
                return true;
            }
            return expected.fingerprint != null && expected.fingerprint.equals(saved.fingerprint)
                    && preferences.edit().putString("enrollment", encrypt(upgraded)).commit();
        }
    }

    void stageReplacement(Enrollment enrollment, String digest) throws Exception {
        synchronized (STORE_LOCK) {
            if (!preferences.edit().putString("replacement", encrypt(enrollment))
                    .putString("replacement_digest", digest).commit()) {
                throw new IOException("Unable to save pending relay pairing");
            }
        }
    }

    void dismissReplacement(String digest) throws IOException {
        synchronized (STORE_LOCK) {
            SharedPreferences.Editor change = clearReplacement();
            markImported(change, digest);
            if (!change.commit()) {
                throw new IOException("Unable to dismiss relay pairing");
            }
        }
    }

    private SharedPreferences.Editor clearReplacement() {
        return preferences.edit().remove("replacement").remove("replacement_digest");
    }

    private String encrypt(Enrollment enrollment) throws Exception {
        Cipher cipher = Cipher.getInstance(CIPHER);
        cipher.init(Cipher.ENCRYPT_MODE, key(true));
        byte[] encrypted = cipher.doFinal(enrollment.toJson().toString().getBytes(StandardCharsets.UTF_8));
        byte[] iv = cipher.getIV();
        if (iv.length != IV_BYTES) {
            throw new IOException("Unexpected pairing data format");
        }
        byte[] bytes = new byte[IV_BYTES + encrypted.length];
        System.arraycopy(iv, 0, bytes, 0, IV_BYTES);
        System.arraycopy(encrypted, 0, bytes, IV_BYTES, encrypted.length);
        return Base64.encodeToString(bytes, Base64.NO_WRAP);
    }

    private void markImported(SharedPreferences.Editor change, String assetDigest) {
        if (assetDigest != null) {
            Set<String> consumed = new HashSet<>(consumedAssets());
            consumed.add(assetDigest);
            change.putStringSet("consumed_assets", consumed);
        }
    }

    boolean hasImportedAsset(String digest) {
        return consumedAssets().contains(digest);
    }

    private Set<String> consumedAssets() {
        return preferences.getStringSet("consumed_assets", Collections.emptySet());
    }

    void forget() throws IOException {
        synchronized (STORE_LOCK) {
            if (!clearReplacement().remove("enrollment").commit()) {
                throw new IOException("Unable to clear pairing data");
            }
        }
    }

    private SecretKey key(boolean create) throws Exception {
        KeyStore keyStore = KeyStore.getInstance("AndroidKeyStore");
        keyStore.load(null);
        if (keyStore.containsAlias(KEY_ALIAS)) {
            return (SecretKey) keyStore.getKey(KEY_ALIAS, null);
        }
        if (!create) {
            throw new IOException("Missing pairing key");
        }
        KeyGenerator generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore");
        generator.init(new KeyGenParameterSpec.Builder(KEY_ALIAS,
                KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
                .setKeySize(256)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .build());
        return generator.generateKey();
    }
}
