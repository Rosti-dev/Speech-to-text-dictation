package com.srs.android.ui

import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.DatePickerDialog
import androidx.compose.material3.DateRangePicker
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.rememberDateRangePickerState
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import com.srs.android.R
import java.time.Instant
import java.time.LocalDate
import java.time.ZoneOffset

/**
 * Shared custom date-range picker for the History and Notes multi-select
 * bars. The picker reports UTC-midnight millis, converted back to local dates
 * (UTC), and the confirm button stays disabled until a valid start <= end
 * range is chosen.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun DateRangeDialog(
    onDismiss: () -> Unit,
    onApply: (LocalDate, LocalDate) -> Unit,
) {
    val state = rememberDateRangePickerState()
    val startMs = state.selectedStartDateMillis
    val endMs = state.selectedEndDateMillis
    val valid = startMs != null && endMs != null && startMs <= endMs

    DatePickerDialog(
        onDismissRequest = onDismiss,
        confirmButton = {
            TextButton(
                onClick = {
                    val s = startMs ?: return@TextButton
                    val e = endMs ?: return@TextButton
                    if (s <= e) {
                        onApply(
                            Instant.ofEpochMilli(s).atZone(ZoneOffset.UTC).toLocalDate(),
                            Instant.ofEpochMilli(e).atZone(ZoneOffset.UTC).toLocalDate(),
                        )
                    }
                },
                enabled = valid,
            ) {
                Text(stringResource(R.string.ui_range_apply))
            }
        },
        dismissButton = {
            TextButton(onClick = onDismiss) {
                Text(stringResource(R.string.history_cancel))
            }
        },
    ) {
        DateRangePicker(
            state = state,
            modifier = Modifier
                .fillMaxWidth()
                .heightIn(max = 500.dp),
            title = {
                Text(
                    stringResource(R.string.ui_range_title),
                    modifier = Modifier.padding(start = 24.dp, top = 16.dp, end = 12.dp),
                )
            },
        )
    }
}
