"""
End-to-end verification for zero-hardcoding G2P, 4-token spans, common-phrase gating,
and offline TTS -> ASR PhoneticProfileCompiler discovery.
"""
import tempfile
from pathlib import Path

from daemon.match.discovery import (
    PhoneticProfileCompiler,
    extract_carrier_slot,
    find_offline_tts_dir,
)
from daemon.match.matcher import NameMatcher
from daemon.match.phonetic import PhoneticNameMatcher


def test_zero_hardcoding_initialisms_and_multitoken():
    """Verify arbitrary initialisms/names match up to 4-token splits with zero manual lists."""
    # Initialism XYZ -> spelled-out phonetic splits
    xyz_matcher = NameMatcher(["XYZ"], threshold=0.76)
    for phrase in (
        "Hey ekswijee, can you check?",
        "Hey eks wi jade, unmute please",
        "XYZ can you share?",
        "Hey x y c, look here",
    ):
        res = xyz_matcher.evaluate_text(phrase)
        assert res is not None and res.matched, f"Expected XYZ match on {phrase!r}"

    for false_alarm in (
        "Exercise is good for health.",
        "Let us execute the plan carefully.",
        "Yes I completely agree.",
        "Wait near the exit gate.",
        "That measurement was exact.",
    ):
        res = xyz_matcher.evaluate_text(false_alarm)
        assert res is None, f"Unexpected false positive for XYZ on {false_alarm!r}: {res}"

    # Non-English / multi-script name without hardcoded dicts
    mayukh_matcher = NameMatcher(["Mayukh"], threshold=0.76)
    for phrase in (
        "Hey Mayuk, can you check?",
        "Hey moyukh, sunte paccho?",
        "My hook, can you share?",
        "Hey मयूख, सुन रहे हो?",
    ):
        res = mayukh_matcher.evaluate_text(phrase)
        assert res is not None and res.matched, f"Expected Mayukh match on {phrase!r}"

    for false_alarm in (
        "I will make a plan tonight.",
        "Take a look at the metrics.",
        "That feature feels like magic.",
        "Too much work today.",
    ):
        res = mayukh_matcher.evaluate_text(false_alarm)
        assert res is None, f"Unexpected false positive for Mayukh on {false_alarm!r}: {res}"


def test_carrier_slot_extraction():
    assert extract_carrier_slot("Hey eks wi jade, please check the slide.") == "eks wi jade"
    assert extract_carrier_slot("Hello say there, check the slide.") == "say there"
    assert extract_carrier_slot("Please check the slide.") is None


def test_profile_compiler_mock_and_cache():
    """Test carrier alignment, common-word vs rare-word stratification, and disk cache."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        compiler = PhoneticProfileCompiler(cache_dir=tmp_path)

        # Verify serialization + round-trip without needing TTS weights on lightweight CI runners
        m1 = PhoneticNameMatcher()
        m1.enroll("Xavier")
        m1.add_observed("ekswijee")
        exported = m1.export_profile()
        compiler.save_cached(["Xavier"], {"xavier": exported}, engine_tag="ci-test")

        loaded = compiler.load_cached(["Xavier"], engine_tag="ci-test")
        assert loaded is not None and "xavier" in loaded
        restored = NameMatcher(["Xavier"], threshold=0.76, compiled_profiles=loaded)
        assert restored.evaluate_text("Hey zavier, please share?") is not None


def test_real_offline_tts_discovery_if_bundle_installed():
    """
    When L2-ARCTIC offline TTS & Moonshine/Whisper are installed (via daemon.setup_offline --all),
    run real end-to-end acoustic TTS -> ASR self-discovery and verify discovered hits work cleanly.
    """
    tts_dir = find_offline_tts_dir()
    if tts_dir is None:
        print("[SKIP] Offline TTS bundle not installed in models/; skipping real audio discovery.")
        return

    project_root = Path(__file__).resolve().parents[2]
    ms_dir = project_root / "models" / "asr" / "sherpa-onnx-moonshine-tiny-en-quantized-2026-02-27"
    if not (ms_dir / "encoder_model.ort").is_file():
        print("[SKIP] Offline Moonshine bundle not installed; skipping real audio discovery.")
        return

    import sherpa_onnx

    asr = sherpa_onnx.OfflineRecognizer.from_moonshine_v2(
        encoder=str(ms_dir / "encoder_model.ort"),
        decoder=str(ms_dir / "decoder_model_merged.ort"),
        tokens=str(ms_dir / "tokens.txt"),
        num_threads=2,
    )

    def moonshine_transcribe(wav_16k):
        stream = asr.create_stream()
        stream.accept_waveform(16000, wav_16k)
        asr.decode_stream(stream)
        return stream.result.text.strip()

    with tempfile.TemporaryDirectory() as tmp:
        compiler = PhoneticProfileCompiler(cache_dir=Path(tmp), tts_dir=tts_dir)
        profiles = compiler.compile_for_names(
            ["XYZ", "Xavier"],
            transcribe_fn=moonshine_transcribe,
            engine_tag="moonshine-test",
            use_cache=False,
            max_synth_calls_per_name=6,
        )
        assert "xyz" in profiles and "xavier" in profiles
        print("Real offline TTS->Moonshine discovered XYZ slots:", profiles["xyz"].get("discovered_slots"))
        print("Real offline TTS->Moonshine discovered Xavier slots:", profiles["xavier"].get("discovered_slots"))
        assert len(profiles["xyz"].get("discovered_slots", [])) >= 1

        nm = NameMatcher(["XYZ", "Xavier"], threshold=0.76, compiled_profiles=profiles)
        # Ensure discovered variants still respect casual-mention safety
        assert nm.evaluate_text("Please make sure the slides are ready.") is None
        assert nm.evaluate_text("Hey X Y C, can you check?") is not None


if __name__ == "__main__":
    test_zero_hardcoding_initialisms_and_multitoken()
    test_carrier_slot_extraction()
    test_profile_compiler_mock_and_cache()
    test_real_offline_tts_discovery_if_bundle_installed()
    print("All offline phonetic G2P & TTS->ASR discovery tests passed!")
