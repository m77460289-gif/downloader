#!/usr/bin/env python3
"""Isolate vocals with Kim Vocal 2 (MDX-Net ONNX, 66MB).

Usage: vocal.py <input.wav 44.1k stereo> <output.wav>
STFT params from UVR model data: n_fft=7680 hop=1024 dim_f=3072 dim_t=256.
"""
import sys
from pathlib import Path

import numpy as np
import onnxruntime as ort
import soundfile as sf

BASE = Path(__file__).resolve().parent
N_FFT, HOP, DIM_F, DIM_T = 7680, 1024, 3072, 256


def stft(x):
    window = np.hanning(N_FFT).astype(np.float32)
    padded = np.pad(x, N_FFT // 2, mode="reflect")
    n_frames = 1 + (len(padded) - N_FFT) // HOP
    strides = (padded.strides[0] * HOP, padded.strides[0])
    frames = np.lib.stride_tricks.as_strided(
        padded, shape=(n_frames, N_FFT), strides=strides)
    return np.fft.rfft(frames * window, axis=1).T


def istft(spec, length):
    window = np.hanning(N_FFT).astype(np.float32)
    frames = np.fft.irfft(spec.T, n=N_FFT, axis=1) * window
    size = spec.shape[1] * HOP + N_FFT
    out = np.zeros(size, dtype=np.float64)
    norm = np.zeros(size, dtype=np.float64)
    for t in range(spec.shape[1]):
        start = t * HOP
        out[start:start + N_FFT] += frames[t]
        norm[start:start + N_FFT] += window ** 2
    norm[norm < 1e-8] = 1.0
    return (out / norm)[N_FFT // 2:N_FFT // 2 + length]


def main():
    src, dst = sys.argv[1], sys.argv[2]
    audio, sr = sf.read(src, always_2d=True)
    assert sr == 44100, sr
    length = len(audio)
    specs = [stft(audio[:, ch].astype(np.float32)) for ch in range(2)]
    n_frames = specs[0].shape[1]
    # pad time to multiple of DIM_T with overlap handled by chunking
    pad = (DIM_T - n_frames % DIM_T) % DIM_T
    specs = [np.pad(s, ((0, 0), (0, pad))) for s in specs]
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 2
    session = ort.InferenceSession(
        str(BASE / "models" / "vocal" / "Kim_Vocal_2.onnx"),
        sess_options=opts, providers=["CPUExecutionProvider"])
    out_specs = [np.zeros_like(s) for s in specs]
    step = DIM_T // 2
    counts = np.zeros(specs[0].shape[1], dtype=np.float32)
    starts = list(range(0, specs[0].shape[1] - DIM_T + 1, step))
    chunks = np.stack([
        np.stack([
            specs[0][:DIM_F, st:st + DIM_T].real,
            specs[0][:DIM_F, st:st + DIM_T].imag,
            specs[1][:DIM_F, st:st + DIM_T].real,
            specs[1][:DIM_F, st:st + DIM_T].imag,
        ]) for st in starts]).astype(np.float32)
    results = []
    for i in range(0, len(chunks), 4):
        results.append(session.run(
            None, {session.get_inputs()[0].name: chunks[i:i + 4]})[0])
    results = np.concatenate(results)
    for idx, st in enumerate(starts):
        for ch in range(2):
            out_specs[ch][:DIM_F, st:st + DIM_T] += (
                results[idx, ch * 2] + 1j * results[idx, ch * 2 + 1])
        counts[st:st + DIM_T] += 1
    counts[counts == 0] = 1
    vocals = np.stack([
        istft(out_specs[ch] / counts, length) for ch in range(2)], axis=1)
    sf.write(dst, vocals.astype(np.float32), sr)
    print("vocals isolated", flush=True)


if __name__ == "__main__":
    main()
