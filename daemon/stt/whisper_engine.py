import logging
import threading
from typing import List, Dict, Tuple, Optional
import numpy as np

logger = logging.getLogger("beckon.stt")

class WhisperEngine:
    def __init__(
        self,
        model_size: str = "base",
        device: str = "cpu",
        compute_type: str = "int8",
        cpu_threads: int = 4
    ):
        self.model_size = model_size
        self.device = device
        self.compute_type = compute_type
        self.cpu_threads = cpu_threads
        self.model = None
        self._model_lock = threading.Lock()

    BANGLISH_HINGLISH_PROMPT = (
        "Meeting discussion in Indian English, Banglish, and Hinglish. "
        "Common phrases: ekkhuni, join koro, sunte paccho, bolo, slide ta dekho, "
        "unmute koro, thik ache, bolo ki bolcho, suno, haan, nah, please join."
    )
    BENGALI_PROMPT = "মিটিং আলোচনা: ময়ূখ, শুনতে পাচ্ছ, এখুনি জয়েন করো, বলো, স্লাইড দেখো, আনমিউট করো।"
    HINDI_PROMPT = "मीटिंग चर्चा: मयूख, सुन रहे हो, बोलो, स्लाइड देखो, ज्वाइन करो, अनम्यूट करो।"

    def load_model(self):
        """Lazy load or explicit load of the faster-whisper model."""
        if self.model is None:
            logger.info(f"Loading faster-whisper model '{self.model_size}' (device={self.device}, compute_type={self.compute_type}, threads={self.cpu_threads})...")
            from faster_whisper import WhisperModel
            self.model = WhisperModel(
                self.model_size,
                device=self.device,
                compute_type=self.compute_type,
                cpu_threads=self.cpu_threads
            )
            logger.info("faster-whisper model successfully loaded.")

    @staticmethod
    def _clean_repeated_tokens(text: str) -> str:
        """Collapse repetitive autoregressive token loops like 'Mayukh, mayukh, mayukh' -> 'Mayukh'."""
        import re
        pattern = r'\b(\w+)(?:[,\s]+\1\b)+'
        return re.sub(pattern, r'\1', text, flags=re.IGNORECASE).strip()

    def transcribe_audio_window(
        self,
        audio_window: np.ndarray,
        sample_rate: int = 16000,
        hotwords: Optional[str] = None,
        initial_prompt: Optional[str] = None,
        language: Optional[str] = None,
        languages: Optional[List[str]] = None,
    ) -> Tuple[str, List[Dict]]:
        """
        Transcribe an audio buffer (float32, 16kHz).
        Supports multilingual auto-detection across targeted languages (e.g. en, bn, hi)
        and conditions the decoder with Banglish/Hinglish vocabulary to prevent English-only hallucinations.
        """
        if self.model is None:
            self.load_model()

        # Check for absolute silence / very low energy to skip unnecessary VAD processing
        peak = np.max(np.abs(audio_window)) if len(audio_window) > 0 else 0.0
        mean = np.mean(np.abs(audio_window)) if len(audio_window) > 0 else 0.0
        if peak < 0.004 and mean < 0.0002:
            return "", []

        # Target language handling: strictly constrain detection to user's allowed language array
        target_languages = languages or ["en", "bn", "hi"]
        selected_lang = None

        if language and language not in ("auto", "multilingual", ""):
            # User specifically locked to one language (e.g. "en")
            selected_lang = language
        elif len(target_languages) == 1:
            selected_lang = target_languages[0]
        else:
            # Constrain language detection ONLY within the user's allowed array.
            # This prevents Whisper from misclassifying short/noisy audio into random languages like pl, ml, cy, etc.
            try:
                _, _, all_probs = self.model.detect_language(audio_window)
                allowed_probs = {code: p for code, p in all_probs if code in target_languages}
                if allowed_probs:
                    selected_lang = max(allowed_probs, key=allowed_probs.get)
                    logger.debug("Constrained language detection selected '%s' from %s", selected_lang, allowed_probs)
                else:
                    selected_lang = target_languages[0]
            except Exception as e:
                logger.warning("Language detection error: %s. Defaulting to '%s'", e, target_languages[0])
                selected_lang = target_languages[0]

        # Construct script-aligned decoder prompt to avoid cross-script phonetic scrambling
        prompt_parts = []
        if hotwords:
            prompt_parts.append(hotwords)
        if initial_prompt:
            prompt_parts.append(initial_prompt)

        if selected_lang == "bn":
            prompt_parts.append(self.BENGALI_PROMPT)
        elif selected_lang == "hi":
            prompt_parts.append(self.HINDI_PROMPT)
        else:
            prompt_parts.append(self.BANGLISH_HINGLISH_PROMPT)

        effective_prompt = " ".join(prompt_parts).strip()

        kwargs = {
            "language": selected_lang,
            "beam_size": 2,
            "vad_filter": True,
            "vad_parameters": dict(min_silence_duration_ms=200),
            "word_timestamps": True,
            "condition_on_previous_text": False,
            "repetition_penalty": 1.25,
            "no_repeat_ngram_size": 3,
            "compression_ratio_threshold": 2.4,
            "hallucination_silence_threshold": 2.0,
            "initial_prompt": effective_prompt,
        }
        if hotwords:
            kwargs["hotwords"] = hotwords

        try:
            with self._model_lock:
                segments, info = self.model.transcribe(audio_window, **kwargs)
                segment_list = list(segments)

            # If Whisper detected a language outside our target set with low confidence, log it
            if selected_lang is None and info.language not in target_languages:
                logger.debug(
                    "Detected language '%s' (p=%.2f) outside targeted %s",
                    info.language, info.language_probability, target_languages
                )
            
            full_text_parts = []
            all_words = []
            
            for segment in segment_list:
                full_text_parts.append(segment.text)
                if segment.words:
                    for w in segment.words:
                        all_words.append({
                            "word": w.word,
                            "start": w.start,
                            "end": w.end,
                            "probability": getattr(w, "probability", 1.0)
                        })
            
            full_text = self._clean_repeated_tokens(" ".join(full_text_parts))
            return full_text, all_words
        except Exception as e:
            logger.error(f"Whisper transcription error: {e}", exc_info=True)
            return "", []

    def transcribe_raw(self, audio_window: np.ndarray, language: str = "en") -> str:
        """Un-biased single-pass decode without hotwords, used for TTS->ASR variant discovery."""
        if self.model is None:
            self.load_model()
        if len(audio_window) == 0:
            return ""
        try:
            with self._model_lock:
                segments, _ = self.model.transcribe(
                    audio_window,
                    language=language,
                    beam_size=1,
                    vad_filter=False,
                    condition_on_previous_text=False,
                )
                return " ".join(s.text.strip() for s in list(segments)).strip()
        except Exception as e:
            logger.debug("Discovery transcribe_raw error: %s", e)
            return ""

