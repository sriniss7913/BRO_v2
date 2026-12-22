#!/usr/bin/env python3
"""Offline speaker verification (WeSpeaker CAM++ ONNX, 512-dim embeddings).

Pipeline: 16k mono wav -> Kaldi-style 80-dim log-mel fbank (25ms/10ms, Povey)
-> CMN -> ONNX CAM++ -> L2-normalized 512-dim embedding -> cosine similarity.
"""
import os, json, sqlite3, subprocess, tempfile, wave
import numpy as np

BASE = os.path.dirname(os.path.abspath(__file__))
MODEL = os.path.join(BASE, "models", "voiceprint", "wespeaker_en_voxceleb_CAM++.onnx")
DB = os.path.join(BASE, "bro_state.db")
SR = 16000
FRAME_LEN = 400   # 25 ms
FRAME_SHIFT = 160 # 10 ms
N_FFT = 512
N_MELS = 80
LOW_FREQ = 20.0
HIGH_FREQ = 8000.0
PREEMPH = 0.97
THRESHOLD = 0.75

_session = None

def _get_session():
    global _session
    if _session is None:
        import onnxruntime as ort
        _session = ort.InferenceSession(MODEL, providers=["CPUExecutionProvider"])
    return _session

def _hz_to_mel(f):
    return 1127.0 * np.log(1.0 + f / 700.0)

def _mel_to_hz(m):
    return 700.0 * (np.exp(m / 1127.0) - 1.0)

def _mel_filterbank():
    mels = np.linspace(_hz_to_mel(LOW_FREQ), _hz_to_mel(HIGH_FREQ), N_MELS + 2)
    hz = _mel_to_hz(mels)
    bins = np.floor((N_FFT + 1) * hz / SR).astype(int)
    fb = np.zeros((N_MELS, N_FFT // 2 + 1), dtype=np.float32)
    for m in range(1, N_MELS + 1):
        left, center, right = bins[m - 1], bins[m], bins[m + 1]
        if center == left: center = left + 1
        if right == center: right = center + 1
        for k in range(left, center):
            if 0 <= k < fb.shape[1]:
                fb[m - 1, k] = (k - left) / (center - left)
        for k in range(center, right):
            if 0 <= k < fb.shape[1]:
                fb[m - 1, k] = (right - k) / (right - center)
    return fb

_FB = None

def compute_fbank(wav: np.ndarray) -> np.ndarray:
    """wav: float32 mono 16k in [-1,1]. Returns [T, 80] float32 (CMN applied)."""
    global _FB
    if _FB is None:
        _FB = _mel_filterbank()
    x = wav.astype(np.float32)
    if len(x) < FRAME_LEN:
        x = np.pad(x, (0, FRAME_LEN - len(x)))
    n_frames = 1 + (len(x) - FRAME_LEN) // FRAME_SHIFT
    idx = np.arange(FRAME_LEN)[None, :] + FRAME_SHIFT * np.arange(n_frames)[:, None]
    frames = x[idx].copy()
    frames -= frames.mean(axis=1, keepdims=True)          # remove DC
    frames[:, 1:] -= PREEMPH * frames[:, :-1]             # pre-emphasis
    n = np.arange(FRAME_LEN)
    window = (0.5 - 0.5 * np.cos(2 * np.pi * n / (FRAME_LEN - 1))) ** 0.85  # Povey
    frames *= window[None, :]
    spec = np.fft.rfft(frames, n=N_FFT, axis=1)
    power = (spec.real ** 2 + spec.imag ** 2).astype(np.float32)
    mel = power @ _FB.T
    feats = np.log(np.maximum(mel, 1e-10)).astype(np.float32)
    feats -= feats.mean(axis=0, keepdims=True)            # CMN
    return feats

def embed_wav(wav: np.ndarray) -> np.ndarray:
    feats = compute_fbank(wav)
    sess = _get_session()
    out = sess.run(None, {"feats": feats[None, :, :]})[0][0]
    out = out.astype(np.float32)
    n = np.linalg.norm(out)
    return out / (n + 1e-9)

def load_wav(path: str) -> np.ndarray:
    """Load any audio file -> float32 mono 16k using bundled ffmpeg."""
    if path.lower().endswith(".wav"):
        try:
            with wave.open(path, "rb") as w:
                if w.getframerate() == SR and w.getnchannels() == 1 and w.getsampwidth() == 2:
                    data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
                    return data.astype(np.float32) / 32768.0
        except Exception:
            pass
    import imageio_ffmpeg
    ff = imageio_ffmpeg.get_ffmpeg_exe()
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
        tmp = tf.name
    try:
        subprocess.run([ff, "-y", "-i", path, "-ac", "1", "-ar", str(SR), "-f", "wav", tmp],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with wave.open(tmp, "rb") as w:
            data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
        return data.astype(np.float32) / 32768.0
    finally:
        try: os.unlink(tmp)
        except OSError: pass

def cosine(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.dot(a, b) / ((np.linalg.norm(a) * np.linalg.norm(b)) + 1e-9))

# ---------- enrollment storage in bro_state.db (memories table) ----------
ENROLL_KEY = "voiceprint_srini"

def save_embedding(emb: np.ndarray, meta: dict | None = None) -> None:
    conn = sqlite3.connect(DB)
    try:
        val = json.dumps({"dim": int(emb.shape[0]), "emb": [round(float(v), 6) for v in emb],
                          "meta": meta or {}})
        conn.execute("""INSERT INTO memories (key, value, category, source_agent, updated_at)
                        VALUES (?, ?, 'voiceprint', 'voiceprint', datetime('now'))
                        ON CONFLICT(key) DO UPDATE SET value=excluded.value,
                        updated_at=datetime('now')""", (ENROLL_KEY, val))
        conn.commit()
    finally:
        conn.close()

def load_embedding() -> np.ndarray | None:
    conn = sqlite3.connect(DB)
    try:
        row = conn.execute("SELECT value FROM memories WHERE key=?", (ENROLL_KEY,)).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    d = json.loads(row[0])
    return np.array(d["emb"], dtype=np.float32)

def verify_file(path: str) -> dict:
    ref = load_embedding()
    if ref is None:
        return {"enrolled": False, "error": "no enrolled voiceprint"}
    wav = load_wav(path)
    emb = embed_wav(wav)
    score = cosine(ref, emb)
    return {"enrolled": True, "score": round(score, 4), "match": bool(score >= THRESHOLD),
            "threshold": THRESHOLD, "duration_s": round(len(wav) / SR, 2)}

if __name__ == "__main__":
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else "help"
    if cmd == "enroll":
        p = sys.argv[2]
        wav = load_wav(p)
        emb = embed_wav(wav)
        save_embedding(emb, {"source": os.path.basename(p), "duration_s": round(len(wav)/SR, 2)})
        print(json.dumps({"status": "ok", "enrolled": True, "dim": int(emb.shape[0]),
                          "duration_s": round(len(wav)/SR, 2), "norm": round(float(np.linalg.norm(emb)), 4)}))
    elif cmd == "verify":
        print(json.dumps(verify_file(sys.argv[2])))
    elif cmd == "selftest":
        p = sys.argv[2]
        wav = load_wav(p)
        half = len(wav) // 2
        e1, e2 = embed_wav(wav[:half]), embed_wav(wav[half:])
        print(json.dumps({"half_similarity": round(cosine(e1, e2), 4),
                          "duration_s": round(len(wav)/SR, 2)}))
    else:
        print("usage: voiceprint.py enroll <wav> | verify <wav> | selftest <wav>")
