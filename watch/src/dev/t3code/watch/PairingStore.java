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
    private final SharedPreferences preferences;

    PairingStore(Context context) {
        preferences = context.getSharedPreferences("pairing", Context.MODE_PRIVATE);
    }

    boolean hasEnrollment() {
        return preferences.contains("enrollment");
    }

    Enrollment load() throws Exception {
        String stored = preferences.getString("enrollment", null);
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
        SharedPreferences.Editor change = preferences.edit()
                .putString("enrollment", Base64.encodeToString(bytes, Base64.NO_WRAP));
        if (assetDigest != null) {
            Set<String> consumed = new HashSet<>(consumedAssets());
            consumed.add(assetDigest);
            change.putStringSet("consumed_assets", consumed);
        }
        if (!change.commit()) {
            throw new IOException("Unable to save pairing data");
        }
    }

    boolean hasImportedAsset(String digest) {
        return consumedAssets().contains(digest);
    }

    private Set<String> consumedAssets() {
        return preferences.getStringSet("consumed_assets", Collections.emptySet());
    }

    void forget() throws IOException {
        if (!preferences.edit().remove("enrollment").commit()) {
            throw new IOException("Unable to clear pairing data");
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
