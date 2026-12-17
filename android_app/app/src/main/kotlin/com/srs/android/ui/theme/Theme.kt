package com.srs.android.ui.theme

import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.darkColorScheme
import androidx.compose.material3.lightColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.ui.graphics.Color

/**
 * Material3 theme with two named color schemes. Dark is the default because
 * the app lives in the foreground while the user dictates and a dark canvas
 * reads better during long dictation sessions.
 */

private val Green = Color(0xFF22C55E)
private val GreenDark = Color(0xFF15803D)
private val Red = Color(0xFFEF4444)
private val Amber = Color(0xFFF59E0B)
private val Slate5 = Color(0xFF0F172A)
private val Slate6 = Color(0xFF1E293B)
private val Slate2 = Color(0xFFE2E8F0)
private val Slate3 = Color(0xFFCBD5E1)
private val Slate9 = Color(0xFF0F172A)

private val LightColors = lightColorScheme(
    primary = GreenDark,
    onPrimary = Color.White,
    secondary = Slate9,
    error = Red,
    background = Slate2,
    surface = Color.White,
    surfaceVariant = Slate3,
)

private val DarkColors = darkColorScheme(
    primary = Green,
    onPrimary = Color.Black,
    secondary = Color.White,
    error = Red,
    tertiary = Amber,
    background = Slate5,
    surface = Slate6,
    surfaceVariant = Slate5,
)

@Composable
fun SrsTheme(
    useDark: Boolean = true,
    content: @Composable () -> Unit
) {
    MaterialTheme(
        colorScheme = if (useDark) DarkColors else LightColors,
        content = content,
    )
}
