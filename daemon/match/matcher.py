import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from rapidfuzz import fuzz

from daemon.match.intent_classifier import SemanticContextClassifier
from daemon.match.phonetic import PhoneticNameMatcher, Tok, tokenize


@dataclass
class MatchResult:
    matched: bool
    detected_phrase: str
    target_name: str
    score: float
    context_sentence: str
    cue_boost: float = 0.0
    start_time: float = 0.0
    end_time: float = 0.0
    word_confidence: float = 1.0
    intent: str = "direct_address"
    intent_confidence: float = 1.0


class NameMatcher:
    GREETINGS_AND_CALLS = {
        # English
        "hey", "hi", "hello", "so", "okay", "ok", "thanks", "thank",
        "asking", "ask", "tell", "to", "with", "for", "yo",
        # Banglish & Bengali
        "ei", "arre", "are", "shuno", "suno", "bolchi", "kire", "oi", "dada",
        "এই", "আরে", "শোনো", "বলছি", "কিরে", "ওই", "দাদা",
        # Hinglish & Hindi
        "bhai", "yaar", "arey", "भाई", "यार", "अरे", "सुनो",
    }

    ACTION_WORDS = {
        # English
        "can", "could", "would", "will", "what", "how", "do", "did",
        "are", "have", "think", "mind", "share", "take", "unmute", "join",
        # Banglish & Bengali
        "koro", "bolo", "dekho", "paro", "parbe", "sunte", "paccho", "bolcho",
        "bolte", "korbe", "ekkhuni", "aacho", "achho",
        "করো", "বলো", "দেখো", "পারবে", "শুনতে", "পাচ্ছ", "বলছ", "করবে", "এখুনি", "আছ",
        # Hinglish & Hindi
        "karo", "batao", "karoge", "kar", "sakte", "kya", "sun", "rahe", "ho", "aao",
        "करो", "बताओ", "करोगे", "सकते", "क्या", "सुन", "रहे", "हो",
    }

    def __init__(
        self,
        names: List[str],
        threshold: float = 0.65,
        min_word_confidence: float = 0.15,
        compiled_profiles: Optional[Dict[str, Dict[str, Any]]] = None,
    ):
        self.names = [n.strip() for n in names if n.strip()]
        self.threshold = threshold
        self.min_word_confidence = min_word_confidence
        self.clean_names = [self._clean(n) for n in self.names]
        self.intent_classifier = SemanticContextClassifier()

        self.target_matchers: Dict[str, PhoneticNameMatcher] = {}
        for name in self.names:
            key = self._clean(name)
            profile_data = (compiled_profiles or {}).get(key) or (compiled_profiles or {}).get(name)
            if profile_data:
                pm = PhoneticNameMatcher.from_profile(profile_data)
            else:
                pm = PhoneticNameMatcher()
                pm.enroll(name)
            self.target_matchers[name] = pm

        # Expose first target matcher for diagnostics / backward compatibility
        self.phonetic_matcher: Optional[PhoneticNameMatcher] = (
            self.target_matchers.get(self.names[0]) if self.names else None
        )

    def apply_compiled_profiles(self, compiled_profiles: Dict[str, Dict[str, Any]]) -> None:
        """Hot-apply offline TTS->ASR compiled variant profiles to active target matchers."""
        for name in self.names:
            key = self._clean(name)
            pdata = compiled_profiles.get(key) or compiled_profiles.get(name)
            if not pdata:
                continue
            pm = self.target_matchers.get(name)
            if pm is None:
                self.target_matchers[name] = PhoneticNameMatcher.from_profile(pdata)
                continue
            for obs in pdata.get("observed_forms", ()):
                pm.add_observed(obs)
            for form in pdata.get("forms", ()):
                if form:
                    pm.forms.add(form)

    def add_observed_variant(self, target_name: str, asr_phrase: str) -> None:
        """Feed a discovered or user-confirmed ASR variant directly into target matcher."""
        pm = self.target_matchers.get(target_name)
        if pm is None:
            for k, v in self.target_matchers.items():
                if self._clean(k) == self._clean(target_name):
                    pm = v
                    break
        if pm is not None:
            pm.add_observed(asr_phrase)

    def export_profiles(self) -> Dict[str, Dict[str, Any]]:
        """Export per-target compiled matching profiles (used for disk cache & Android sync)."""
        return {
            self._clean(name): matcher.export_profile()
            for name, matcher in self.target_matchers.items()
        }

    @staticmethod
    def _clean(text: str) -> str:
        """Lowercase and retain Unicode letters, numbers, combining diacritics, and whitespace."""
        chars = []
        for c in text:
            cat = unicodedata.category(c)
            if cat.startswith("L") or cat.startswith("N") or cat.startswith("M") or c.isspace():
                chars.append(c)
        return "".join(chars).lower().strip()

    @staticmethod
    def _extract_context_clause(text: str, detected_word: str) -> str:
        """Extract only the specific sentence/clause containing the detected phrase."""
        sentences = re.split(r"(?<=[.!?।\n])\s+", text.strip())
        clean_target = re.sub(r"[^\w\s]", "", detected_word, flags=re.UNICODE).lower().strip()

        for s in sentences:
            clean_s = re.sub(r"[^\w\s]", "", s, flags=re.UNICODE).lower()
            if clean_target and clean_target in clean_s:
                return s.strip()

        return sentences[-1].strip() if sentences else text.strip()

    @staticmethod
    def _align_word_segments(toks: List[Tok], word_segments: Optional[List[dict]]) -> List[dict]:
        """Map ASR word_segments onto tokenize() indices for confidence and timestamp alignment."""
        meta = [{"prob": 1.0, "start": 0.0, "end": 0.0} for _ in toks]
        if not word_segments or not toks:
            return meta

        if len(word_segments) == len(toks):
            for idx, w in enumerate(word_segments):
                prob = w.get("probability", 1.0)
                toks[idx].prob = prob
                meta[idx] = {
                    "prob": 1.0 if prob is None else float(prob),
                    "start": float(w.get("start", 0.0) or 0.0),
                    "end": float(w.get("end", 0.0) or 0.0),
                }
            return meta

        # Sequential clean-token fallback alignment
        seg_idx = 0
        for idx, tok in enumerate(toks):
            clean_t = tok.norm
            matched_seg = None
            for scan in range(seg_idx, len(word_segments)):
                seg_clean = NameMatcher._clean(str(word_segments[scan].get("word", "")))
                if seg_clean == clean_t or (clean_t and clean_t in seg_clean):
                    matched_seg = word_segments[scan]
                    seg_idx = scan + 1
                    break
            if matched_seg is not None:
                prob = matched_seg.get("probability", 1.0)
                tok.prob = prob
                meta[idx] = {
                    "prob": 1.0 if prob is None else float(prob),
                    "start": float(matched_seg.get("start", 0.0) or 0.0),
                    "end": float(matched_seg.get("end", 0.0) or 0.0),
                }
        return meta

    def evaluate_text(self, text: str, word_segments: Optional[List[dict]] = None) -> Optional[MatchResult]:
        """
        Evaluate a transcribed segment (and optional word-level ASR timestamps/probs)
        using zero-hardcoding articulatory + observed matching fused with vocative intent.
        """
        if not text or not text.strip():
            return None

        toks = tokenize(text)
        if not toks:
            return None

        tok_meta = self._align_word_segments(toks, word_segments)
        has_question = "?" in text
        raw_words = text.strip().split()

        best_match: Optional[MatchResult] = None
        highest_score = 0.0

        for target in self.names:
            target_clean = self._clean(target)
            pm = self.target_matchers[target]

            # Gather zero-shot 1..4-token phonetic / exact hits
            candidate_hits = pm.match(toks)
            hit_by_span = {(h.start, h.end): h for h in candidate_hits}

            # Also check clitic-attached tokens (e.g. "Alex-da", "Mayukh-da") cleanly via stem check
            from daemon.match.intent_classifier import MorphologicalDecomposer

            for i, tok in enumerate(toks):
                stem, sigs = MorphologicalDecomposer.decompose_target(tok.text, target_clean)
                if stem == target_clean and (i, i) not in hit_by_span:
                    # Defer to intent_classifier if casual case clitic ('Alex-er'), else accept stem
                    is_casual = any("morphology:genitive" in s[0] or "morphology:accusative" in s[0] for s in sigs)
                    if not is_casual:
                        hit_by_span[(i, i)] = pm.match([Tok(tok.text, target_clean, tok.prob, tok.trail, tok.lead)])[0]
                        hit_by_span[(i, i)].start = i
                        hit_by_span[(i, i)].end = i

            for (s, e), hit in hit_by_span.items():
                indices = list(range(s, e + 1))

                # Tier 1: Word-level ASR confidence gating
                cand_probs = [tok_meta[idx]["prob"] for idx in indices]
                min_prob = min(cand_probs)
                cand_confidence = sum(cand_probs) / len(cand_probs)
                if word_segments and min_prob < self.min_word_confidence:
                    continue

                is_possessive = any(toks[idx].trail.startswith(("'s", "’s")) for idx in indices) or (
                    len(raw_words) == len(toks)
                    and any(raw_words[idx].endswith(("'s", "’s")) for idx in indices)
                )
                if is_possessive:
                    continue

                # Convert PhoneticNameMatcher hit score into calibrated [0, 1] base_score
                if "exact" in hit.reasons:
                    base_score = 1.0
                else:
                    # High acoustic clarity (low dist) yields high base score even when ASR mangles orthography
                    fuzz_sim = fuzz.ratio(hit.text.lower(), target_clean) / 100.0
                    base_score = max(min(1.0, hit.score + 0.12), (fuzz_sim * 0.45) + 0.45)

                if cand_confidence < 0.40:
                    base_score *= max(0.85, cand_confidence)

                # Surrounding lexical cues (non-name greetings & action requests)
                cue_boost = 0.0
                if s > 0 and toks[s - 1].norm in self.GREETINGS_AND_CALLS:
                    cue_boost += 0.08
                if e + 1 < len(toks) and toks[e + 1].norm in self.ACTION_WORDS:
                    cue_boost += 0.07
                if has_question:
                    cue_boost += 0.05

                context_clause = self._extract_context_clause(text, hit.text)

                # If ASR outputted a non-exact variant ("ekswijee", "eks wi jade"), temporarily substitute
                # target_clean inside the local clause copy so SemanticContextClassifier evaluates grammar accurately.
                cand_norm = " ".join(toks[idx].norm for idx in indices)
                if target_clean in context_clause.lower():
                    intent_clause = context_clause
                    intent_target = target_clean
                else:
                    intent_clause = re.sub(re.escape(hit.text), target_clean, context_clause, flags=re.IGNORECASE)
                    if target_clean not in intent_clause.lower():
                        intent_clause = context_clause
                        intent_target = cand_norm
                    else:
                        intent_target = target_clean

                intent_res = self.intent_classifier.classify(intent_clause, intent_target)

                final_score = min(1.0, max(0.0, base_score + cue_boost + intent_res.score_modifier))

                if not intent_res.is_direct_address and final_score < 0.90:
                    continue

                if final_score >= self.threshold and final_score > highest_score:
                    highest_score = final_score
                    start_t = tok_meta[s]["start"]
                    end_t = tok_meta[e]["end"]
                    best_match = MatchResult(
                        matched=True,
                        detected_phrase=cand_norm,
                        target_name=target,
                        score=round(final_score, 3),
                        context_sentence=context_clause,
                        cue_boost=round(cue_boost + intent_res.score_modifier, 3),
                        start_time=start_t,
                        end_time=end_t,
                        word_confidence=round(cand_confidence, 3),
                        intent=intent_res.intent,
                        intent_confidence=intent_res.confidence,
                    )

        return best_match
