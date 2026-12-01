"""API tests with Groq and gTTS mocked, so they run offline and for free."""
import os
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend import app as storyforge


class FakeGroq:
    def __init__(self):
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._chat))
        self.audio = SimpleNamespace(transcriptions=SimpleNamespace(create=self._transcribe))

    def _chat(self, **kwargs):
        msg = SimpleNamespace(content="  Once upon a time, a dragon learned to sing.  ")
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    def _transcribe(self, file, model):
        return SimpleNamespace(text=" dragon ")


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(storyforge, "groq_client", FakeGroq())
    monkeypatch.setattr(storyforge, "OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(storyforge, "narrate", lambda text, path: open(path, "wb").write(b"ID3"))
    return TestClient(storyforge.app)


def test_generate_story_returns_playable_audio(client):
    res = client.post("/generate_story", json={"keyword": "dragon", "length": "short"})
    assert res.status_code == 200
    body = res.json()
    assert body["story"] == "Once upon a time, a dragon learned to sing."
    audio = client.get(body["mp3_url"])
    assert audio.status_code == 200
    assert audio.headers["content-type"] == "audio/mpeg"


@pytest.mark.parametrize("payload", [{"keyword": ""}, {"keyword": "x" * 101}, {"keyword": "a", "length": "epic"}])
def test_generate_story_rejects_bad_input(client, payload):
    assert client.post("/generate_story", json=payload).status_code == 422


def test_transcribe_returns_text(client):
    res = client.post("/transcribe", files={"file": ("recording.webm", b"fake-audio", "audio/webm")})
    assert res.status_code == 200
    assert res.json() == {"text": "dragon"}


def test_transcribe_rejects_empty_upload(client):
    res = client.post("/transcribe", files={"file": ("recording.webm", b"", "audio/webm")})
    assert res.status_code == 400


def test_transcribe_reads_only_up_to_the_upload_limit(client, monkeypatch):
    from starlette.datastructures import UploadFile

    read_sizes = []
    original_read = UploadFile.read

    async def read_upload(upload, size=-1):
        read_sizes.append(size)
        return await original_read(upload, size)

    monkeypatch.setattr(UploadFile, "read", read_upload)
    monkeypatch.setattr(storyforge, "MAX_AUDIO_BYTES", 4)

    for payload, status in [(b"1234", 200), (b"12345678", 413)]:
        response = client.post(
            "/transcribe", files={"file": ("recording.webm", payload, "audio/webm")}
        )
        assert response.status_code == status

    assert read_sizes == [5, 5]


@pytest.mark.parametrize("name", ["..%2Fapp.py", "notes.txt", "abc.mp3"])
def test_audio_route_only_serves_generated_files(client, name):
    assert client.get(f"/audio/{name}").status_code == 404


def test_expired_audio_is_not_served_and_can_be_removed(client, tmp_path):
    expired = tmp_path / ("a" * 32 + ".mp3")
    fresh = tmp_path / ("b" * 32 + ".mp3")
    unrelated = tmp_path / "notes.txt"
    for path in (expired, fresh, unrelated):
        path.write_bytes(b"sample")
    old = time.time() - storyforge.AUDIO_TTL_SECONDS - 60
    for path in (expired, unrelated):
        os.utime(path, (old, old))

    assert client.get(f"/audio/{expired.name}").status_code == 404
    assert client.get(f"/audio/{fresh.name}").status_code == 200
    storyforge.remove_expired_audio()
    assert not expired.exists()
    assert fresh.exists()
    assert unrelated.exists()


def test_transcription_provider_errors_hide_internal_details(client, monkeypatch):
    def fail_transcription(**kwargs):
        raise RuntimeError("internal provider diagnostic")

    monkeypatch.setattr(
        storyforge.groq_client.audio.transcriptions, "create", fail_transcription
    )
    response = client.post(
        "/transcribe", files={"file": ("recording.webm", b"audio", "audio/webm")}
    )
    assert response.status_code == 502
    assert response.json() == {"detail": "Transcription failed"}


def test_failed_narration_does_not_leave_a_partial_file(monkeypatch, tmp_path):
    class FailingVoice:
        def __init__(self, **kwargs):
            pass

        def save(self, path):
            with open(path, "wb") as audio:
                audio.write(b"partial audio")
            raise RuntimeError("voice request failed")

    monkeypatch.setattr(storyforge, "gTTS", FailingVoice)
    monkeypatch.setattr(storyforge, "OUTPUT_DIR", str(tmp_path))
    with pytest.raises(RuntimeError):
        storyforge.narrate("story", str(tmp_path / ("a" * 32 + ".mp3")))
    assert list(tmp_path.iterdir()) == []


def test_missing_api_key_returns_503(monkeypatch):
    monkeypatch.setattr(storyforge, "groq_client", None)
    res = TestClient(storyforge.app).post("/generate_story", json={"keyword": "dragon"})
    assert res.status_code == 503


def test_frontend_and_health(client):
    assert client.get("/").status_code == 200
    assert client.get("/health").json()["status"] == "ok"
