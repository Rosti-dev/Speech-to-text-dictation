# ProGuard rules for the SRS Android client.
# Keepers here are intentionally conservative because of the reflection used
# by kotlinx.serialization and Android's InputMethodService introspection.

# --- kotlinx.serialization ---
-keepattributes *Annotation*, InnerClasses
-dontnote kotlinx.serialization.**

# Keep serializable classes and their companion objects' serializers.
-keepclassmembers class kotlinx.serialization.json.** {
    *** Companion;
}
-keepclasseswithmembers class kotlinx.serialization.json.** {
    kotlinx.serialization.KSerializer serializer(...);
}

# Keep all @Serializable data classes (they live in com.srs.android.data).
-keep,includedescriptorclasses class com.srs.android.data.**$$serializer { *; }
-keepclassmembers class com.srs.android.data.** {
    *** Companion;
}
-keepclasseswithmembers class com.srs.android.data.** {
    kotlinx.serialization.KSerializer serializer(...);
}

# --- App entry points ---
-keep class com.srs.android.MainActivity { *; }
-keep class com.srs.android.SrsApplication { *; }
-keep class com.srs.android.ime.VoiceInputIMEService { *; }

# --- OkHttp internal platform adapters ---
-dontwarn okhttp3.internal.platform.**
-dontwarn org.conscrypt.**
-dontwarn org.bouncycastle.**
-dontwarn org.openjsse.**

# --- Tink / security-crypto compile-time annotations (not shipped) ---
-dontwarn com.google.errorprone.annotations.**
