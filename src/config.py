"""Configuration loading and validation for SpeechRecognitionSystem."""

import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import yaml

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


@dataclass
class AudioConfig:
    sample_rate: int = 16000
    device: Optional[str] = None


@dataclass
class VADConfig:
    silence_threshold: float = 5.0
    sensitivity: float = 0.5
    frame_size: int = 1536


@dataclass
class ParakeetConfig:
    model_id: str = "nvidia/parakeet-tdt-0.6b-v3"
    chunk_seconds: float = 30.0
    chunk_overlap_seconds: float = 0.25


@dataclass
class ParakeetSpeakersConfig:
    """Experimental Parakeet + speaker-diarization model entry.

    Kept separate from ``parakeet`` so the proven dictation path is
    untouched. Diarization runs in an isolated worker process.
    """

    diarization_model: str = "nvidia/diar_streaming_sortformer_4spk-v2.1"
    # Recordings shorter than this stay plain text: live dictation has
    # one speaker and labels would only add clutter.
    min_seconds: float = 60.0
    include_timestamps: bool = True


@dataclass
class GraniteConfig:
    model_id: str = "ibm-granite/granite-4.0-1b-speech"


@dataclass
class CanaryConfig:
    model_id: str = "nvidia/canary-1b-v2"
    language: str = "en"


@dataclass
class CohereConfig:
    model_id: str = "CohereLabs/cohere-transcribe-03-2026"
    language: str = "en"


@dataclass
class ArkAsrConfig:
    # Chunking for the ARK-ASR checkpoint. The model's chat template is
    # built for a 30 s window; a 29 s chunk leaves headroom for the
    # overlap and the temp-WAV boundary.
    chunk_seconds: float = 29.0
    chunk_overlap_seconds: float = 0.25


@dataclass
class APIEndpointConfig:
    url: str = "https://127.0.0.1"
    port: int = 9000
    token: str = ""
    timeout_seconds: float = 120.0
    # Alternate routes to the same host (Tailscale, WireGuard, second LAN).
    # Tried in order after the primary; the client also persists addresses
    # learned from the host's /health response.
    fallback_urls: list[str] = field(default_factory=list)


@dataclass
class ModelConfig:
    active: str = "moonshine"
    device: str = "auto"
    auto_unload_minutes: int = 360
    canary: CanaryConfig = field(default_factory=CanaryConfig)
    parakeet: ParakeetConfig = field(default_factory=ParakeetConfig)
    parakeet_speakers: ParakeetSpeakersConfig = field(
        default_factory=ParakeetSpeakersConfig
    )
    granite: GraniteConfig = field(default_factory=GraniteConfig)
    cohere: CohereConfig = field(default_factory=CohereConfig)
    ark_asr: ArkAsrConfig = field(default_factory=ArkAsrConfig)
    api_endpoint: APIEndpointConfig = field(default_factory=APIEndpointConfig)


@dataclass
class OutputConfig:
    clipboard_restore_delay: float = 5.0


@dataclass
class HistoryConfig:
    max_entries: int = 20


@dataclass
class AppConfig:
    log_level: str = "INFO"
    autoupdate: bool = False


@dataclass
class HotkeyConfig:
    # Ctrl+Alt+F9 avoids common browser/Bitwarden bindings such as Ctrl+Shift+Y.
    combo: str = "ctrl+alt+f9"
    combo2: str = ""
    combo3: Optional[str] = ""
    # Push-to-talk: hold to record, release to stop. Empty/None = off.
    ptt_combo: Optional[str] = None


@dataclass
class APIHostConfig:
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 9000
    # Loopback-only admin surface (paired-device management, model
    # switching).  Public surface is api_host.host:api_host.port.
    admin_port: int = 9001
    # SECURITY: allow paired remote clients to paste transcripts/text on
    # this host's desktop. This is remote typing; default off.
    allow_remote_host_output: bool = False

    # Optional upload caps for /asr and /v1/audio/transcriptions.
    # Long recordings are spilled to disk and transcribed in 30-minute
    # windows, so these are safety valves, not practical limits. 0 keeps
    # the built-in ceilings (2 GiB raw upload, 6 h decoded audio); a
    # positive value overrides them on a LAN-exposed host.
    max_upload_mb: int = 0
    max_audio_minutes: int = 0
    # Unique queued/running API jobs. Duplicates do not consume another slot.
    max_pending_jobs: int = 64
    max_pending_jobs_per_client: int = 32


@dataclass
class Config:
    app: AppConfig = field(default_factory=AppConfig)
    hotkey: HotkeyConfig = field(default_factory=HotkeyConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    vad: VADConfig = field(default_factory=VADConfig)
    model: ModelConfig = field(default_factory=ModelConfig)
    output: OutputConfig = field(default_factory=OutputConfig)
    history: HistoryConfig = field(default_factory=HistoryConfig)
    api_host: APIHostConfig = field(default_factory=APIHostConfig)


def get_config_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home()))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "speechrecognition"


def load_config(config_path: Optional[str] = None) -> Config:
    if config_path:
        path = Path(config_path)
    else:
        path = Path(__file__).parent.parent / "config.yaml"

    if not path.exists():
        return Config()

    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    cfg = Config()

    if "app" in raw:
        cfg.app = AppConfig(
            **{
                k: v
                for k, v in raw["app"].items()
                if k in AppConfig.__dataclass_fields__
            }
        )

    if "hotkey" in raw:
        cfg.hotkey = HotkeyConfig(
            **{
                k: v
                for k, v in raw["hotkey"].items()
                if k in HotkeyConfig.__dataclass_fields__
            }
        )

    if "audio" in raw:
        cfg.audio = AudioConfig(
            **{
                k: v
                for k, v in raw["audio"].items()
                if k in AudioConfig.__dataclass_fields__
            }
        )

    if "vad" in raw:
        vad_raw = {
            k: v for k, v in raw["vad"].items() if k in VADConfig.__dataclass_fields__
        }
        if "sensitivity" in vad_raw:
            vad_raw["sensitivity"] = max(0.0, min(1.0, float(vad_raw["sensitivity"])))
        if "silence_threshold" in vad_raw:
            vad_raw["silence_threshold"] = max(
                1.0, min(30.0, float(vad_raw["silence_threshold"]))
            )
        if "frame_size" in vad_raw:
            valid_sizes = {512, 1024, 1536, 2048}
            if vad_raw["frame_size"] not in valid_sizes:
                vad_raw["frame_size"] = 1536
        cfg.vad = VADConfig(**vad_raw)

    if "model" in raw:
        model_raw = raw["model"]
        active_val = model_raw.get("active", "moonshine")
        cfg.model = ModelConfig(
            active=active_val,
            device=model_raw.get("device", "auto"),
            auto_unload_minutes=model_raw.get("auto_unload_minutes", 360),
        )
        if "canary" in model_raw:
            cfg.model.canary = CanaryConfig(
                **{
                    k: v
                    for k, v in model_raw["canary"].items()
                    if k in CanaryConfig.__dataclass_fields__
                }
            )
        if "parakeet" in model_raw:
            cfg.model.parakeet = ParakeetConfig(
                **{
                    k: v
                    for k, v in model_raw["parakeet"].items()
                    if k in ParakeetConfig.__dataclass_fields__
                }
            )
        if "parakeet_speakers" in model_raw:
            speakers_raw = {
                k: v
                for k, v in model_raw["parakeet_speakers"].items()
                if k in ParakeetSpeakersConfig.__dataclass_fields__
            }
            if "min_seconds" in speakers_raw:
                try:
                    speakers_raw["min_seconds"] = max(
                        0.0, float(speakers_raw["min_seconds"])
                    )
                except (TypeError, ValueError):
                    logger.warning(
                        "Ignoring invalid parakeet_speakers.min_seconds: %r",
                        speakers_raw["min_seconds"],
                    )
                    speakers_raw.pop("min_seconds", None)
            if "include_timestamps" in speakers_raw:
                value = speakers_raw["include_timestamps"]
                if isinstance(value, str):
                    speakers_raw["include_timestamps"] = (
                        value.strip().lower()
                        not in {"0", "false", "no", "off", ""}
                    )
                else:
                    speakers_raw["include_timestamps"] = bool(value)
            cfg.model.parakeet_speakers = ParakeetSpeakersConfig(**speakers_raw)
        if "granite" in model_raw:
            cfg.model.granite = GraniteConfig(
                **{
                    k: v
                    for k, v in model_raw["granite"].items()
                    if k in GraniteConfig.__dataclass_fields__
                }
            )
        if "cohere" in model_raw:
            cfg.model.cohere = CohereConfig(
                **{
                    k: v
                    for k, v in model_raw["cohere"].items()
                    if k in CohereConfig.__dataclass_fields__
                }
            )
        if "ark_asr" in model_raw:
            cfg.model.ark_asr = ArkAsrConfig(
                **{
                    k: v
                    for k, v in model_raw["ark_asr"].items()
                    if k in ArkAsrConfig.__dataclass_fields__
                }
            )
        if "api_endpoint" in model_raw:
            endpoint_raw = {
                k: v
                for k, v in model_raw["api_endpoint"].items()
                if k in APIEndpointConfig.__dataclass_fields__
            }
            if "url" in endpoint_raw:
                endpoint_raw["url"] = str(endpoint_raw["url"]).strip() or "https://127.0.0.1"
                if endpoint_raw["url"].lower().startswith("http://"):
                    logger.warning(
                        "model.api_endpoint.url uses insecure http://; the client "
                        "will reject it. Re-pair over https://."
                    )
            if "port" in endpoint_raw:
                try:
                    endpoint_raw["port"] = max(1, min(65535, int(endpoint_raw["port"])))
                except (TypeError, ValueError):
                    endpoint_raw.pop("port", None)
            if "token" in endpoint_raw:
                endpoint_raw["token"] = str(endpoint_raw["token"]).strip()
            if "timeout_seconds" in endpoint_raw:
                try:
                    endpoint_raw["timeout_seconds"] = max(1.0, float(endpoint_raw["timeout_seconds"]))
                except (TypeError, ValueError):
                    endpoint_raw.pop("timeout_seconds", None)
            if "fallback_urls" in endpoint_raw:
                raw_urls = endpoint_raw["fallback_urls"]
                if isinstance(raw_urls, str):
                    items = (
                        raw_urls.replace(",", " ")
                        .replace(";", " ")
                        .split()
                    )
                elif isinstance(raw_urls, (list, tuple)):
                    items = raw_urls
                else:
                    items = []
                endpoint_raw["fallback_urls"] = [
                    str(item).strip()
                    for item in items
                    if str(item).strip()
                ]
            cfg.model.api_endpoint = APIEndpointConfig(**endpoint_raw)

    if "output" in raw:
        cfg.output = OutputConfig(
            **{
                k: v
                for k, v in raw["output"].items()
                if k in OutputConfig.__dataclass_fields__
            }
        )

    if "history" in raw:
        hist_raw = {
            k: v
            for k, v in raw["history"].items()
            if k in HistoryConfig.__dataclass_fields__
        }
        if "max_entries" in hist_raw:
            hist_raw["max_entries"] = max(1, min(100, int(hist_raw["max_entries"])))
        cfg.history = HistoryConfig(**hist_raw)

    if "api_host" in raw:
        api_raw = {
            k: v
            for k, v in raw["api_host"].items()
            if k in APIHostConfig.__dataclass_fields__
        }
        if "enabled" in api_raw:
            api_raw["enabled"] = bool(api_raw["enabled"])
        if "allow_remote_host_output" in api_raw:
            value = api_raw["allow_remote_host_output"]
            if isinstance(value, str):
                api_raw["allow_remote_host_output"] = (
                    value.strip().lower()
                    not in {"0", "false", "no", "off", ""}
                )
            else:
                api_raw["allow_remote_host_output"] = bool(value)
        if "port" in api_raw:
            try:
                port_int = int(api_raw["port"])
                api_raw["port"] = max(1, min(65535, port_int))
            except (TypeError, ValueError):
                api_raw.pop("port", None)
        if "host" in api_raw:
            host_val = str(api_raw["host"]).strip()
            api_raw["host"] = host_val or "127.0.0.1"
        if "admin_port" in api_raw:
            try:
                admin_port_int = int(api_raw["admin_port"])
                api_raw["admin_port"] = max(1, min(65535, admin_port_int))
            except (TypeError, ValueError):
                api_raw.pop("admin_port", None)
        # 0 = unlimited; negative/garbage values fall back to the default.
        for limit_key in ("max_upload_mb", "max_audio_minutes"):
            if limit_key in api_raw:
                try:
                    api_raw[limit_key] = max(0, int(api_raw[limit_key]))
                except (TypeError, ValueError):
                    api_raw.pop(limit_key, None)
        for limit_key in ("max_pending_jobs", "max_pending_jobs_per_client"):
            if limit_key in api_raw:
                try:
                    api_raw[limit_key] = max(1, min(128, int(api_raw[limit_key])))
                except (TypeError, ValueError):
                    api_raw.pop(limit_key, None)
        cfg.api_host = APIHostConfig(**api_raw)

    if cfg.model.active not in (
        "parakeet",
        "parakeet_speakers",
        "granite",
        "canary",
        "qwen",
        "moonshine",
        "cohere",
        "ark_asr_small",
        "api_endpoint",
    ):
        cfg.model.active = "moonshine"

    return cfg
