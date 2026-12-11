import struct

import numpy as np
import pytest
from fastapi.testclient import TestClient
from rqark_voice.errors import AsrBusyError, AsrTimeoutError, AudioUnsupportedError
from rqark_voice.stt import audio as audio_module
from rqark_voice.stt import transcriber as engine_module

from src.app import create_fastapi_app
from src.apps.asr import routes as routes_module
from src.middleware.auth import get_current_user

HEADERS = {'Authorization': 'Bearer test'}


def build_wav(values, rate=16000):
    payload = np.array(values, dtype='<i2').tobytes()
    fmt = struct.pack('<HHIIHH', 1, 1, rate, rate * 2, 2, 16)
    body = b'fmt ' + struct.pack('<I', len(fmt)) + fmt
    body += b'data' + struct.pack('<I', len(payload)) + payload
    return b'RIFF' + struct.pack('<I', 4 + len(body)) + b'WAVE' + body


class FakeEngine:
    name = 'fake'

    def __init__(self, gate=None):
        self.seen = []
        self.gate = gate

    def transcribe(self, audio):
        if self.gate is not None:
            self.gate.wait(timeout=2)
        self.seen.append(audio)
        return '你系边个'


@pytest.fixture
def fake_engine(monkeypatch):
    engine = FakeEngine()

    async def transcribe(audio):
        return engine_module.postprocess(engine.transcribe(audio), engine_module.make_converter())

    monkeypatch.setattr(engine_module, '_engine', engine)
    monkeypatch.setattr(engine_module, 'get_engine', lambda: engine)
    monkeypatch.setattr(engine_module, 'transcribe', transcribe)
    return engine


@pytest.fixture
def client():
    app = create_fastapi_app()
    app.dependency_overrides[get_current_user] = lambda: {'id': 'u1'}
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_transcribe_returns_cantonese_text(client, fake_engine):
    response = client.post('/api/asr', headers=HEADERS, files={'file': ('a.wav', build_wav([0] * 16000), 'audio/wav')})
    assert response.status_code == 200
    body = response.json()
    assert body['text'] == '你係邊個'
    assert body['duration_ms'] == 1000
    assert body['elapsed_ms'] >= 0


def test_transcribe_needs_authentication():
    app = create_fastapi_app()
    with TestClient(app) as test_client:
        response = test_client.post('/api/asr', files={'file': ('a.wav', build_wav([0] * 160), 'audio/wav')})
    assert response.status_code == 401
    assert response.json()['error']['code'] == 'UNAUTHORIZED'


def test_transcribe_rejects_empty_upload(client, fake_engine):
    response = client.post('/api/asr', headers=HEADERS, files={'file': ('a.wav', b'', 'audio/wav')})
    assert response.status_code == 400
    assert response.json()['error']['code'] == 'AUDIO_EMPTY'


def test_transcribe_rejects_oversized_upload(client, fake_engine, monkeypatch):
    monkeypatch.setattr(routes_module, 'ASR_MAX_BYTES', 32)
    response = client.post('/api/asr', headers=HEADERS, files={'file': ('a.wav', build_wav([0] * 1600), 'audio/wav')})
    assert response.status_code == 413
    assert response.json()['error']['code'] == 'AUDIO_TOO_LARGE'


def test_transcribe_rejects_unsupported_audio(client, fake_engine, monkeypatch):
    def unsupported(data):
        raise AudioUnsupportedError('ffmpeg is not installed, only wav uploads are accepted')

    monkeypatch.setattr(routes_module.audio_module, '_decode_ffmpeg', unsupported)
    response = client.post('/api/asr', headers=HEADERS, files={'file': ('a.webm', b'not audio at all', 'audio/webm')})
    assert response.status_code == 415
    assert response.json()['error']['code'] == 'UNSUPPORTED_AUDIO'


def test_transcribe_reports_a_full_queue(client, fake_engine, monkeypatch):
    async def busy(audio):
        raise AsrBusyError('the asr queue is full')

    monkeypatch.setattr(engine_module, 'transcribe', busy)
    response = client.post('/api/asr', headers=HEADERS, files={'file': ('a.wav', build_wav([0] * 160), 'audio/wav')})
    assert response.status_code == 429
    assert response.json()['error']['code'] == 'ASR_BUSY'


def test_transcribe_reports_a_timeout(client, fake_engine, monkeypatch):
    async def slow(audio):
        raise AsrTimeoutError('transcription took longer than 60s')

    monkeypatch.setattr(engine_module, 'transcribe', slow)
    response = client.post('/api/asr', headers=HEADERS, files={'file': ('a.wav', build_wav([0] * 160), 'audio/wav')})
    assert response.status_code == 504
    assert response.json()['error']['code'] == 'ASR_TIMEOUT'


def test_health_reports_the_engine_state(client, fake_engine):
    response = client.get('/api/asr/health')
    assert response.status_code == 200
    body = response.json()
    assert body['loaded'] is True
    assert body['engine'] == 'fake'
    assert body['opencc'] is True


def test_the_health_route_does_not_need_authentication(client):
    response = client.get('/api/asr/health')
    assert response.status_code == 200


def test_the_decoder_is_the_one_from_rqark_voice():
    assert routes_module.audio_module is audio_module
