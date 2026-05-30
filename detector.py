#!/usr/bin/env python3
"""
detector.py  —  Pure-Python outdoor footstep detector for Termux/Android
Version: 2.0.0-pure  (zero dependencies, stdlib only)
"""

import sys
import wave
import struct
import math
import argparse


def read_wav(path):
    with wave.open(path, 'rb') as wf:
        nchannels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        framerate = wf.getframerate()
        nframes = wf.getnframes()
        raw = wf.readframes(nframes)

        if sampwidth != 2:
            raise ValueError(f"Only 16-bit WAV supported, got width={sampwidth}")

        count = len(raw) // 2
        fmt = '<' + 'h' * count
        ints = struct.unpack(fmt, raw)
        samples = [s / 32768.0 for s in ints]

        if nchannels == 2:
            samples = [(samples[i] + samples[i + 1]) * 0.5
                       for i in range(0, len(samples), 2)]

        return samples, framerate


def iir_highpass(samples, cutoff_ratio):
    alpha = cutoff_ratio
    out = []
    x_prev = 0.0
    y_prev = 0.0
    for x in samples:
        y = x - x_prev + (1.0 - alpha) * y_prev
        out.append(y)
        x_prev = x
        y_prev = y
    return out


def ema_lowpass(samples, alpha):
    out = []
    y = 0.0
    for x in samples:
        y += alpha * (x - y)
        out.append(y)
    return out


def bandpass_filter(samples, sr, lowcut=80, highcut=3000):
    hp = iir_highpass(samples, cutoff_ratio=lowcut / sr)
    return ema_lowpass(hp, alpha=0.15)


def frame_rms(samples, frame_size):
    rms = []
    n = len(samples)
    i = 0
    while i < n:
        frame = samples[i:i + frame_size]
        if len(frame) < frame_size // 2:
            break
        sq_sum = sum(s * s for s in frame)
        rms.append(math.sqrt(sq_sum / len(frame)))
        i += frame_size
    return rms


def detect(samples, sr, framems, threshold_rms, threshold_factor,
           min_consecutive=2, lowcut=80, highcut=3000):
    filtered = bandpass_filter(samples, sr, lowcut, highcut)
    frame_size = max(1, int(sr * framems / 1000.0))
    rms_values = frame_rms(filtered, frame_size)
    if not rms_values:
        return False, 0.0, 0.0, 0.0

    sorted_rms = sorted(rms_values)
    idx = max(1, int(len(sorted_rms) * 0.25))
    noise_floor = sum(sorted_rms[:idx]) / idx
    adaptive = max(threshold_rms, noise_floor * threshold_factor)

    max_rms = max(rms_values)
    consecutive = 0
    detected = False
    for v in rms_values:
        if v > adaptive:
            consecutive += 1
            if consecutive >= min_consecutive:
                detected = True
                break
        else:
            consecutive = 0

    return detected, max_rms, noise_floor, adaptive


def main():
    parser = argparse.ArgumentParser(
        description="Pure-Python outdoor footstep detector for Termux"
    )
    parser.add_argument("wav", help="Input WAV path")
    parser.add_argument("--framems", type=float, default=30.0)
    parser.add_argument("--threshold", type=float, default=0.02)
    parser.add_argument("--thresholdfactor", type=float, default=4.0)
    parser.add_argument("--debouncems", type=float, default=1000.0)
    parser.add_argument("--min-consecutive", type=int, default=3)
    args = parser.parse_args()

    try:
        samples, sr = read_wav(args.wav)
        detected, max_rms, noise_floor, adaptive = detect(
            samples, sr,
            framems=args.framems,
            threshold_rms=args.threshold,
            threshold_factor=args.thresholdfactor,
            min_consecutive=args.min_consecutive,
            lowcut=80,
            highcut=3000
        )

        if detected:
            print(
                f"DETECTED max_rms={max_rms:.5f} "
                f"noise_floor={noise_floor:.5f} "
                f"adaptive={adaptive:.5f}"
            )
    except Exception as e:
        sys.stderr.write(f"detector error: {e}\n")
        sys.exit(1)


if __name__ == "__main__":
    main()
