import re
from typing import Dict, List

import numpy as np


class PhoneticAcousticMapper:
    """
    Tier 4 Phase 4: Dynamic Phonetic-to-Acoustic Prototype Mapper.
    Translates arbitrary user names into sequences of 80-bin Mel acoustic
    spectral prototypes using bundled offline G2P (espeak-ng -> ARPAbet),
    with a zero-dependency rule fallback if G2P is unavailable.
    """

    PHONEME_PROTOTYPES: Dict[str, np.ndarray] = {}

    # IPA base symbol -> ARPAbet acoustic prototype key
    _IPA_TO_ARPA: Dict[str, str] = {
        "ɑ": "AA", "a": "AA", "ɒ": "AA", "æ": "AE", "ʌ": "AH", "ə": "AH", "ɐ": "AH", "əɹ": "ER",
        "ɚ": "ER", "ɜ": "ER", "ɛ": "EH", "e": "EH", "ɪ": "IH", "ᵻ": "IH", "i": "IY", "y": "IY",
        "u": "UW", "ʊ": "UW", "o": "OW", "ɔ": "OW", "s": "S", "z": "Z", "ʃ": "SH", "ʒ": "SH",
        "ʤ": "JH", "ʧ": "SH", "ʝ": "Y", "f": "F", "v": "W", "w": "W", "h": "HH", "ɦ": "HH",
        "x": "K", "m": "M", "n": "N", "ŋ": "NG", "k": "K", "ɡ": "G", "g": "G", "t": "T", "ʈ": "T",
        "d": "D", "ɖ": "D", "θ": "T", "ð": "D", "p": "P", "b": "B", "l": "L", "ɫ": "L", "r": "R",
        "ɹ": "R", "ɾ": "R", "ɽ": "R", "j": "Y",
    }

    @classmethod
    def _init_prototypes(cls):
        if cls.PHONEME_PROTOTYPES:
            return

        def make_profile(low: float, mid_low: float, mid_high: float, high: float) -> np.ndarray:
            profile = np.zeros(80, dtype=np.float32)
            profile[0:16] = low
            profile[16:36] = mid_low
            profile[36:56] = mid_high
            profile[56:80] = high
            norm = np.linalg.norm(profile)
            return profile / norm if norm > 0 else profile

        cls.PHONEME_PROTOTYPES["AA"] = make_profile(0.8, 0.9, 0.4, 0.1)
        cls.PHONEME_PROTOTYPES["AE"] = make_profile(0.7, 0.9, 0.7, 0.2)
        cls.PHONEME_PROTOTYPES["AH"] = make_profile(0.8, 0.7, 0.4, 0.1)
        cls.PHONEME_PROTOTYPES["EH"] = make_profile(0.6, 0.9, 0.6, 0.2)
        cls.PHONEME_PROTOTYPES["IH"] = make_profile(0.8, 0.6, 0.7, 0.2)
        cls.PHONEME_PROTOTYPES["IY"] = make_profile(0.9, 0.4, 0.9, 0.3)
        cls.PHONEME_PROTOTYPES["UW"] = make_profile(0.9, 0.5, 0.3, 0.1)
        cls.PHONEME_PROTOTYPES["OW"] = make_profile(0.8, 0.7, 0.3, 0.1)
        cls.PHONEME_PROTOTYPES["ER"] = make_profile(0.7, 0.8, 0.5, 0.2)

        cls.PHONEME_PROTOTYPES["S"] = make_profile(0.1, 0.2, 0.6, 1.0)
        cls.PHONEME_PROTOTYPES["Z"] = make_profile(0.3, 0.3, 0.6, 0.9)
        cls.PHONEME_PROTOTYPES["SH"] = make_profile(0.1, 0.3, 0.9, 0.8)
        cls.PHONEME_PROTOTYPES["JH"] = make_profile(0.4, 0.4, 0.8, 0.8)
        cls.PHONEME_PROTOTYPES["F"] = make_profile(0.2, 0.4, 0.5, 0.7)
        cls.PHONEME_PROTOTYPES["HH"] = make_profile(0.2, 0.5, 0.6, 0.5)

        cls.PHONEME_PROTOTYPES["M"] = make_profile(1.0, 0.4, 0.2, 0.05)
        cls.PHONEME_PROTOTYPES["N"] = make_profile(0.9, 0.6, 0.3, 0.1)
        cls.PHONEME_PROTOTYPES["NG"] = make_profile(0.9, 0.4, 0.2, 0.05)

        cls.PHONEME_PROTOTYPES["K"] = make_profile(0.2, 0.4, 0.9, 0.6)
        cls.PHONEME_PROTOTYPES["G"] = make_profile(0.4, 0.5, 0.8, 0.4)
        cls.PHONEME_PROTOTYPES["T"] = make_profile(0.2, 0.3, 0.8, 0.8)
        cls.PHONEME_PROTOTYPES["D"] = make_profile(0.4, 0.4, 0.7, 0.6)
        cls.PHONEME_PROTOTYPES["P"] = make_profile(0.3, 0.4, 0.6, 0.4)
        cls.PHONEME_PROTOTYPES["B"] = make_profile(0.5, 0.4, 0.5, 0.3)

        cls.PHONEME_PROTOTYPES["L"] = make_profile(0.8, 0.8, 0.5, 0.2)
        cls.PHONEME_PROTOTYPES["R"] = make_profile(0.7, 0.7, 0.6, 0.3)
        cls.PHONEME_PROTOTYPES["Y"] = make_profile(0.8, 0.6, 0.8, 0.3)
        cls.PHONEME_PROTOTYPES["W"] = make_profile(0.9, 0.6, 0.3, 0.1)

    @classmethod
    def text_to_phonemes(cls, text: str) -> List[str]:
        """Convert arbitrary name dynamically into ARPAbet phoneme sequence via bundled G2P."""
        raw = text.strip()
        if not raw:
            return []
        cls._init_prototypes()

        # Prefer bundled EspeakG2P + PanPhon segmentation when available
        try:
            from daemon.match.phonetic import default_g2p, default_phondist
            g2p = default_g2p()
            pd = default_phondist()
            variants = g2p.variants(raw)
            if variants:
                segs = pd.segs(variants[0])
                mapped = [cls._IPA_TO_ARPA.get(s) for s in segs]
                arpa = [p for p in mapped if p]
                if arpa:
                    return arpa
        except Exception:
            pass

        clean = re.sub(r"[^\w]", "", raw).upper()
        if not clean:
            return []

        phonemes = []
        i = 0
        n = len(clean)
        while i < n:
            sub2 = clean[i : i + 2]
            if sub2 in ("CH", "SH"):
                phonemes.append("SH")
                i += 2
            elif sub2 == "TH":
                phonemes.append("T")
                i += 2
            elif sub2 == "KH":
                phonemes.extend(["K", "HH"])
                i += 2
            elif sub2 == "PH":
                phonemes.append("F")
                i += 2
            elif sub2 in ("EE", "EA"):
                phonemes.append("IY")
                i += 2
            elif sub2 == "OO":
                phonemes.append("UW")
                i += 2
            elif sub2 in ("OU", "OW"):
                phonemes.append("OW")
                i += 2
            else:
                ch = clean[i]
                if ch == "A":
                    phonemes.append("AE" if i == 0 else "AA")
                elif ch == "E":
                    phonemes.append("EH")
                elif ch == "I":
                    phonemes.append("IY")
                elif ch == "O":
                    phonemes.append("OW")
                elif ch == "U":
                    phonemes.append("UW")
                elif ch == "Y":
                    phonemes.append("Y")
                elif ch == "S":
                    phonemes.append("S")
                elif ch == "Z":
                    phonemes.append("Z")
                elif ch == "M":
                    phonemes.append("M")
                elif ch == "N":
                    phonemes.append("N")
                elif ch in ("K", "C", "Q"):
                    phonemes.append("K")
                elif ch == "X":
                    phonemes.extend(["K", "S"])
                elif ch == "T":
                    phonemes.append("T")
                elif ch == "D":
                    phonemes.append("D")
                elif ch == "P":
                    phonemes.append("P")
                elif ch == "B":
                    phonemes.append("B")
                elif ch == "L":
                    phonemes.append("L")
                elif ch == "R":
                    phonemes.append("R")
                elif ch == "H":
                    phonemes.append("HH")
                elif ch in ("W", "V"):
                    phonemes.append("W")
                i += 1

        return phonemes if phonemes else ["AA"]

    @classmethod
    def get_template_matrix(cls, name: str) -> np.ndarray:
        """Build a [n_phonemes, 80] prototype trajectory matrix for a target name."""
        cls._init_prototypes()
        phonemes = cls.text_to_phonemes(name)
        matrices = [cls.PHONEME_PROTOTYPES.get(p, cls.PHONEME_PROTOTYPES["AA"]) for p in phonemes]
        if not matrices:
            return np.ones((1, 80), dtype=np.float32) / np.sqrt(80)
        return np.vstack(matrices)
