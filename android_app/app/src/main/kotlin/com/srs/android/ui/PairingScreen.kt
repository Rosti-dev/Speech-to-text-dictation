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
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import com.srs.android.R
import com.srs.android.ui.SrsViewModel.PairingState

/**
 * The very first screen the user sees on a fresh install. Collects the host
 * endpoint and the 12-character PIN minted by the host tray, submits to
 * /pair/complete, and on success stores the bearer token + endpoint.
 *
 * Once paired the parent route will swap to MainScreen, so this composable
 * never needs to navigate on its own.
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
    var deviceName by remember { mutableStateOf(defaultDevice) }
    var pin by remember { mutableStateOf("") }
    val pairingState by vm.pairingState.collectAsState()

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

        OutlinedTextField(
            value = host,
            onValueChange = { host = it },
            label = { Text(stringResource(R.string.ui_pair_host_label)) },
            placeholder = { Text("192.168.1.50") },
            singleLine = true,
            modifier = Modifier.fillMaxWidth(),
        )
        OutlinedTextField(
            value = port,
            onValueChange = { port = it.filter(Char::isDigit).take(5) },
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
        OutlinedTextField(
            value = pin,
            onValueChange = { pin = it.uppercase().filter { c -> c.isLetterOrDigit() }.take(12) },
            label = { Text(stringResource(R.string.ui_pair_pin_label)) },
            singleLine = true,
            visualTransformation = PasswordVisualTransformation(),
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password),
            modifier = Modifier.fillMaxWidth(),
            textStyle = LocalTextStyle.current.copy(fontFamily = FontFamily.Monospace),
        )

        when (val s = pairingState) {
            is PairingState.Idle, is PairingState.InFlight -> Unit
            is PairingState.Done -> Text(
                stringResource(R.string.ui_pair_success, s.deviceName),
                color = MaterialTheme.colorScheme.primary,
            )
            is PairingState.Failed -> ErrorBlock(s.message, s.detail)
        }

        Button(
            onClick = {
                vm.pair(
                    SrsViewModel.PairParams(
                        host = host,
                        port = port.toIntOrNull() ?: 0,
                        deviceName = deviceName,
                        pin = pin,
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
