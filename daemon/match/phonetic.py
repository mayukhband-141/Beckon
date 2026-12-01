"""
daemon/match/phonetic.py -- Zero-hardcoding phonetic name matcher & profile exporter for Beckon.

Pipeline:
  enroll(name)  : Bundled offline espeak-ng (multi-accent + initialism/syllable detection)
                  -> normalized IPA segments (with PanPhon affricate preservation)
                  -> wordfreq common-word/common-phrase collision calibration
  match(words)  : 1..4-token candidate spans -> cached articulatory-weighted edit distance
                  -> common-word/phrase gating + vocative/confidence fusion
"""
from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional, Protocol, Sequence

import panphon

logger = logging.getLogger("beckon.phonetic")

# Single shared G2P, PhonDist, and pre-phonemized lexicon across all enrolled targets.
_SHARED_G2P: Optional["G2P"] = None
_SHARED_PHONDIST: Optional["PhonDist"] = None
_SHARED_LEXICON: Optional[dict[str, float]] = None
_SHARED_LEXICON_SEGS: Optional[list[tuple[str, float, tuple[str, ...]]]] = None
_SHARED_IPA_CACHE: dict[str, str] = {}
_SHARED_SEGS_CACHE: dict[str, tuple[str, ...]] = {}


# ───────────────────────── G2P ─────────────────────────

class G2P(Protocol):
    def variants(self, name: str) -> list[str]: ...
    def phonemize(self, token: str) -> str: ...
    def phonemize_batch(self, tokens: Sequence[str]) -> list[str]: ...


def _script(s: str) -> str:
    for ch in s:
        if ch.isalpha():
            return unicodedata.name(ch, "LATIN").split()[0]
    return "LATIN"


def _is_initialism_candidate(raw: str) -> bool:
    """Detect acronyms / letter-by-letter names like 'XYZ', 'xyz', 'RJ', 'KP' without hardcoding."""
    letters = "".join(c for c in raw if c.isalpha())
    if not letters or not letters.isascii():
        return False
    # Explicit all-caps acronym (e.g. 'XYZ', 'DK', 'AJ')
    if 2 <= len(letters) <= 5 and raw.strip().isupper():
        return True
    # Consonant-only or near-zero vowel nucleus cluster (e.g. 'xyz', 'rjk', 'srk', 'sk')
    low = letters.lower()
    vowels = sum(1 for c in low if c in "aeiou")
    if 2 <= len(low) <= 4 and vowels == 0:
        return True
    # Unusual unpronounceable consonant clusters at edges/middles (e.g. 'xyz' has 'y' as pseudo-vowel, 0 canonical vowels)
    if 2 <= len(low) <= 4 and low[0] == "x" and vowels == 0:
        return True
    return False


def _configure_bundled_espeak() -> bool:
    """Point phonemizer's EspeakWrapper at espeakng-loader if installed (zero OS dependency)."""
    try:
        import espeakng_loader
        from phonemizer.backend.espeak.wrapper import EspeakWrapper

        lib_path = espeakng_loader.get_library_path()
        data_path = espeakng_loader.get_data_path()
        if lib_path:
            EspeakWrapper.set_library(lib_path)
        if data_path:
            EspeakWrapper.set_data_path(data_path)
        return True
    except Exception:
        return False


class EspeakG2P:
    """
    espeak-ng via phonemizer (auto-bound to espeakng-loader when available).
    Reads Latin romanizations across diverse phonology rule-sets + initialism spacing.
    """

    ENROLL_VOICES = ("en-us", "en-gb", "es", "de", "fr-fr", "hi", "bn")
    SCRIPT_VOICE = {
        "BENGALI": "bn",
        "DEVANAGARI": "hi",
        "CYRILLIC": "ru",
        "ARABIC": "ar",
        "CJK": "cmn",
        "HIRAGANA": "ja",
        "KATAKANA": "ja",
        "HANGUL": "ko",
        "TAMIL": "ta",
        "GREEK": "el",
    }

    def __init__(self, voices: Sequence[str] = ENROLL_VOICES):
        _configure_bundled_espeak()
        from phonemizer.backend import EspeakBackend

        self._cls = EspeakBackend
        self._voices = tuple(voices)
        self._be: dict[str, Any] = {}
        # Warm primary voice immediately so initialization fails cleanly if espeak-ng is absent.
        self._get_backend("en-us")

    def _get_backend(self, lang: str):
        be = self._be.get(lang)
        if be is None:
            be = self._cls(lang, with_stress=False, language_switch="remove-flags")
            self._be[lang] = be
        return be

    def _run(self, lang: str, words: Sequence[str]) -> list[str]:
        if not words:
            return []
        try:
            be = self._get_backend(lang)
            return be.phonemize(list(words), strip=True, njobs=1)
        except Exception:
            return [""] * len(words)

    def variants(self, name: str) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        raw = name.strip()
        sc = _script(raw)

        # For acronyms / initialisms ('XYZ', 'RJ'), use English letter-by-letter + compact readings
        # rather than unrelated foreign letter names or syllable guesses ('siθ').
        if _is_initialism_candidate(raw):
            spaced = " ".join(c for c in raw if c.isalnum())
            for form in (spaced, raw):
                if not form:
                    continue
                for v in ("en-us", "en-gb"):
                    ipa = self._run(v, [form])[0]
                    if ipa and ipa not in seen:
                        seen.add(ipa)
                        out.append(ipa)
            return out

        # Standard multi-accent reading of normal names
        voices = [self.SCRIPT_VOICE[sc]] if sc in self.SCRIPT_VOICE else list(self._voices)
        for v in voices:
            ipa = self._run(v, [raw])[0]
            if ipa and ipa not in seen:
                seen.add(ipa)
                out.append(ipa)
        return out

    def phonemize(self, token: str) -> str:
        cached = _SHARED_IPA_CACHE.get(token)
        if cached is not None:
            return cached
        voice = self.SCRIPT_VOICE.get(_script(token), "en-us")
        ipa = self._run(voice, [token])[0]
        if len(_SHARED_IPA_CACHE) < 100_000:
            _SHARED_IPA_CACHE[token] = ipa
        return ipa

    def phonemize_batch(self, tokens: Sequence[str]) -> list[str]:
        return self._run("en-us", tokens)


class RuleG2P:
    """Zero-dependency fallback (used only if both espeakng-loader and system espeak-ng are absent)."""

    _LETTER_NAMES = {
        "a": "eɪ", "b": "bi", "c": "si", "d": "di", "e": "i", "f": "ɛf", "g": "dʒi",
        "h": "eɪtʃ", "i": "aɪ", "j": "dʒeɪ", "k": "keɪ", "l": "ɛl", "m": "ɛm", "n": "ɛn",
        "o": "oʊ", "p": "pi", "q": "kju", "r": "ɑr", "s": "ɛs", "t": "ti", "u": "ju",
        "v": "vi", "w": "dʌbəlju", "x": "ɛks", "y": "waɪ", "z": "zi",
    }
    _DI = [
        ("kh", "kʰ"), ("gh", "gʰ"), ("sh", "ʃ"), ("ch", "tʃ"), ("th", "θ"), ("ph", "f"),
        ("ng", "ŋ"), ("oo", "u"), ("ee", "i"), ("ou", "aʊ"), ("ai", "aɪ"), ("ay", "eɪ"),
        ("ck", "k"), ("ll", "l"), ("ss", "s"),
    ]
    _SI = {"c": "k", "q": "k", "x": "ks", "j": "dʒ", "y": "j", "a": "a", "e": "e", "i": "i", "o": "o", "u": "u"}

    def variants(self, name: str) -> list[str]:
        out = []
        p = self.phonemize(name)
        if p:
            out.append(p)
        if _is_initialism_candidate(name):
            sp = "".join(self._LETTER_NAMES.get(c.lower(), c.lower()) for c in name if c.isalpha())
            if sp and sp not in out:
                out.append(sp)
        return out

    def phonemize(self, token: str) -> str:
        if _script(token) != "LATIN":
            return ""
        w = unicodedata.normalize("NFKD", token.casefold())
        w = "".join(c for c in w if c.isalpha() and ord(c) < 128)
        if len(w) > 2 and w.endswith("e") and w[-2] not in "aeiouy":
            w = w[:-1]
        out, i = [], 0
        while i < len(w):
            for g, p in self._DI:
                if w.startswith(g, i):
                    out.append(p)
                    i += len(g)
                    break
            else:
                out.append(self._SI.get(w[i], w[i]))
                i += 1
        return "".join(out)

    def phonemize_batch(self, tokens: Sequence[str]) -> list[str]:
        return [self.phonemize(t) for t in tokens]


def default_g2p() -> G2P:
    global _SHARED_G2P
    if _SHARED_G2P is None:
        try:
            _SHARED_G2P = EspeakG2P()
            logger.info("Initialized offline EspeakG2P phonemizer backend.")
        except Exception as e:
            logger.warning("EspeakG2P unavailable (%s); falling back to RuleG2P.", e)
            _SHARED_G2P = RuleG2P()
    return _SHARED_G2P


# ───────────────── articulatory distance ─────────────────

# Espeak IPA extensions that PanPhon's ipa_segs() drops or splits if not normalized first.
_IPA_NORMALIZE = (
    ("ɚ", "əɹ"),
    ("ᵻ", "ɪ"),
    ("ᵿ", "ʊ"),
    ("ɜ", "ə"),
    ("ɫ", "l"),
    ("ɾ", "r"),
    ("ː", ""),
)

# Accent- & codec-driven confusions that are articulatory near-free.
_DISCOUNT = {
    frozenset(p)
    for p in [
        ("ʊ", "u"), ("ɪ", "i"), ("ə", "a"), ("ɐ", "a"), ("ʌ", "a"), ("ɑ", "a"), ("ɛ", "e"), ("ɔ", "o"),
        ("æ", "a"), ("v", "w"), ("ʈ", "t"), ("ɖ", "d"), ("θ", "t"), ("ð", "d"), ("x", "k"),
        ("ɾ", "r"), ("ɹ", "r"), ("ɽ", "r"), ("ʃ", "s"), ("ʤ", "z"), ("ʤ", "ʒ"), ("ʤ", "j"), ("ʝ", "j"),
        ("g", "ɡ"), ("z", "s"), ("ʧ", "t"), ("tʃ", "ts"),
    ]
}
_WEAK = {"h", "ɦ", "ə", "ɐ", "ʔ"}


def _base(seg: str) -> str:
    return "".join(c for c in seg if unicodedata.category(c) not in ("Mn", "Lm", "Sk")) or seg


class PhonDist:
    ONSET = 1.5        # ASR rarely mishears word onset -> weigh onset errors higher
    FEAT_SCALE = 8.0   # sum|Δfeature| / FEAT_SCALE, capped at 1.0

    def __init__(self):
        self.ft = panphon.FeatureTable()
        self._vec: dict[str, Optional[tuple]] = {}
        self._sub: dict[tuple[str, str], float] = {}

    def segs(self, ipa: str) -> tuple[str, ...]:
        cleaned = re.sub(r"[ˈˌ.\s‿_]", "", ipa or "")
        for src, dst in _IPA_NORMALIZE:
            cleaned = cleaned.replace(src, dst)
        raw = self.ft.ipa_segs(cleaned)
        # Merge affricate digrams so /dʒ/ ('eks wi jade') aligns cleanly as 1 segment against /z/ ('X Y Z').
        out: list[str] = []
        i = 0
        while i < len(raw):
            if i + 1 < len(raw) and raw[i] + raw[i + 1] == "dʒ":
                out.append("ʤ")
                i += 2
            elif i + 1 < len(raw) and raw[i] + raw[i + 1] == "tʃ":
                out.append("ʧ")
                i += 2
            else:
                out.append(raw[i])
                i += 1
        return tuple(out)

    def _v(self, s: str):
        if s not in self._vec:
            f = self.ft.fts(s)
            self._vec[s] = tuple(f.numeric()) if f else None
        return self._vec[s]

    def sub(self, a: str, b: str) -> float:
        if a == b:
            return 0.0
        k = (a, b) if a < b else (b, a)
        c = self._sub.get(k)
        if c is None:
            ba, bb = _base(a), _base(b)
            if ba == bb:
                c = 0.10
            elif frozenset((ba, bb)) in _DISCOUNT:
                c = 0.15
            else:
                va, vb = self._v(a), self._v(b)
                c = 1.0 if va is None or vb is None else min(
                    1.0, sum(abs(x - y) for x, y in zip(va, vb)) / self.FEAT_SCALE
                )
            self._sub[k] = c
        return c

    @staticmethod
    def indel(s: str, onset: bool) -> float:
        c = 0.30 if _base(s) in _WEAK else 0.70
        return c * (PhonDist.ONSET if onset else 1.0)

    def wed(self, a: tuple[str, ...], b: tuple[str, ...]) -> float:
        """Weighted articulatory edit distance normalized by longer sequence, in [0.0, 1.0]."""
        la, lb = len(a), len(b)
        if not la or not lb:
            return 1.0
        prev = [0.0] * (lb + 1)
        for j in range(1, lb + 1):
            prev[j] = prev[j - 1] + self.indel(b[j - 1], j == 1)
        for i in range(1, la + 1):
            cur = [prev[0] + self.indel(a[i - 1], i == 1)]
            for j in range(1, lb + 1):
                s = self.sub(a[i - 1], b[j - 1]) * (self.ONSET if i == j == 1 else 1.0)
                cur.append(min(
                    prev[j] + self.indel(a[i - 1], i == 1),
                    cur[j - 1] + self.indel(b[j - 1], j == 1),
                    prev[j - 1] + s,
                ))
            prev = cur
        return min(1.0, prev[lb] / max(la, lb))


def default_phondist() -> PhonDist:
    global _SHARED_PHONDIST
    if _SHARED_PHONDIST is None:
        _SHARED_PHONDIST = PhonDist()
    return _SHARED_PHONDIST


def _default_lexicon() -> dict[str, float]:
    global _SHARED_LEXICON
    if _SHARED_LEXICON is None:
        try:
            from wordfreq import top_n_list, zipf_frequency
            _SHARED_LEXICON = {w: zipf_frequency(w, "en") for w in top_n_list("en", 15000)}
        except Exception:
            _SHARED_LEXICON = {}
    return _SHARED_LEXICON


def _default_lexicon_segs(g2p: G2P, pd: PhonDist, limit: int = 2500) -> list[tuple[str, float, tuple[str, ...]]]:
    global _SHARED_LEXICON_SEGS
    if _SHARED_LEXICON_SEGS is None:
        lex = _default_lexicon()
        words = list(lex.keys())[:limit]
        if not words:
            _SHARED_LEXICON_SEGS = []
            return _SHARED_LEXICON_SEGS
        ipas = g2p.phonemize_batch(words)
        out: list[tuple[str, float, tuple[str, ...]]] = []
        for w, ipa in zip(words, ipas):
            segs = pd.segs(ipa) if ipa else ()
            if segs:
                _SHARED_IPA_CACHE.setdefault(w, ipa)
                _SHARED_SEGS_CACHE.setdefault(w, segs)
                out.append((w, lex[w], segs))
        _SHARED_LEXICON_SEGS = out
    return _SHARED_LEXICON_SEGS


# ───────────────────────── matcher ─────────────────────────

_VOC_PRE = {
    "hey", "hi", "hello", "ok", "okay", "thanks", "thank", "yo", "so", "and", "right",
    "over", "to", "ask", "about", "please", "excuse",
    "ei", "arre", "are", "shuno", "suno", "bolchi", "kire", "oi", "dada", "bhai", "yaar",
    "এই", "আরে", "শোনো", "বলছি", "কিরে", "ওই", "দাদা", "ভাই", "यार", "सुनो", "अरे",
}
_VOC_NEXT = {
    "can", "could", "would", "will", "do", "are", "what", "how", "any", "thoughts",
    "you", "did", "have", "should", "want", "please", "unmute", "share", "check",
    "koro", "bolo", "dekho", "paro", "parbe", "sunte", "paccho", "bolcho",
    "karo", "batao", "करो", "बताओ", "করো", "বলো",
}


@dataclass
class Tok:
    text: str
    norm: str
    prob: Optional[float] = None
    trail: str = ""
    lead: str = ""


@dataclass
class Hit:
    start: int
    end: int
    text: str
    score: float
    dist: float
    reasons: list[str] = field(default_factory=list)


def _norm(s: str) -> str:
    return unicodedata.normalize("NFKC", s).casefold().strip()


def tokenize(text: str) -> list[Tok]:
    """Whitespace split + Unicode-category punctuation strip (preserves Indic combining marks)."""
    out = []
    for raw in text.split():
        a, b = 0, len(raw)
        while a < b and unicodedata.category(raw[a]).startswith("P"):
            a += 1
        while b > a and unicodedata.category(raw[b - 1]).startswith("P"):
            b -= 1
        core = raw[a:b]
        if core:
            out.append(Tok(core, _norm(core), None, raw[b:], raw[:a]))
    return out


def from_whisper(words: Iterable) -> list[Tok]:
    """Convert faster-whisper Word objects, dicts, or (text, prob) tuples into Tok tokens."""
    toks = []
    for w in words:
        if isinstance(w, dict):
            text, prob = w.get("word", ""), w.get("probability")
        elif hasattr(w, "word"):
            text, prob = w.word, getattr(w, "probability", None)
        else:
            text, prob = w
        ts = tokenize(str(text))
        if ts:
            ts[0].prob = prob
            toks.append(ts[0])
    return toks


class PhoneticNameMatcher:
    def __init__(
        self,
        g2p: Optional[G2P] = None,
        *,
        soft: float = 0.33,
        accept: float = 0.60,
        common_zipf: float = 3.5,
        len_slack: Optional[int] = None,
        calibrate_collisions: bool = True,
    ):
        self.g2p = g2p or default_g2p()
        self.pd = default_phondist()
        self.soft = soft
        self.accept = accept
        self.common_zipf = common_zipf
        self.len_slack = len_slack
        self.calibrate_collisions = calibrate_collisions

        self.canonical_name: str = ""
        self.forms: set[str] = set()
        self.observed_forms: set[str] = set()
        self.prons: list[tuple[str, ...]] = []
        self.lex: dict[str, float] = {}
        self.collisions: list[tuple[str, float, float]] = []
        self._cache: dict[str, float] = {}

    # ---- enrollment & profile serialization ----
    def enroll(
        self,
        name: str,
        *,
        also_spelled: Iterable[str] = (),
        lexicon: Optional[Iterable[tuple[str, float]]] = None,
    ) -> None:
        if not self.canonical_name:
            self.canonical_name = name.strip()
        for n in (name, *also_spelled):
            norm_n = _norm(n)
            if not norm_n:
                continue
            self.forms.add(norm_n)
            # Strip spaces as an additional exact form (e.g. 'x y z' <-> 'xyz')
            compact = norm_n.replace(" ", "")
            if compact:
                self.forms.add(compact)
            for ipa in self.g2p.variants(n):
                self._add_pron(ipa)
        self._cache.clear()
        if lexicon is not None:
            self.lex = {w: z for w, z in lexicon}
        elif not self.lex:
            self.lex = _default_lexicon()
        if self.calibrate_collisions and self.lex:
            self._calibrate()

    def add_observed(self, asr_text: str) -> None:
        """Record an ASR-observed form (from TTS->ASR self-discovery or confirmed user feedback)."""
        cleaned = _norm(asr_text)
        if not cleaned:
            return
        toks = tokenize(asr_text)
        phrase_norm = " ".join(t.norm for t in toks)
        compact_norm = "".join(t.norm for t in toks)
        for form in (phrase_norm, compact_norm):
            if form:
                self.forms.add(form)
                self.observed_forms.add(form)
        ipa_spaced = self.g2p.phonemize(phrase_norm) if phrase_norm else ""
        if ipa_spaced:
            self._add_pron(ipa_spaced)
        if compact_norm and compact_norm != phrase_norm:
            ipa_joined = self.g2p.phonemize(compact_norm)
            if ipa_joined:
                self._add_pron(ipa_joined)
        self._cache.clear()
        if self.calibrate_collisions and self.lex:
            self._calibrate()

    def _add_pron(self, ipa: str) -> None:
        s = self.pd.segs(ipa) if ipa else ()
        if s and s not in self.prons:
            self.prons.append(s)

    def _effective_slack(self) -> int:
        if self.len_slack is not None:
            return self.len_slack
        if not self.prons:
            return 3
        max_len = max(len(p) for p in self.prons)
        return max(3, round(max_len * 0.45))

    def _calibrate(self) -> None:
        self.collisions = []
        if not self.prons:
            return
        slack = self._effective_slack()
        if self.lex is _default_lexicon():
            entries = _default_lexicon_segs(self.g2p, self.pd)
        else:
            words = list(self.lex.keys())
            ipas = self.g2p.phonemize_batch(words)
            entries = [
                (w, self.lex[w], self.pd.segs(ipa))
                for w, ipa in zip(words, ipas)
                if ipa
            ]
        # Also cache frequent single words from the lexicon cleanly within budget
        for w, z, segs in entries:
            if not segs or w in self.forms:
                continue
            d = 1.0
            for p in self.prons:
                if abs(len(p) - len(segs)) <= slack:
                    d = min(d, self.pd.wed(p, segs))
                    if d == 0.0:
                        break
            self._cache[w] = d
            if d <= self.soft:
                self.collisions.append((w, z, d))
        self.collisions.sort(key=lambda x: -x[1])

    def export_profile(self) -> dict[str, Any]:
        """Serialize enrolled phonetic profile so it can be cached or pushed to Android."""
        return {
            "version": 1,
            "canonical_name": self.canonical_name,
            "forms": sorted(self.forms),
            "observed_forms": sorted(self.observed_forms),
            "ipa_prons": [list(p) for p in self.prons],
            "collision_words": [w for w, _, _ in self.collisions[:150]],
        }

    @classmethod
    def from_profile(cls, data: dict[str, Any], g2p: Optional[G2P] = None) -> "PhoneticNameMatcher":
        m = cls(g2p=g2p, calibrate_collisions=False)
        m.canonical_name = data.get("canonical_name", "")
        m.forms = set(data.get("forms", ()))
        m.observed_forms = set(data.get("observed_forms", ()))
        m.prons = [tuple(p) for p in data.get("ipa_prons", ()) if p]
        m.lex = _default_lexicon()
        return m

    # ---- distance (cached) ----
    def dist(self, token_or_phrase_norm: str) -> float:
        key = token_or_phrase_norm.strip()
        if not key:
            return 1.0
        d = self._cache.get(key)
        if d is None:
            ipa = self.g2p.phonemize(key)
            segs = self.pd.segs(ipa) if ipa else ()
            d = 1.0
            slack = self._effective_slack()
            for p in self.prons:
                if segs and abs(len(p) - len(segs)) <= slack:
                    d = min(d, self.pd.wed(p, segs))
            if len(self._cache) > 100_000:
                self._cache.clear()
            self._cache[key] = d
        return d

    def dist_span(self, span_toks: Sequence[Tok]) -> float:
        """Evaluate both spaced reading ('eks wi jade') and joined reading ('ekswijade')."""
        spaced = " ".join(t.norm for t in span_toks)
        if len(span_toks) == 1:
            return self.dist(spaced)
        joined = "".join(t.norm for t in span_toks)
        return min(self.dist(spaced), self.dist(joined))

    # ---- runtime ----
    def match(self, toks: Sequence[Tok] | str) -> list[Hit]:
        if isinstance(toks, str):
            toks = tokenize(toks)
        hits: list[Hit] = []
        n = len(toks)
        max_len = max((len(f) for f in self.forms), default=8)
        char_cap = max(18, max_len * 3)

        for i in range(n):
            best: Optional[Hit] = None
            for end in range(i, min(n, i + 4)):
                span = toks[i : end + 1]
                # Never merge a leading greeting word ("Hey", "Hi", "Ok") into a multi-word name span
                if end > i and span[0].norm in _VOC_PRE:
                    break
                # Never merge across sentence-ending punctuation inside a span
                if end > i and any(any(p in t.trail for p in ".!?;:") for t in span[:-1]):
                    break
                joined = "".join(t.norm for t in span)
                if end > i and (len(joined) > char_cap or (len(span[-1].norm) > 8)):
                    break
                h = self._score_span(toks, i, end)
                if h and (best is None or h.score > best.score):
                    best = h
            if best:
                hits.append(best)
        return hits

    def _is_common_span(self, span: Sequence[Tok], norm_spaced: str, norm_joined: str) -> bool:
        if len(span) == 1:
            return self.lex.get(norm_spaced, 0.0) >= self.common_zipf
        if self.lex.get(norm_joined, 0.0) >= self.common_zipf:
            return True
        # Common English idioms ("save your", "say there", "take a") consist solely of
        # high-frequency words (Zipf >= 4.7); rare nouns like "hook" (4.28) or "jade" (3.6) won't suppress genuine hits.
        if all(self.lex.get(t.norm, 0.0) >= 4.7 for t in span):
            return True
        return False

    def _score_span(self, toks: Sequence[Tok], s: int, e: int) -> Optional[Hit]:
        span = toks[s : e + 1]
        text = " ".join(x.text for x in span)
        norm_spaced = " ".join(x.norm for x in span)
        norm_joined = "".join(x.norm for x in span)

        # Reject obvious third-person possessives at end of span ("Alex's", "XYZ's")
        if any(x.trail.startswith(("'s", "’s")) for x in span):
            return None

        if norm_spaced in self.forms or norm_joined in self.forms:
            return Hit(s, e, text, 1.0, 0.0, ["exact"])

        d = self.dist_span(span)
        if d > self.soft:
            return None

        why: list[str] = []
        phon = 1.0 - d / self.soft
        ev = 0.0

        prev = toks[s - 1].norm if s > 0 else ""
        nxt = toks[e + 1].norm if e + 1 < len(toks) else ""
        trail = toks[e].trail
        probs = [x.prob for x in span if x.prob is not None]
        prob = min(probs) if probs else None

        if prev in _VOC_PRE or any(c in trail for c in ",?!") or (s == 0 and nxt in _VOC_NEXT):
            ev += 0.30
            why.append("vocative")
        if prob is not None and prob < 0.55:
            ev += 0.20
            why.append(f"low_conf={prob:.2f}")
        if toks[s].text[:1].isupper() and s > 0:
            ev += 0.10
            why.append("cap")

        common = self._is_common_span(span, norm_spaced, norm_joined)
        w = 0.35 if common else 0.72
        if common:
            why.append("common_word")

        score = w * phon + ev
        if score < self.accept:
            return None
        return Hit(s, e, text, score, d, why)


def whisper_kwargs(name: str, *, extra_names: Sequence[str] = ()) -> dict:
    """Canonical-only conditioning kwargs for Whisper."""
    names = ", ".join((name, *extra_names))
    return dict(
        initial_prompt=f"Meeting participants: {names}.",
        hotwords=names,
        word_timestamps=True,
        beam_size=5,
        condition_on_previous_text=True,
    )
