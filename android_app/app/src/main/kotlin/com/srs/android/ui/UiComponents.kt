package com.srs.android.ui

import androidx.compose.foundation.ExperimentalFoundationApi
import androidx.compose.foundation.LocalIndication
import androidx.compose.foundation.background
import androidx.compose.foundation.combinedClickable
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Mic
import androidx.compose.material.icons.filled.Stop
import androidx.compose.material.icons.outlined.ContentCopy
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.srs.android.R
import com.srs.android.audio.RecordingPipeline
import com.srs.android.data.DebugLog
import com.srs.android.data.HealthMonitor
import com.srs.android.data.LogShipper

/**
 * Diagnostic tiles surfaced on the Main screen: status, latest response
 * timing, last HTTP code, current chunk file index, and any error text.
 * Rendered as a compact stack of labeled monospace rows.
 */
@Composable
fun DiagnosticsPanel(
    pipelineState: RecordingPipeline.State,
    health: HealthMonitor.Status,
    lastError: String?,
    lastLatencyMs: Long?,
    lastChunkIndex: Int,
    modifier: Modifier = Modifier,
) {
    Column(
        modifier = modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(8.dp))
            .background(MaterialTheme.colorScheme.surfaceVariant.copy(alpha = 0.6f))
            .padding(12.dp),
        verticalArrangement = Arrangement.spacedBy(4.dp),
    ) {
        Text(
            stringResource(R.string.ui_diagnostics),
            style = MaterialTheme.typography.labelLarge,
            fontWeight = FontWeight.Bold,
            color = MaterialTheme.colorScheme.onSurface,
        )
        val stateLabel = stringResource(R.string.ui_label_state)
        val healthLabelText = stringResource(R.string.ui_label_health)
        val healthDetailLabelText = stringResource(R.string.ui_label_health_detail)
        val lastErrorLabel = stringResource(R.string.ui_label_last_error)
        val lastAsrLabel = stringResource(R.string.ui_label_last_asr)
        val chunkIndexLabel = stringResource(R.string.ui_label_chunk_index)
        val rows = buildList {
            add(stateLabel to pipelineState.name)
            add(healthLabelText to healthLabel(health))
            add(healthDetailLabelText to healthDetail(health))
            lastError?.let { add(lastErrorLabel to it) }
            lastLatencyMs?.let { add(lastAsrLabel to "$it ms") }
            add(chunkIndexLabel to lastChunkIndex.toString())
        }
        rows.forEach { (label, value) ->
            Row(Modifier.fillMaxWidth()) {
                Text(
                    "$label:",
                    modifier = Modifier.weight(0.35f),
                    fontFamily = FontFamily.Monospace,
                    style = MaterialTheme.typography.bodySmall,
                )
                Text(
                    value,
                    modifier = Modifier.weight(0.65f),
                    fontFamily = FontFamily.Monospace,
                    style = MaterialTheme.typography.bodySmall,
                )
            }
        }
    }
}

@Composable
private fun healthLabel(h: HealthMonitor.Status): String = when (h) {
    HealthMonitor.Status.Idle -> stringResource(R.string.ui_health_idle)
    is HealthMonitor.Status.Ok -> h.label
    is HealthMonitor.Status.Http -> stringResource(R.string.ui_health_http, h.code)
    is HealthMonitor.Status.Unauthorized -> stringResource(R.string.ui_health_auth, h.code)
    is HealthMonitor.Status.Unreachable -> stringResource(R.string.ui_health_down)
    is HealthMonitor.Status.IdentityProblem -> stringResource(R.string.host_identity_changed)
}

@Composable
private fun healthDetail(h: HealthMonitor.Status): String = when (h) {
    HealthMonitor.Status.Idle -> stringResource(R.string.ui_health_not_polled)
    is HealthMonitor.Status.Ok -> "model=${h.model ?: "?"}, loaded=${h.loaded}, ready=${h.ready}, phase=${h.phase ?: "?"}"
    is HealthMonitor.Status.Http -> stringResource(R.string.ui_health_server_response, h.code)
    is HealthMonitor.Status.Unauthorized -> stringResource(R.string.ui_health_token_expired, h.code)
    is HealthMonitor.Status.Unreachable -> h.message
    is HealthMonitor.Status.IdentityProblem -> h.message
}

/**
 * A one-tap copy action button. Returns the text it copied so callers can
 * show a quick Snackbar confirmation.
 */
@Composable
fun CopyButton(
    text: String,
    onCopy: () -> Unit,
    modifier: Modifier = Modifier,
) {
    OutlinedButton(onClick = onCopy, modifier = modifier, enabled = text.isNotBlank()) {
        Icon(Icons.Outlined.ContentCopy, contentDescription = stringResource(R.string.ui_copy))
        Spacer(Modifier.width(8.dp))
        Text(stringResource(R.string.ui_copy))
    }
}

/**
 * The big recording toggle FAB. Two states:
 * - IDLE → big green microphone FAB (start).
 * - RECORDING/STREAMING/UPLOADING → big red stop FAB (stop).
 *
 * [onLongPress] (optional) fires on a long press instead of the click, with
 * the platform long-press haptic. The main screen uses it to toggle the
 * floating mic button without starting a recording.
 */
@OptIn(ExperimentalFoundationApi::class)
@Composable
fun RecordToggle(
    state: RecordingPipeline.State,
    onStart: () -> Unit,
    onStop: () -> Unit,
    modifier: Modifier = Modifier,
    onLongPress: (() -> Unit)? = null,
) {
    val recording = state == RecordingPipeline.State.RECORDING ||
                    state == RecordingPipeline.State.STREAMING ||
                    state == RecordingPipeline.State.UPLOADING
    val container = if (recording) MaterialTheme.colorScheme.error
                    else MaterialTheme.colorScheme.primary
    val content = if (recording) MaterialTheme.colorScheme.onError
                  else MaterialTheme.colorScheme.onPrimary
    val shape = RoundedCornerShape(28.dp)
    val interactionSource = remember { MutableInteractionSource() }
    val indication = LocalIndication.current
    Surface(
        shape = shape,
        color = container,
        contentColor = content,
        shadowElevation = 6.dp,
        modifier = modifier
            .size(96.dp)
            // No clip here: the Surface clips itself and an outer clip kills
            // shadowElevation.
            .combinedClickable(
                interactionSource = interactionSource,
                indication = indication,
                role = Role.Button,
                onClick = if (recording) onStop else onStart,
                onLongClick = onLongPress,
            ),
    ) {
        Box(Modifier.fillMaxSize(), contentAlignment = Alignment.Center) {
            if (recording) Icon(Icons.Filled.Stop, contentDescription = stringResource(R.string.ui_cd_stop))
            else Icon(Icons.Filled.Mic, contentDescription = stringResource(R.string.ui_cd_record))
        }
    }
}

/**
 * Compact pill showing connection health; used inline next to the live
 * transcript card.
 */
@Composable
fun HealthPill(health: HealthMonitor.Status, modifier: Modifier = Modifier) {
    val (bg, label) = when (health) {
        HealthMonitor.Status.Idle -> MaterialTheme.colorScheme.surfaceVariant to "-"
        is HealthMonitor.Status.Ok -> (if (health.ready) MaterialTheme.colorScheme.primary
            else MaterialTheme.colorScheme.tertiary) to health.label
        is HealthMonitor.Status.Http -> MaterialTheme.colorScheme.tertiary to
            stringResource(R.string.ui_health_http, health.code)
        is HealthMonitor.Status.Unauthorized -> MaterialTheme.colorScheme.tertiary to
            stringResource(R.string.ui_health_auth_short)
        is HealthMonitor.Status.Unreachable -> MaterialTheme.colorScheme.error to
            stringResource(R.string.ui_health_down)
        is HealthMonitor.Status.IdentityProblem -> MaterialTheme.colorScheme.error to
            stringResource(R.string.host_identity_changed)
    }
    // Dot only: colour carries the state (green ready, amber loading, red
    // offline) and the label stays for accessibility. No text keeps the header
    // compact so the action icons fit on narrow phones.
    Surface(
        color = bg.copy(alpha = 0.18f),
        shape = RoundedCornerShape(50),
        modifier = modifier.semantics { contentDescription = label },
    ) {
        Box(
            Modifier.padding(horizontal = 9.dp, vertical = 9.dp),
            contentAlignment = Alignment.Center,
        ) {
            Box(Modifier.size(10.dp).clip(RoundedCornerShape(50)).background(bg))
        }
    }
}

/**
 * Scrollable view of the shared [DebugLog]. The same log gets writes from
 * both the in-app pipeline and the IME so the user can see exactly what
 * happened during a transcription / pairing / clipboard round-trip without
 * needing logcat.
 *
 * "Copy all" emits the entire log as a single text block (timestamped line
 * per event). "Clear" empties it. Both actions themselves log to the log so
 * the user knows an action was attempted.
 */
@Composable
fun DebugLogPanel(
    entries: List<DebugLog.Entry>,
    onCopyAll: () -> Unit,
    onClear: () -> Unit,
    sendingLogs: Boolean = false,
    onToggleSendLogs: (Boolean) -> Unit = {},
    shipperStatus: LogShipper.LogShipperStatus = LogShipper.LogShipperStatus(),
    modifier: Modifier = Modifier,
) {
    Column(
        modifier = modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(8.dp))
            .background(MaterialTheme.colorScheme.surfaceVariant.copy(alpha = 0.6f))
            .padding(12.dp),
        verticalArrangement = Arrangement.spacedBy(4.dp),
    ) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            Text(
                stringResource(R.string.ui_debug_log_title, entries.size),
                style = MaterialTheme.typography.labelLarge,
                fontWeight = FontWeight.Bold,
                modifier = Modifier.weight(1f),
            )
            OutlinedButton(onClick = onCopyAll) {
                Icon(Icons.Outlined.ContentCopy, contentDescription = null)
                Spacer(Modifier.width(4.dp)); Text(stringResource(R.string.ui_copy))
            }
            Spacer(Modifier.width(8.dp))
            OutlinedButton(onClick = onClear) { Text(stringResource(R.string.ui_clear)) }
        }
        // Auto-send header: toggle + last-sent / queue / last-error summary.
        Row(
            verticalAlignment = Alignment.CenterVertically,
            modifier = Modifier.fillMaxWidth(),
        ) {
            Text(
                stringResource(
                    R.string.ui_debug_auto_send,
                    stringResource(if (sendingLogs) R.string.ui_toggle_on else R.string.ui_toggle_off),
                ),
                style = MaterialTheme.typography.labelSmall,
                modifier = Modifier.weight(1f),
            )
            if (shipperStatus.queueDepth > 0) {
                Text(
                    "queued=${shipperStatus.queueDepth}",
                    style = MaterialTheme.typography.labelSmall,
                )
            }
            shipperStatus.lastError?.let {
                Text(
                    "err=${it.take(40)}",
                    style = MaterialTheme.typography.labelSmall,
                    color = MaterialTheme.colorScheme.error,
                )
            }
            shipperStatus.lastSentAtMs.let { ts ->
                if (ts > 0) {
                    val ago = (System.currentTimeMillis() - ts) / 1000
                    Text(
                        stringResource(R.string.ui_debug_sent_ago, ago),
                        style = MaterialTheme.typography.labelSmall,
                    )
                }
            }
            Spacer(Modifier.width(8.dp))
            Switch(checked = sendingLogs, onCheckedChange = onToggleSendLogs)
        }
        Surface(
            color = MaterialTheme.colorScheme.background.copy(alpha = 0.6f),
            shape = RoundedCornerShape(6.dp),
            modifier = Modifier
                .fillMaxWidth()
                .heightIn(max = 220.dp),
        ) {
            if (entries.isEmpty()) {
                Text(
                    stringResource(R.string.ui_debug_no_events),
                    modifier = Modifier.padding(8.dp),
                    style = MaterialTheme.typography.bodySmall,
                )
            } else {
                LazyColumn(
                    Modifier.fillMaxWidth().padding(4.dp),
                    verticalArrangement = Arrangement.spacedBy(2.dp),
                ) {
                    items(entries, key = { it.timestampMs.toString() + it.message.hashCode() }) { e ->
                        val time = java.text.DateFormat.getTimeInstance(
                            java.text.DateFormat.MEDIUM
                        ).format(java.util.Date(e.timestampMs))
                        Text(
                            "[$time ${e.tag.s}] ${e.message}${e.detail?.let { " $it" } ?: ""}",
                            fontFamily = FontFamily.Monospace,
                            style = MaterialTheme.typography.bodySmall,
                        )
                    }
                }
            }
        }
    }
}
