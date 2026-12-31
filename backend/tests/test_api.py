import io

import numpy as np
import pytest
import soundfile as sf
from fastapi.testclient import TestClient

import app as app_module
from detection import detect_chord

SAMPLE_RATE = 22050


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(app_module, "NTFY_TOPIC", "")
    return TestClient(app_module.app)


def wav(samples):
    buffer = io.BytesIO()
    sf.write(buffer, samples, SAMPLE_RATE, format="WAV", subtype="PCM_16")
    return buffer.getvalue()


def plucked_notes(midi_notes, seconds=0.8):
    t = np.arange(int(seconds * SAMPLE_RATE)) / SAMPLE_RATE
    notes = []
    for midi in midi_notes:
        freq = 440 * 2 ** ((midi - 69) / 12)
        tone = sum(np.sin(2 * np.pi * freq * h * t) / h for h in range(1, 5))
        notes.append(tone * np.exp(-3 * t))
    # /detect trims 0.3s from each end, so lead in with a throwaway note.
    samples = np.concatenate([notes[0][: SAMPLE_RATE // 2], *notes])
    return 0.4 * samples / np.abs(samples).max()


def detect(client, audio):
    return client.post("/detect", files={"file": ("clip.wav", audio, "audio/wav")})


def test_lookup_returns_playable_voicings(client):
    voicings = client.get("/lookup", params={"root": 4, "quality": "Major"}).json()["voicings"]
    assert [0, 2, 2, 1, 0, 0] in voicings


def test_detects_notes_played_one_at_a_time(client):
    response = detect(client, wav(plucked_notes([52, 56, 59])))
    assert response.status_code == 200
    body = response.json()
    assert body["chord"] == "EMajor"
    assert body["note_names"] == ["E", "G#", "B"]


def test_silence_is_not_a_chord(client):
    response = detect(client, wav(np.zeros(SAMPLE_RATE * 2)))
    assert response.status_code == 200
    assert response.json()["chord"] == "Unknown Chord Voicing"


def test_rejects_uploads_over_the_limit(client):
    response = detect(client, b"\0" * (app_module.MAX_BYTES + 1))
    assert response.status_code == 413


def test_only_decodes_the_first_minute_of_audio(tmp_path, monkeypatch):
    path = tmp_path / "long.flac"
    sf.write(path, np.zeros(SAMPLE_RATE * 120, dtype="int16"), SAMPLE_RATE)
    decoded = []
    monkeypatch.setattr(
        detect_chord.librosa.effects, "trim", lambda y: (decoded.append(len(y)), (y[:0], None))[1]
    )
    detect_chord.get_onset_times(str(path))
    assert decoded == [SAMPLE_RATE * detect_chord.MAX_SECONDS]


def test_empty_topic_sends_no_notification(client, monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("notification sent")

    monkeypatch.setattr(app_module.requests, "post", fail)
    app_module.notify_request("hello")
