"""
daemon/match/discovery.py -- 100% offline TTS -> ASR self-discovery & profile compiler.

Instead of hardcoding name variants, Beckon runs local multi-accent neural TTS
(L2-ARCTIC VITS ONNX: Indian, Spanish, Korean, Arabic speakers) on enrolled names
and feeds the synthesized audio through the active ASR engine to discover what the
recognizer actually emits (e.g. 'ekswijee', 'eks wi jade', 'say there', 'my hook').
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import unicodedata
from math import gcd
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np
from scipy.signal import resample_poly

from daemon.match.phonetic import (
    PhoneticNameMatcher,
    _configure_bundled_espeak,
    _default_lexicon,
    _is_initialism_candidate,
    tokenize,
)

logger = logging.getLogger("beckon.discovery_compiler")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TTS_MODEL_NAME = "vits-piper-en_US-l2arctic-medium-int8"

# L2-ARCTIC diverse speaker subset (Indian English + international accents)
DEFAULT_ACCENT_SPEAKERS: List[Tuple[int, str, str]] = [
    (2, "en-us", "Indian-1"),
    (9, "en-gb", "Indian-2"),
    (10, "es", "Indian-3-Cont"),
    (19, "en-us", "Indian-4"),
    (6, "es", "Spanish"),
    (11, "en-us", "Korean"),
    (21, "en-gb", "Arabic"),
]

# Projection table so cross-language espeak IPA phonemes render cleanly inside Piper's VITS map
_IPA_FALLBACK_MAP: Dict[str, str] = {
    "ɡ": "g",
    "ɾ": "r",
    "ɽ": "r",
    "ʈ": "t",
    "ɖ": "d",
    "ʝ": "j",
    "β": "v",
    "c": "k",
    "ɦ": "h",
    "ʰ": "h",
    "ø": "o",
    "y": "i",
    "θ": "t",
    "ð": "d",
    "ç": "ʃ",
    "ɣ": "g",
    "ɲ": "n",
}

_STOP_CARRIER_WORDS = {
    "hey", "hello", "hi", "can", "you", "please", "check", "the", "slide", "slides",
    "share", "screen", "take", "a", "it", "is", "to", "for", "and", "or", "in", "on",
    "my", "your", "our", "this", "that", "here", "there", "are", "was", "be", "with",
}


def find_offline_tts_dir() -> Optional[Path]:
    """Locate bundled L2-ARCTIC VITS ONNX model directory on disk."""
    candidates = []
    env_dir = os.getenv("BECKON_OFFLINE_TTS_DIR", "").strip()
    if env_dir:
        candidates.append(Path(env_dir))
    candidates.extend([
        PROJECT_ROOT / "models" / "tts" / DEFAULT_TTS_MODEL_NAME,
        Path.home() / ".cache" / "beckon" / "models" / "tts" / DEFAULT_TTS_MODEL_NAME,
    ])
    for c in candidates:
        if (c / "en_US-l2arctic-medium.onnx").is_file() and (c / "en_US-l2arctic-medium.onnx.json").is_file():
            return c
    return None


def default_profile_cache_dir() -> Path:
    custom = os.getenv("BECKON_PROFILE_CACHE_DIR", "").strip()
    if custom:
        return Path(custom)
    return PROJECT_ROOT / "models" / "profiles"


class OfflineAccentSynthesizer:
    """Pure offline multi-accent VITS synthesizer using onnxruntime + espeakng-loader."""

    def __init__(self, model_dir: Path):
        import onnxruntime as ort

        _configure_bundled_espeak()
        from phonemizer.backend import EspeakBackend

        onnx_path = model_dir / "en_US-l2arctic-medium.onnx"
        json_path = model_dir / "en_US-l2arctic-medium.onnx.json"
        if not onnx_path.is_file() or not json_path.is_file():
            raise FileNotFoundError(f"Offline TTS files missing in {model_dir}")

        with open(json_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)

        self.sample_rate = int(cfg.get("audio", {}).get("sample_rate", 22050))
        self.phoneme_id_map: Dict[str, List[int]] = cfg["phoneme_id_map"]
        self.pad_ids: List[int] = self.phoneme_id_map.get("_", [0])
        self.bos_ids: List[int] = self.phoneme_id_map.get("^", [1])
        self.eos_ids: List[int] = self.phoneme_id_map.get("$", [2])

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        opts.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(onnx_path), sess_options=opts, providers=["CPUExecutionProvider"])
        self._espeak_cls = EspeakBackend
        self._backends: Dict[str, Any] = {}

    def _backend(self, lang: str):
        if lang not in self._backends:
            try:
                self._backends[lang] = self._espeak_cls(
                    lang, with_stress=True, preserve_punctuation=True, language_switch="remove-flags"
                )
            except Exception:
                self._backends[lang] = self._espeak_cls(
                    "en-us", with_stress=True, preserve_punctuation=True, language_switch="remove-flags"
                )
        return self._backends[lang]

    def text_to_ids(self, text: str, lang: str = "en-us") -> List[int]:
        raw_ipa = self._backend(lang).phonemize([text], strip=True, njobs=1)[0]
        ipa = unicodedata.normalize("NFD", raw_ipa)
        ids = list(self.bos_ids)
        for ch in ipa:
            if ch in self.phoneme_id_map:
                ids.extend(self.phoneme_id_map[ch])
                ids.extend(self.pad_ids)
            elif ch in _IPA_FALLBACK_MAP and _IPA_FALLBACK_MAP[ch] in self.phoneme_id_map:
                ids.extend(self.phoneme_id_map[_IPA_FALLBACK_MAP[ch]])
                ids.extend(self.pad_ids)
        ids.extend(self.eos_ids)
        return ids

    def synthesize_16k(self, text: str, sid: int = 2, lang: str = "en-us", speed: float = 1.0) -> np.ndarray:
        ids = self.text_to_ids(text, lang=lang)
        length_scale = 1.0 / max(0.5, min(2.0, speed))
        audio = self.session.run(
            None,
            {
                "input": np.array([ids], dtype=np.int64),
                "input_lengths": np.array([len(ids)], dtype=np.int64),
                "scales": np.array([0.667, length_scale, 0.8], dtype=np.float32),
                "sid": np.array([sid], dtype=np.int64),
            },
        )[0].squeeze()

        wav = np.asarray(audio, dtype=np.float32)
        if self.sample_rate != 16000 and len(wav) > 0:
            g = gcd(16000, self.sample_rate)
            wav = resample_poly(wav, 16000 // g, self.sample_rate // g).astype(np.float32)
        peak = float(np.max(np.abs(wav))) if len(wav) else 0.0
        if peak > 0.0:
            wav = (wav / max(peak, 1.0)) * 0.85
        return wav


def extract_carrier_slot(transcript: str) -> Optional[str]:
    """
    Extract only the target slot from carrier-sentence transcripts like:
    'Hey eks wi jade, please check the slide.' -> 'eks wi jade'
    """
    toks = tokenize(transcript)
    if not toks:
        return None

    norms = [t.norm for t in toks]
    # Trim leading greeting anchor if present
    start = 0
    if norms[0] in ("hey", "hello", "hi", "a", "he", "say", "ok") and len(norms) >= 2:
        # Don't strip 'say' if 'say' isn't followed by another prefix — only unambiguous carrier openings
        if norms[0] in ("hey", "hello", "hi", "a", "ok", "he"):
            start = 1

    # Trim trailing carrier anchor words
    end = len(norms)
    anchor_markers = {"please", "check", "the", "slide", "slides", "share", "screen", "chat", "can", "you"}
    for idx in range(start, len(norms)):
        if norms[idx] in anchor_markers:
            # Verify rest looks like carrier tail rather than part of name
            end = idx
            break

    if end <= start:
        return None
    slot_toks = toks[start:end]
    if len(slot_toks) > 4:
        return None

    candidate = " ".join(t.norm for t in slot_toks).strip()
    if not candidate or candidate in _STOP_CARRIER_WORDS:
        return None
    if any(t.trail.startswith(("'s", "’s")) for t in slot_toks):
        return None
    return candidate


class PhoneticProfileCompiler:
    """
    Builds, caches, and loads per-name matching profiles using offline TTS->ASR
    self-discovery plus G2P collision calibration.
    """

    def __init__(
        self,
        cache_dir: Optional[Path] = None,
        tts_dir: Optional[Path] = None,
    ):
        self.cache_dir = cache_dir or default_profile_cache_dir()
        self.tts_dir = tts_dir or find_offline_tts_dir()
        self._synth: Optional[OfflineAccentSynthesizer] = None

    def _get_synth(self) -> Optional[OfflineAccentSynthesizer]:
        if self._synth is None and self.tts_dir is not None:
            try:
                self._synth = OfflineAccentSynthesizer(self.tts_dir)
                logger.info("Loaded offline L2-ARCTIC accent synthesizer from %s", self.tts_dir)
            except Exception as e:
                logger.warning("Offline TTS init skipped: %s", e)
        return self._synth

    @staticmethod
    def _cache_key(names: Sequence[str], engine_tag: str) -> str:
        normed = "|".join(sorted(n.strip().lower() for n in names if n.strip()))
        digest = hashlib.sha256(f"{engine_tag}::{normed}".encode("utf-8")).hexdigest()[:16]
        return digest

    def cache_path(self, names: Sequence[str], engine_tag: str = "default") -> Path:
        return self.cache_dir / f"profile_{self._cache_key(names, engine_tag)}.json"

    def load_cached(self, names: Sequence[str], engine_tag: str = "default") -> Optional[Dict[str, Dict[str, Any]]]:
        path = self.cache_path(names, engine_tag)
        if not path.is_file():
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and data.get("profiles"):
                return data["profiles"]
        except Exception as e:
            logger.debug("Ignoring unreadable profile cache %s: %s", path, e)
        return None

    def save_cached(self, names: Sequence[str], profiles: Dict[str, Dict[str, Any]], engine_tag: str = "default") -> Path:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        path = self.cache_path(names, engine_tag)
        payload = {"version": 1, "engine": engine_tag, "names": list(names), "profiles": profiles}
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        return path

    @staticmethod
    def _build_tts_prompts(name: str) -> List[Tuple[str, str]]:
        """Generate natural spoken carrier phrases for TTS->ASR probe (non-hardcoded)."""
        raw = name.strip()
        prompts: List[Tuple[str, str]] = [(f"Hey {raw}, please check the slide.", "en-us")]
        if _is_initialism_candidate(raw):
            spaced = " ".join(c for c in raw if c.isalnum())
            prompts = [
                (f"Hey {spaced}, please check the slide.", "en-us"),
                (f"Hey {spaced}, please check the slide.", "en-gb"),
            ]
        elif raw.isascii():
            # Continental reading catches non-Anglo vowel expectations cleanly
            prompts.append((f"Hey {raw}, please check the slide.", "es"))
        return prompts

    def compile_for_names(
        self,
        names: Sequence[str],
        transcribe_fn: Optional[Callable[[np.ndarray], str]] = None,
        *,
        engine_tag: str = "whisper",
        use_cache: bool = True,
        max_synth_calls_per_name: int = 8,
    ) -> Dict[str, Dict[str, Any]]:
        """
        Compile intelligent phonetic profiles for all enrolled names.
        Runs TTS -> ASR self-discovery when both an offline synthesizer and transcribe_fn
        are available; otherwise gracefully produces G2P-only calibrated profiles.
        """
        clean_list = [n.strip() for n in names if n.strip()]
        if not clean_list:
            return {}

        if use_cache:
            cached = self.load_cached(clean_list, engine_tag)
            if cached is not None:
                logger.info("Loaded cached phonetic profiles for %s (%s)", clean_list, engine_tag)
                return cached

        synth = self._get_synth() if transcribe_fn is not None else None
        lex = _default_lexicon()
        compiled: Dict[str, Dict[str, Any]] = {}

        for name in clean_list:
            pm = PhoneticNameMatcher()
            pm.enroll(name)
            discovered: List[str] = []

            if synth is not None and transcribe_fn is not None:
                prompts = self._build_tts_prompts(name)
                call_count = 0
                for sid, _lang_hint, accent_label in DEFAULT_ACCENT_SPEAKERS:
                    for phrase_text, phon_lang in prompts:
                        if call_count >= max_synth_calls_per_name:
                            break
                        call_count += 1
                        try:
                            wav = synth.synthesize_16k(phrase_text, sid=sid, lang=phon_lang, speed=1.0)
                            asr_text = (transcribe_fn(wav) or "").strip()
                            slot = extract_carrier_slot(asr_text)
                            if not slot:
                                continue
                            slot_toks = tokenize(slot)
                            d = pm.dist_span(slot_toks)
                            # Gate out unrelated ASR hallucinations far away in phoneme space
                            if d > 0.45:
                                continue
                            discovered.append(slot)
                            is_common_word = len(slot_toks) == 1 and lex.get(slot, 0.0) >= 4.2
                            is_common_phrase = len(slot_toks) > 1 and all(
                                lex.get(t.norm, 0.0) >= 4.7 for t in slot_toks
                            )
                            if is_common_word or is_common_phrase:
                                # Keep high-frequency words under common_word/vocative protection
                                ipa = pm.g2p.phonemize(slot)
                                if ipa:
                                    pm._add_pron(ipa)
                                logger.info(
                                    "[Discovery:%s/%s] Learned pron anchor '%s' for '%s' (dist=%.2f)",
                                    accent_label, phon_lang, slot, name, d,
                                )
                            else:
                                pm.add_observed(slot)
                                logger.info(
                                    "[Discovery:%s/%s] Learned ASR variant '%s' for '%s' (dist=%.2f)",
                                    accent_label, phon_lang, slot, name, d,
                                )
                        except Exception as e:
                            logger.debug("Discovery probe failed (%s): %s", accent_label, e)
                    if call_count >= max_synth_calls_per_name:
                        break

            prof = pm.export_profile()
            prof["discovered_slots"] = sorted(set(discovered))
            key = re.sub(r"\s+", " ", name.strip().lower())
            compiled[key] = prof

        if use_cache:
            try:
                saved = self.save_cached(clean_list, compiled, engine_tag)
                logger.info("Saved offline phonetic profiles to %s", saved)
            except Exception as e:
                logger.debug("Could not persist profile cache: %s", e)

        return compiled
