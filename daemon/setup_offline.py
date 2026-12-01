"""
daemon/setup_offline.py -- Install-time offline model bundle downloader for Beckon.

Downloads and extracts the 100% offline model weights into <repo>/models/ so
TTS -> ASR self-discovery, Silero VAD, and Moonshine v2 run with zero runtime
or enrollment network calls.

Usage:
    python -m daemon.setup_offline
    python -m daemon.setup_offline --all      # includes Moonshine v2 + Silero VAD
"""
from __future__ import annotations

import argparse
import bz2
import hashlib
import logging
import shutil
import tarfile
import urllib.request
from pathlib import Path

logger = logging.getLogger("beckon.setup")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MODELS_DIR = PROJECT_ROOT / "models"

ASSETS = {
    "tts_l2arctic": {
        "url": "https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/vits-piper-en_US-l2arctic-medium-int8.tar.bz2",
        "dest_dir": MODELS_DIR / "tts",
        "check_file": MODELS_DIR / "tts" / "vits-piper-en_US-l2arctic-medium-int8" / "en_US-l2arctic-medium.onnx",
        "type": "tar.bz2",
    },
    "silero_vad": {
        "url": "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad_v5.onnx",
        "dest_dir": MODELS_DIR / "vad",
        "check_file": MODELS_DIR / "vad" / "silero_vad_v5.onnx",
        "type": "file",
        "filename": "silero_vad_v5.onnx",
    },
    "moonshine_v2": {
        "url": "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-moonshine-tiny-en-quantized-2026-02-27.tar.bz2",
        "dest_dir": MODELS_DIR / "asr",
        "check_file": MODELS_DIR / "asr" / "sherpa-onnx-moonshine-tiny-en-quantized-2026-02-27" / "encoder_model.ort",
        "type": "tar.bz2",
    },
}


def _download_file(url: str, target: Path, retries: int = 4) -> None:
    import time

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".part")
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            logger.info("Downloading (attempt %d/%d) %s -> %s", attempt, retries, url, target)
            req = urllib.request.Request(url, headers={"User-Agent": "Beckon-Installer/1.0"})
            with urllib.request.urlopen(req, timeout=120) as resp, open(tmp, "wb") as out:
                shutil.copyfileobj(resp, out, length=1024 * 256)
            tmp.replace(target)
            return
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(1.5 * attempt)
    if tmp.is_file():
        tmp.unlink()
    raise RuntimeError(f"Failed to download {url} after {retries} attempts: {last_err}")


def install_asset(key: str, force: bool = False) -> Path:
    spec = ASSETS[key]
    check_file: Path = spec["check_file"]
    dest_dir: Path = spec["dest_dir"]
    if check_file.is_file() and not force:
        logger.info("[%s] Already installed at %s", key, check_file)
        return check_file

    dest_dir.mkdir(parents=True, exist_ok=True)
    if spec["type"] == "file":
        target = dest_dir / spec["filename"]
        _download_file(spec["url"], target)
        return target

    archive_path = dest_dir / Path(spec["url"]).name
    try:
        _download_file(spec["url"], archive_path)
        logger.info("Extracting %s -> %s", archive_path, dest_dir)
        with tarfile.open(archive_path, "r:bz2") as tf:
            tf.extractall(dest_dir)
    finally:
        if archive_path.is_file():
            archive_path.unlink()

    if not check_file.is_file():
        raise RuntimeError(f"Extraction finished but expected file missing: {check_file}")
    return check_file


def ensure_offline_bundle(include_asr: bool = False, force: bool = False) -> None:
    keys = ["tts_l2arctic"] + (["silero_vad", "moonshine_v2"] if include_asr else [])
    for k in keys:
        install_asset(k, force=force)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s]: %(message)s")
    parser = argparse.ArgumentParser(description="Download Beckon 100% offline model weights.")
    parser.add_argument("--all", action="store_true", help="Also download Silero VAD v5 and Moonshine v2 quantized ONNX.")
    parser.add_argument("--force", action="store_true", help="Re-download even if files already exist.")
    args = parser.parse_args()
    ensure_offline_bundle(include_asr=args.all, force=args.force)
    logger.info("Offline bundle ready in %s", MODELS_DIR)


if __name__ == "__main__":
    main()
