"""Hop through likely voice channels, score for voice activity, list top candidates.

Voice-likelihood score combines:
- envelope variance over time (constant carrier or noise = low; voice/bursts = high)
- spectral energy ratio in 200-3000 Hz (speech formant band) vs total

Doesn't transcribe — just finds where people are talking right now.
"""
from __future__ import annotations
import sys, time
import numpy as np
from scipy.signal import firwin, lfilter, welch, decimate
from rtlsdr import RtlSdr

# ── Frequencies to scan (Calgary-relevant non-broadcast voice) ───────────────
CHANNELS: dict[str, int] = {
    # 2m amateur (simplex + common repeater outputs)
    "2m  146.520 nat'l call":  146_520_000,
    "2m  146.460":             146_460_000,
    "2m  146.580":             146_580_000,
    "2m  145.230 (rpt)":       145_230_000,
    "2m  145.310 (rpt)":       145_310_000,
    "2m  147.150 (rpt)":       147_150_000,
    "2m  147.330 (rpt)":       147_330_000,

    # MURS (license-free VHF business)
    "MURS 151.820":            151_820_000,
    "MURS 154.600":            154_600_000,

    # Railroad AAR (CP/CN through Calgary)
    "RR  160.215 (CP)":        160_215_000,
    "RR  160.785 (CN)":        160_785_000,
    "RR  161.205 (CN)":        161_205_000,

    # 70cm amateur repeaters (Calgary area)
    "70cm 444.350 (rpt)":      444_350_000,
    "70cm 444.700 (rpt)":      444_700_000,
    "70cm 446.000 simplex":    446_000_000,

    # UHF business / public service (analog channels in the 460-461 cluster)
    "UHF biz 460.150":         460_150_000,
    "UHF biz 460.475":         460_475_000,
    "UHF biz 460.625":         460_625_000,
    "UHF biz 460.990":         460_990_000,
    "UHF biz 461.025":         461_025_000,

    # FRS/GMRS (consumer family radios)
    "FRS  1   462.5625":       462_562_500,
    "FRS  3   462.6125":       462_612_500,
    "FRS  5   462.6625":       462_662_500,
    "FRS  7   462.7125":       462_712_500,
}

FS = 1_024_000
TUNE_OFFSET = 200_000
DWELL_S = 3.0
CHANNEL_FILTER_HZ = 8000


def nfm_demod_short(iq: np.ndarray) -> np.ndarray:
    """Quick channel-filtered NFM demod -> 32 kHz audio."""
    taps = firwin(127, CHANNEL_FILTER_HZ, fs=FS)
    iq_r = lfilter(taps, 1.0, iq.real)
    iq_i = lfilter(taps, 1.0, iq.imag)
    iq_filt = iq_r + 1j * iq_i
    iq_dec = iq_filt[::32]  # 32 kHz IQ
    return np.angle(iq_dec[1:] * np.conj(iq_dec[:-1]))


def score_voice(audio: np.ndarray, audio_fs: int = 32000) -> dict:
    """Return per-channel features + composite voice-likelihood score."""
    if len(audio) < audio_fs:
        return {"score": -1, "rms": 0, "burst_ratio": 0, "voice_band_ratio": 0}

    # Envelope variation: ratio of max 100ms RMS to mean 100ms RMS
    win = int(audio_fs * 0.1)
    rms_blocks = np.array([
        float(np.sqrt(np.mean(audio[i:i+win]**2)))
        for i in range(0, len(audio) - win, win)
    ])
    rms_blocks = np.maximum(rms_blocks, 1e-9)
    burst_ratio = float(rms_blocks.max() / rms_blocks.mean())

    # Spectral energy in speech formant band (200-3000 Hz) vs total
    f, psd = welch(audio, fs=audio_fs, nperseg=2048)
    total = float(psd.sum()) or 1e-9
    voice_band = float(psd[(f >= 200) & (f <= 3000)].sum())
    voice_band_ratio = voice_band / total

    overall_rms = float(np.sqrt(np.mean(audio**2)))
    # Composite score: weight bursts heavily, then voice-band energy
    score = np.log10(burst_ratio + 0.5) * 2.0 + voice_band_ratio * 3.0
    return {"score": score, "rms": overall_rms,
            "burst_ratio": burst_ratio, "voice_band_ratio": voice_band_ratio}


def main():
    sdr = RtlSdr()
    sdr.sample_rate = FS
    sdr.gain = "auto"

    n_samples = int(FS * DWELL_S)
    chunk = 256 * 1024

    print(f">> Hopping {len(CHANNELS)} channels @ {DWELL_S:.1f}s each (~{len(CHANNELS)*DWELL_S:.0f}s total)")
    print(f"   tune offset: {TUNE_OFFSET//1000} kHz; channel filter ±{CHANNEL_FILTER_HZ//1000} kHz NFM")
    print("-" * 100)
    results = []
    t0 = time.time()
    for name, fc in CHANNELS.items():
        sdr.center_freq = fc - TUNE_OFFSET
        _ = sdr.read_samples(chunk)  # flush after retune
        parts = []; got = 0
        while got < n_samples:
            n_this = min(chunk, n_samples - got)
            parts.append(sdr.read_samples(n_this))
            got += n_this
        iq = np.concatenate(parts)
        t = np.arange(len(iq)) / FS
        iq = iq * np.exp(-1j * 2 * np.pi * TUNE_OFFSET * t)
        audio = nfm_demod_short(iq)
        s = score_voice(audio, audio_fs=FS // 32)
        flag = "  <-- LIKELY VOICE" if s["score"] > 1.5 else ("  <- maybe" if s["score"] > 1.0 else "")
        print(f"  {name:30s} {fc/1e6:7.4f} MHz | burst={s['burst_ratio']:5.2f}x  voice-band={s['voice_band_ratio']*100:4.0f}%  score={s['score']:+5.2f}{flag}")
        results.append((s["score"], fc, name, s))
    sdr.close()
    print("-" * 100)
    print(f"Scan complete in {time.time()-t0:.0f}s\n")

    results.sort(reverse=True)
    print("TOP 5 candidates by voice-likelihood score:")
    for score, fc, name, s in results[:5]:
        print(f"  {fc/1e6:8.4f} MHz | {name:30s} | score={score:+5.2f}  burst={s['burst_ratio']:.2f}x  voice-band={s['voice_band_ratio']*100:.0f}%")


if __name__ == "__main__":
    main()
