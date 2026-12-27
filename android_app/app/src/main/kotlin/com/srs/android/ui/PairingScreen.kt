package com.srs.android.ui

import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.ExpandLess
import androidx.compose.material.icons.filled.ExpandMore
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.srs.android.R
import com.srs.android.data.HostUrl
import com.srs.android.ui.SrsViewModel.PairingState

/**
 * Pairing v3 (method 3): the phone connects to the host over HTTPS, both sides
 * show the same 12-character matching code, the user taps "Codes match" and
 * the host operator clicks Allow. No PIN, no QR. Once paired the parent route
 * swaps to MainScreen, so this composable never navigates on its own.
 */
@Composable
fun PairingScreen(
    vm: SrsViewModel,
    defaultHost: String,
    defaultPort: Int,
    defaultDevice: String,
    modifier: Modifier = Modifier,
) {
    var host by remember { mutableStateOf(defaultHost) }
    var port by remember { mutableStateOf(defaultPort.toString()) }
    var portEdited by remember { mutableStateOf(false) }
    var deviceName by remember { mutableStateOf(defaultDevice) }
    var requestedRole by rememberSaveable { mutableStateOf("guest") }
    val pairingState by vm.pairingState.collectAsState()
    val isPaired by vm.isPaired.collectAsState()
    val showForm = pairingState is PairingState.Idle ||
        pairingState is PairingState.InFlight ||
        pairingState is PairingState.Failed ||
        (pairingState is PairingState.Done && !isPaired)

    Column(
        modifier = modifier
            .fillMaxSize()
            .verticalScroll(rememberScrollState())
            .padding(horizontal = 24.dp, vertical = 36.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        Text(
            stringResource(R.string.ui_pair_title),
            style = MaterialTheme.typography.headlineSmall,
        )
        Text(
            stringResource(R.string.ui_pair_desc),
            style = MaterialTheme.typography.bodyMedium,
            color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
        )

        if (showForm) {
            OutlinedTextField(
                value = host,
                onValueChange = { host = it },
                label = { Text(stringResource(R.string.ui_pair_host_label)) },
                placeholder = { Text("https://192.168.1.50") },
                singleLine = true,
                modifier = Modifier.fillMaxWidth(),
            )
            OutlinedTextField(
                value = port,
                onValueChange = {
                    portEdited = true
                    port = it.filter(Char::isDigit).take(5)
                },
                label = { Text(stringResource(R.string.port)) },
                singleLine = true,
                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                modifier = Modifier.fillMaxWidth(),
            )
            OutlinedTextField(
                value = deviceName,
                onValueChange = { deviceName = it },
                label = { Text(stringResource(R.string.ui_pair_device_label)) },
                placeholder = { Text("android") },
                singleLine = true,
                modifier = Modifier.fillMaxWidth(),
            )
            Text(
                stringResource(R.string.ui_pair_role_choose),
                style = MaterialTheme.typography.bodyMedium,
            )
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                FilterChip(
                    selected = requestedRole == "guest",
                    onClick = { requestedRole = "guest" },
                    label = { Text(stringResource(R.string.ui_pair_role_guest)) },
                )
                FilterChip(
                    selected = requestedRole == "owner",
                    onClick = { requestedRole = "owner" },
                    label = { Text(stringResource(R.string.ui_pair_role_owner)) },
                )
            }
            if (requestedRole == "owner") {
                Text(
                    stringResource(R.string.ui_pair_owner_hint),
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                )
            }
        }

        when (val s = pairingState) {
            is PairingState.Idle, is PairingState.InFlight -> Unit
            is PairingState.Codes -> {
                Text(
                    stringResource(R.string.ui_pair_code_title),
                    style = MaterialTheme.typography.titleMedium,
                )
                Text(
                    stringResource(R.string.ui_pair_role_label, roleLabel(s.role)),
                    style = MaterialTheme.typography.bodyMedium,
                )
                MatchingCode(s.code)
                Text(
                    stringResource(R.string.ui_pair_code_hint),
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                )
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    Button(
                        onClick = { vm.confirmPairing() },
                        modifier = Modifier.weight(1f),
                    ) {
                        Text(stringResource(R.string.ui_pair_codes_match))
                    }
                    OutlinedButton(onClick = { vm.cancelPairing() }) {
                        Text(stringResource(R.string.ui_pair_cancel))
                    }
                }
            }
            is PairingState.WaitingForHost -> {
                Text(
                    stringResource(R.string.ui_pair_code_title),
                    style = MaterialTheme.typography.titleMedium,
                )
                Text(
                    stringResource(R.string.ui_pair_role_label, roleLabel(s.role)),
                    style = MaterialTheme.typography.bodyMedium,
                )
                MatchingCode(s.code)
                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(10.dp),
                ) {
                    CircularProgressIndicator(
                        modifier = Modifier.size(20.dp),
                        strokeWidth = 2.dp,
                    )
                    Text(
                        stringResource(R.string.ui_pair_waiting_host),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                    )
                }
                OutlinedButton(
                    onClick = { vm.cancelPairing() },
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Text(stringResource(R.string.ui_pair_cancel))
                }
            }
            is PairingState.Done -> Text(
                stringResource(R.string.ui_pair_success, s.deviceName, roleLabel(s.role)),
                color = MaterialTheme.colorScheme.primary,
            )
            is PairingState.Failed -> ErrorBlock(s.message, s.detail)
        }

        if (showForm) {
            Button(
                onClick = {
                    val entryPort = HostUrl.parseEntry(host)?.port
                    val effectivePort = if (!portEdited && entryPort != null) {
                        entryPort
                    } else {
                        port.toIntOrNull() ?: entryPort ?: 0
                    }
                    vm.pair(
                        SrsViewModel.PairParams(
                            host = host,
                            port = effectivePort,
                            deviceName = deviceName,
                            role = requestedRole,
                        )
                    )
                },
                enabled = pairingState !is PairingState.InFlight,
                modifier = Modifier.fillMaxWidth(),
            ) {
                Text(
                    if (pairingState is PairingState.InFlight) stringResource(R.string.ui_pairing_in_progress)
                    else stringResource(R.string.ui_pair)
                )
            }

            Spacer(modifier = Modifier.height(8.dp))
            Text(
                stringResource(R.string.ui_pair_host_hint),
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.6f),
            )
        }
    }
}

@Composable
private fun MatchingCode(code: String) {
    Text(
        code,
        fontFamily = FontFamily.Monospace,
        fontWeight = FontWeight.Bold,
        style = MaterialTheme.typography.headlineSmall,
        letterSpacing = 3.sp,
        color = MaterialTheme.colorScheme.onSurface,
    )
}

@Composable
private fun roleLabel(role: String): String = stringResource(
    if (role == "owner") R.string.ui_pair_role_owner else R.string.ui_pair_role_guest
)

/**
 * Friendly pairing-failure headline with the raw server/network detail tucked
 * away behind an expandable, copyable line (never the headline itself).
 */
@Composable
private fun ErrorBlock(headline: String, detail: String?) {
    val context = LocalContext.current
    var expanded by remember { mutableStateOf(false) }

    Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
        Text(
            headline,
            color = MaterialTheme.colorScheme.error,
            style = MaterialTheme.typography.bodyMedium,
        )
        detail?.let { raw ->
            Row(
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(4.dp),
            ) {
                TextButton(onClick = { expanded = !expanded }, contentPadding = PaddingValues(0.dp)) {
                    Icon(
                        if (expanded) Icons.Filled.ExpandLess else Icons.Filled.ExpandMore,
                        contentDescription = null,
                        Modifier.size(18.dp),
                    )
                    Spacer(Modifier.width(4.dp))
                    Text(
                        stringResource(R.string.pair_error_detail_label),
                        style = MaterialTheme.typography.labelSmall,
                        color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                    )
                }
                Spacer(Modifier.weight(1f))
                TextButton(
                    onClick = {
                        val cm = context.getSystemService(android.content.Context.CLIPBOARD_SERVICE)
                            as android.content.ClipboardManager
                        cm.setPrimaryClip(
                            android.content.ClipData.newPlainText("pairing error", raw)
                        )
                    },
                    contentPadding = PaddingValues(0.dp),
                ) {
                    Text(
                        stringResource(R.string.ui_copy),
                        style = MaterialTheme.typography.labelSmall,
                        color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.7f),
                    )
                }
            }
            if (expanded) {
                Surface(
                    color = MaterialTheme.colorScheme.surfaceVariant.copy(alpha = 0.6f),
                    shape = MaterialTheme.shapes.small,
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Text(
                        raw,
                        modifier = Modifier.padding(10.dp),
                        fontFamily = FontFamily.Monospace,
                        style = MaterialTheme.typography.bodySmall,
                    )
                }
            }
        }
    }
}
