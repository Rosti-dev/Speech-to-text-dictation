"""Download all supported ASR models to the local models cache.

Detects NVIDIA GPU and downloads all models at once so they're ready
to use when the application starts.

Usage:
    python scripts/download_models.py [--cpu-only] [--models moonshine parakeet]
"""

import argparse
import os
import sys
from pathlib import Path

# Add project root to path
PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# Redirect all model caches to the fixed project models/ folder (shared
# module -- desktop, API and scripts all use the same cache location).
from src.model_cache import configure_model_cache  # noqa: E402

configure_model_cache()

MODELS = {
    "moonshine": {
        "name": "Moonshine Streaming Medium",
        "hf_id": "usefulsensors/moonshine-streaming-medium",
        "size": "~500MB",
        "loader": "transformers",
    },
    "parakeet": {
        "name": "NVIDIA Parakeet TDT 0.6B v3",
        "hf_id": "nvidia/parakeet-tdt-0.6b-v3",
        "size": "~1.2GB",
        "loader": "nemo",
    },
    "canary": {
        "name": "NVIDIA Canary 1B v2",
        "hf_id": "nvidia/canary-1b-v2",
        "size": "~2GB",
        "loader": "nemo_canary",
    },
    "granite": {
        "name": "IBM Granite 4.0 1B Speech",
        "hf_id": "ibm-granite/granite-4.0-1b-speech",
        "size": "~2.5GB",
        "loader": "transformers",
    },
    "qwen": {
        "name": "Qwen3-ASR 0.6B",
        "hf_id": "Qwen/Qwen3-ASR-0.6B",
        "size": "~1.8GB",
        "loader": "transformers",
    },
    "cohere": {
        "name": "Cohere Transcribe 2B",
        "hf_id": "CohereLabs/cohere-transcribe-03-2026",
        "size": "~4GB",
        "loader": "cohere_asr",
    },
}


def check_gpu() -> tuple[bool, str]:
    """Check if NVIDIA GPU is available."""
    try:
        import torch

        if torch.cuda.is_available():
            gpu_name = torch.cuda.get_device_name(0)
            vram_gb = torch.cuda.get_device_properties(0).total_memory / (1024**3)
            return True, f"{gpu_name} ({vram_gb:.1f} GB)"
        return False, "No NVIDIA GPU detected"
    except ImportError:
        return False, "PyTorch not installed"
    except Exception as e:
        return False, f"Error checking GPU: {e}"


def download_transformers_model(hf_id: str, device: str) -> bool:
    """Download a transformers-based model."""
    try:
        from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor

        print(f"  Downloading processor for {hf_id}...")
        AutoProcessor.from_pretrained(hf_id)

        print(f"  Downloading model weights for {hf_id}...")
        model_kwargs = {
            "torch_dtype": "float32",
            "low_cpu_mem_usage": True,
        }
        if device == "cuda":
            model_kwargs["device_map"] = "auto"
            model_kwargs["offload_folder"] = str(PROJECT_ROOT / ".offload")

        AutoModelForSpeechSeq2Seq.from_pretrained(hf_id, **model_kwargs)
        return True
    except Exception as e:
        print(f"  ERROR: {e}")
        return False


def download_nemo_model(hf_id: str, device: str) -> bool:
    """Download a NeMo-based model."""
    try:
        from nemo.collections.asr.models.rnnt_bpe_models import EncDecRNNTBPEModel

        print(f"  Downloading NeMo model {hf_id}...")
        model = EncDecRNNTBPEModel.from_pretrained(hf_id)

        if device == "cuda":
            print(f"  Moving to GPU...")
            model = model.cuda()

        del model
        try:
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass
        return True
    except Exception as e:
        print(f"  ERROR: {e}")
        return False


def download_nemo_canary_model(hf_id: str, device: str) -> bool:
    """Download a NeMo Canary model (EncDecMultiTaskModel)."""
    try:
        from nemo.collections.asr.models import EncDecMultiTaskModel

        print(f"  Downloading NeMo Canary model {hf_id}...")
        model = EncDecMultiTaskModel.from_pretrained(hf_id)

        if device == "cuda":
            print(f"  Moving to GPU...")
            model = model.cuda()

        del model
        try:
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass
        return True
    except Exception as e:
        print(f"  ERROR: {e}")
        return False


def download_cohere_model(hf_id: str, device: str) -> bool:
    """Download the Cohere Transcribe model (trust_remote_code)."""
    try:
        from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor

        print(f"  Downloading processor for {hf_id}...")
        AutoProcessor.from_pretrained(hf_id, trust_remote_code=True)

        print(f"  Downloading model weights for {hf_id}...")
        model = AutoModelForSpeechSeq2Seq.from_pretrained(
            hf_id, trust_remote_code=True, device_map=device
        )

        del model
        try:
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass
        return True
    except Exception as e:
        print(f"  ERROR: {e}")
        return False


def main():
    parser = argparse.ArgumentParser(description="Download all ASR models")
    parser.add_argument(
        "--cpu-only",
        action="store_true",
        help="Force CPU-only downloads (skip GPU detection)",
    )
    parser.add_argument(
        "--models",
        nargs="+",
        choices=list(MODELS.keys()) + ["all"],
        default=["all"],
        help="Which models to download (default: all)",
    )
    parser.add_argument(
        "--token",
        type=str,
        default=None,
        help="HuggingFace token for gated models (e.g. Cohere Transcribe)",
    )
    args = parser.parse_args()

    # Authenticate if token provided
    if args.token:
        import huggingface_hub

        huggingface_hub.login(token=args.token, add_to_git_credential=False)
        print("Authenticated with HuggingFace")
        print()

    print("=" * 60)
    print("  VoxNote - Model Downloader")
    print("=" * 60)
    print()

    # Check GPU
    if args.cpu_only:
        has_gpu = False
        gpu_info = "CPU-only mode"
        device = "cpu"
    else:
        has_gpu, gpu_info = check_gpu()
        device = "cuda" if has_gpu else "cpu"

    print(f"GPU: {gpu_info}")
    print(f"Device: {device}")
    cache_dir = configure_model_cache()
    print(f"Cache: {cache_dir}")
    print()

    # Determine which models to download
    if "all" in args.models:
        models_to_download = list(MODELS.keys())
    else:
        models_to_download = args.models

    total = len(models_to_download)
    print(f"Downloading {total} model(s)...")
    print()

    results = {}
    for i, key in enumerate(models_to_download, 1):
        info = MODELS[key]
        print(f"[{i}/{total}] {info['name']} ({info['size']})")
        print(f"  HuggingFace: {info['hf_id']}")

        if info["loader"] == "transformers":
            success = download_transformers_model(info["hf_id"], device)
        elif info["loader"] == "nemo":
            success = download_nemo_model(info["hf_id"], device)
        elif info["loader"] == "nemo_canary":
            success = download_nemo_canary_model(info["hf_id"], device)
        elif info["loader"] == "cohere_asr":
            success = download_cohere_model(info["hf_id"], device)
        else:
            print(f"  ERROR: Unknown loader '{info['loader']}'")
            success = False

        results[key] = success
        status = "OK" if success else "FAILED"
        print(f"  Status: {status}")
        print()

    # Summary
    print("=" * 60)
    print("  Download Summary")
    print("=" * 60)
    ok_count = sum(1 for v in results.values() if v)
    fail_count = sum(1 for v in results.values() if not v)

    for key, success in results.items():
        status = "OK" if success else "FAILED"
        print(f"  [{status}] {MODELS[key]['name']}")

    print()
    print(f"Total: {ok_count} succeeded, {fail_count} failed")

    if fail_count > 0:
        print()
        print("Some models failed to download. You can:")
        print("  1. Re-run this script to retry failed models")
        print(
            "  2. Download specific models: python scripts/download_models.py --models parakeet"
        )
        print("  3. Check your internet connection and try again")

    return 0 if fail_count == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
