package com.srs.android.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Mic
import androidx.compose.material.icons.filled.Pause
import androidx.compose.material.icons.filled.PlayArrow
import androidx.compose.material.icons.filled.Stop
import androidx.compose.material3.Button
import androidx.compose.material3.Icon
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Surface
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.unit.dp
import com.srs.android.R
import com.srs.android.audio.MeetingRecorder

/**
 * The long-form recording surface (meetings, lectures, calls).
 *
 * It is deliberately separate from the dictation card: a meeting is a
 * different job. It runs longer, it is cut into segments, it must survive the
 * screen turning off, and its text lands in History instead of the field the
 * user is typing in.
 */
@Composable
fun MeetingCard(
    recorder: MeetingRecorder,
    modifier: Modifier = Modifier,
    onCopyTranscript: (String) -> Unit,
) {
    val status by recorder.status.collectAsState()
    val elapsed by recorder.elapsedMs.collectAsState()
    val level by recorder.level.collectAsState()
    val segments by recorder.segmentCount.collectAsState()
    val transcript by recorder.transcript.collectAsState()

    val recording = status is MeetingRecorder.Status.Recording
    val paused = status is MeetingRecorder.Status.Paused
    val busy = status is MeetingRecorder.Status.Finishing
    val active = recording || paused || busy

    Surface(
        color = MaterialTheme.colorScheme.surface,
        shape = RoundedCornerShape(12.dp),
        tonalElevation = 1.dp,
        modifier = modifier.fillMaxWidth(),
    ) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            Text(stringResource(R.string.meeting_title), style = MaterialTheme.typography.titleSmall)
            Text(
                stringResource(R.string.meeting_desc),
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
            )

            Row(verticalAlignment = Alignment.CenterVertically) {
                Text(
                    formatElapsed(elapsed),
                    style = MaterialTheme.typography.headlineSmall,
                    fontFamily = FontFamily.Monospace,
                )
                Spacer(Modifier.width(12.dp))
                if (active) {
                    Text(
                        stringResource(R.string.meeting_segments, segments),
                        style = MaterialTheme.typography.bodySmall,
                    )
                }
            }

            // Microphone level meter. It is the quickest way to see that the
            // phone is actually capturing something.
            LinearProgressIndicator(
                progress = { (level / 100f).coerceIn(0f, 1f) },
                modifier = Modifier
                    .fillMaxWidth()
                    .height(6.dp),
            )

            when (val s = status) {
                is MeetingRecorder.Status.Failed -> Text(
                    s.message,
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.error,
                )
                MeetingRecorder.Status.Idle -> Text(
                    stringResource(R.string.meeting_idle),
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.6f),
                )
                else -> Unit
            }

            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                if (!active) {
                    Button(onClick = { recorder.start() }) {
                        Icon(Icons.Filled.Mic, contentDescription = null)
                        Spacer(Modifier.width(6.dp))
                        Text(stringResource(R.string.meeting_start))
                    }
                } else {
                    if (recording) {
                        OutlinedButton(onClick = { recorder.pause() }) {
                            Icon(Icons.Filled.Pause, contentDescription = null)
                            Spacer(Modifier.width(6.dp))
                            Text(stringResource(R.string.meeting_pause))
                        }
                    } else if (paused) {
                        OutlinedButton(onClick = { recorder.resume() }) {
                            Icon(Icons.Filled.PlayArrow, contentDescription = null)
                            Spacer(Modifier.width(6.dp))
                            Text(stringResource(R.string.meeting_resume))
                        }
                    }
                    OutlinedButton(onClick = { recorder.stop() }, enabled = !busy) {
                        Icon(Icons.Filled.Stop, contentDescription = null)
                        Spacer(Modifier.width(6.dp))
                        Text(stringResource(R.string.meeting_stop))
                    }
                    OutlinedButton(onClick = { recorder.discard() }, enabled = !busy) {
                        Text(stringResource(R.string.meeting_discard))
                    }
                }
            }

            if (active || transcript.isNotBlank()) {
                Text(
                    stringResource(R.string.meeting_transcript),
                    style = MaterialTheme.typography.labelMedium,
                )
                Surface(
                    color = MaterialTheme.colorScheme.surfaceVariant.copy(alpha = 0.5f),
                    shape = RoundedCornerShape(8.dp),
                    modifier = Modifier
                        .fillMaxWidth()
                        .heightIn(min = 80.dp, max = 300.dp),
                ) {
                    Box(Modifier.padding(12.dp)) {
                        Text(
                            text = transcript.ifBlank {
                                stringResource(R.string.meeting_waiting_first_segment)
                            },
                            style = MaterialTheme.typography.bodyMedium,
                            fontFamily = FontFamily.Monospace,
                        )
                    }
                }
                if (transcript.isNotBlank()) {
                    OutlinedButton(onClick = { onCopyTranscript(transcript) }) {
                        Text(stringResource(R.string.meeting_copy))
                    }
                }
            }
        }
    }
}

/** mm:ss, or h:mm:ss once the meeting passes an hour. */
private fun formatElapsed(ms: Long): String {
    val total = (ms / 1000).coerceAtLeast(0)
    val hours = total / 3600
    val minutes = (total % 3600) / 60
    val seconds = total % 60
    return if (hours > 0) {
        "%d:%02d:%02d".format(hours, minutes, seconds)
    } else {
        "%02d:%02d".format(minutes, seconds)
    }
}

/**
 * The meeting-specific settings: how long one segment is and whether calls
 * are recorded automatically.
 */
@Composable
fun MeetingSettings(
    segmentMillis: Int,
    recordCalls: Boolean,
    onSegmentMillis: (Int) -> Unit,
    onRecordCalls: (Boolean) -> Unit,
    modifier: Modifier = Modifier,
) {
    Surface(
        color = MaterialTheme.colorScheme.surface,
        shape = RoundedCornerShape(12.dp),
        tonalElevation = 1.dp,
        modifier = modifier.fillMaxWidth(),
    ) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            Text(
                stringResource(R.string.meeting_segment_length),
                style = MaterialTheme.typography.titleSmall,
            )
            Text(
                stringResource(R.string.meeting_segment_length_desc),
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
            )
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                for (minutes in listOf(1, 5, 10, 30)) {
                    val millis = minutes * 60_000
                    val label = stringResource(R.string.meeting_segment_minutes, minutes)
                    // Active choice is filled, the others outlined. The old
                    // version disabled the selected one, so it looked greyed out.
                    if (segmentMillis == millis) {
                        Button(onClick = { onSegmentMillis(millis) }) { Text(label) }
                    } else {
                        OutlinedButton(onClick = { onSegmentMillis(millis) }) { Text(label) }
                    }
                }
            }
            Row(verticalAlignment = Alignment.CenterVertically) {
                Column(Modifier.weight(1f)) {
                    Text(
                        stringResource(R.string.meeting_record_calls),
                        style = MaterialTheme.typography.bodyLarge,
                    )
                    Text(
                        stringResource(R.string.meeting_record_calls_desc),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                    )
                }
                Switch(checked = recordCalls, onCheckedChange = { onRecordCalls(it) })
            }
        }
    }
}
