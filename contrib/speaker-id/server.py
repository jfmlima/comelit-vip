"""Reference speaker identification service for the comelit_vip integration. Experimental.

Runs on your own network. It keeps one averaged voice embedding per enrolled
name in ``/data/voices.json``. A voice that is only compared is never stored.

    POST   /identify            WAV body -> {"name": "Oma", "confidence": 0.83} or {"name": null}
    POST   /enroll?name=Oma     WAV body -> {"name": "Oma", "samples": 2}
    DELETE /voices[?name=Oma]            -> {"deleted": ["Oma"]}

Voice prints are biometric data. Enroll only people who agreed.
"""

from __future__ import annotations

import io
import json
import os
from pathlib import Path

import numpy as np
import soundfile
from fastapi import FastAPI, HTTPException, Request
from resemblyzer import VoiceEncoder, preprocess_wav

STORE = Path(os.environ.get("VOICES", "/data/voices.json"))
THRESHOLD = float(os.environ.get("THRESHOLD", "0.75"))  # cosine similarity; telephone sound needs tuning

app = FastAPI()
encoder = VoiceEncoder("cpu")


def _load() -> dict:
    return json.loads(STORE.read_text()) if STORE.exists() else {}


def _save(voices: dict) -> None:
    STORE.parent.mkdir(parents=True, exist_ok=True)
    STORE.write_text(json.dumps(voices))


async def _embedding(request: Request) -> np.ndarray:
    samples, rate = soundfile.read(io.BytesIO(await request.body()), dtype="float32")
    if samples.ndim > 1:
        samples = samples.mean(axis=1)
    if len(samples) < rate:  # under a second says nothing about a voice
        raise HTTPException(422, "at least one second of speech is needed")
    return encoder.embed_utterance(preprocess_wav(samples, source_sr=rate))


@app.post("/identify")
async def identify(request: Request) -> dict:
    """Compare a voice with the enrolled ones. Nothing of it is kept."""
    voice = await _embedding(request)
    best, score = None, 0.0
    for name, entry in _load().items():
        known = np.array(entry["embedding"])
        similarity = float(np.dot(voice, known) / (np.linalg.norm(voice) * np.linalg.norm(known)))
        if similarity > score:
            best, score = name, similarity
    return {"name": best if score >= THRESHOLD else None, "confidence": round(score, 3)}


@app.post("/enroll")
async def enroll(name: str, request: Request) -> dict:
    """Add a sample to a name's voice print."""
    voice = await _embedding(request)
    voices = _load()
    entry = voices.get(name, {"embedding": [0.0] * len(voice), "samples": 0})
    count = entry["samples"]
    entry["embedding"] = ((np.array(entry["embedding"]) * count + voice) / (count + 1)).tolist()
    entry["samples"] = count + 1
    voices[name] = entry
    _save(voices)
    return {"name": name, "samples": entry["samples"]}


@app.delete("/voices")
async def delete(name: str | None = None) -> dict:
    """Delete one voice print, or all of them."""
    voices = _load()
    gone = [name] if name in voices else [] if name else list(voices)
    for item in gone:
        voices.pop(item, None)
    _save(voices)
    return {"deleted": gone}
