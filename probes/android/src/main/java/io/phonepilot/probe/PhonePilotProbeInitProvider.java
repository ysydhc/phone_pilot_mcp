package io.phonepilot.probe;

import android.content.ContentProvider;
import android.content.ContentValues;
import android.content.Context;
import android.content.pm.ApplicationInfo;
import android.database.Cursor;
import android.net.Uri;
import android.os.Bundle;

/**
 * Zero-code auto-initializer for Debug builds.
 * Reads optional manifest meta-data {@code io.phonepilot.probe.PORT} (default 18999).
 */
public final class PhonePilotProbeInitProvider extends ContentProvider {

    private static final String META_PORT = "io.phonepilot.probe.PORT";

    @Override
    public boolean onCreate() {
        Context ctx = getContext();
        if (ctx == null) {
            return false;
        }
        int port = PhonePilotProbe.DEFAULT_PORT;
        try {
            ApplicationInfo ai = ctx.getPackageManager()
                    .getApplicationInfo(ctx.getPackageName(), 128); // GET_META_DATA
            Bundle meta = ai != null ? ai.metaData : null;
            if (meta != null && meta.containsKey(META_PORT)) {
                port = meta.getInt(META_PORT, PhonePilotProbe.DEFAULT_PORT);
            }
        } catch (Throwable ignored) {
        }
        PhonePilotProbe.start(port);
        return true;
    }

    @Override
    public Cursor query(Uri u, String[] p, String s, String[] sa, String so) { return null; }

    @Override
    public String getType(Uri u) { return null; }

    @Override
    public Uri insert(Uri u, ContentValues v) { return null; }

    @Override
    public int delete(Uri u, String s, String[] sa) { return 0; }

    @Override
    public int update(Uri u, ContentValues v, String s, String[] sa) { return 0; }
}
