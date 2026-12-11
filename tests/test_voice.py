import asyncio
from types import SimpleNamespace

import numpy as np
import pytest
from rqark_voice import vad, wake
from rqark_voice.errors import AsrBusyError, AsrTimeoutError
from starlette.websockets import WebSocketDisconnect

from src.apps.voice import service as service_module
from src.apps.voice.registry import Registry, registry


class FakeConn:
    def __init__(self, actions, token: str | None = 't'):
        self.query_params = {} if token is None else {'token': token}
        self.state = SimpleNamespace()
        self.actions = list(actions)
        self.sent = []
        self.close_code = None

    async def accept(self):
        return None

    async def close(self, code=1000):
        self.close_code = code

    async def send_json(self, data):
        self.sent.append(data)

    async def receive(self):
        if not self.actions:
            return {'type': 'websocket.disconnect'}
        action = self.actions.pop(0)
        if isinstance(action, Exception):
            raise action
        if isinstance(action, bytes):
            return {'type': 'websocket.receive', 'bytes': action}
        if isinstance(action, str):
            return {'type': 'websocket.receive', 'text': action}
        return action


def pcm(samples: int) -> bytes:
    return b'\x00\x40' * samples


class FakeWakeModel:
    def __init__(self, scores, name='wednesday'):
        self.scores = list(scores)
        self.name = name

    def predict(self, frame, frame_size=None):
        return {self.name: self.scores.pop(0) if self.scores else 0.0}

    def reset(self):
        return None


class FakeVadModel:
    def __init__(self, voiced_frames):
        self.voiced_frames = voiced_frames
        self.frames = 0

    def predict(self, frame, frame_size=480):
        self.frames += 1
        return np.array([1.0 if self.frames <= self.voiced_frames else 0.0], dtype=np.float32)

    def reset_states(self):
        return None


def fake_segmenter(voiced_frames, silence_ms=90, min_ms=30):
    return vad.Segmenter(threshold=0.5, silence_ms=silence_ms, lead_ms=90, min_ms=min_ms, load=lambda: FakeVadModel(voiced_frames))


def make_env(monkeypatch, user: dict | None = {'id': 'u1'}, segmenter=None, detector=None, transcript='你好'):
    async def authenticate(token):
        return None if token is None else user

    async def transcribe(samples):
        return transcript

    async def build_detector():
        return detector, None

    async def build_segmenter():
        return segmenter, None

    monkeypatch.setattr(service_module, 'authenticate', authenticate)
    monkeypatch.setattr(service_module, '_build_detector', build_detector)
    monkeypatch.setattr(service_module, '_build_segmenter', build_segmenter)
    monkeypatch.setattr(service_module.asr_engine, 'transcribe', transcribe)


async def run(actions, token='t'):
    conn = FakeConn(actions, token)
    await service_module.voice_websocket(conn)
    return conn


def run_sync(actions, token='t'):
    return asyncio.run(run(actions, token))


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    registry._sockets.clear()
    registry._slots.clear()
    monkeypatch.setattr(registry, 'use_redis', False)
    make_env(monkeypatch)


async def test_ready_frame_describes_the_wire_format():
    conn = await run([])

    assert conn.sent[0]['type'] == 'ready'
    assert conn.sent[0]['sample_rate'] == 16000
    assert conn.sent[0]['format'] == 'pcm_s16le'
    assert conn.sent[0]['channels'] == 1
    assert conn.sent[0]['wake_word'] is False
    assert conn.sent[0]['vad'] is False


async def test_a_voiced_utterance_comes_back_as_a_final_event(monkeypatch):
    make_env(monkeypatch, segmenter=fake_segmenter(voiced_frames=3, silence_ms=60, min_ms=30))
    conn = await run([pcm(vad.FRAME_SIZE * 6)])

    assert conn.sent[0]['vad'] is True
    assert conn.sent[1]['type'] == 'final'
    assert conn.sent[1]['text'] == '你好'
    assert conn.sent[1]['truncated'] is False


def test_the_ready_frame_lists_the_models(monkeypatch):
    detector = wake.Detector(paths=['wednesday.onnx', 'diana.onnx'], threshold=0.5, load=lambda paths: FakeWakeModel([], name='wednesday'))
    make_env(monkeypatch, detector=detector, segmenter=fake_segmenter(voiced_frames=0))

    conn = run_sync([])

    assert conn.sent[0]['wake_models'] == ['wednesday', 'diana']


async def test_a_wake_word_resets_the_utterance(monkeypatch):
    detector = wake.Detector(paths=['wednesday.onnx'], threshold=0.5, load=lambda paths: FakeWakeModel([0.9]))
    make_env(monkeypatch, detector=detector, segmenter=fake_segmenter(voiced_frames=0))
    conn = await run(['{"type":"mode","value":"wake"}', pcm(wake.FRAME_SIZE)])

    assert conn.sent[0]['wake_word'] is True
    assert conn.sent[1] == {'type': 'wake', 'score': 0.9, 'name': 'wednesday'}


async def test_speech_before_the_wake_word_never_reaches_the_transcriber(monkeypatch):
    detector = wake.Detector(paths=['wednesday.onnx'], threshold=0.5, load=lambda paths: FakeWakeModel([0.1] * 10))
    make_env(monkeypatch, detector=detector, segmenter=fake_segmenter(voiced_frames=3, silence_ms=60, min_ms=30))
    conn = await run(['{"type":"mode","value":"wake"}', pcm(vad.FRAME_SIZE * 6)])

    assert conn.sent[1:] == []


async def test_the_rest_of_the_chunk_after_the_wake_word_still_runs(monkeypatch):
    detector = wake.Detector(paths=['wednesday.onnx'], threshold=0.5, load=lambda paths: FakeWakeModel([0.9]))
    make_env(monkeypatch, detector=detector, segmenter=fake_segmenter(voiced_frames=3, silence_ms=60, min_ms=30))
    chunk = wake.FRAME_SIZE + int(0.5 * 16000) + vad.FRAME_SIZE * 6
    conn = await run(['{"type":"mode","value":"wake"}', pcm(chunk)])

    assert conn.sent[1] == {'type': 'wake', 'score': 0.9, 'name': 'wednesday'}
    assert conn.sent[2]['type'] == 'final'


async def test_a_wake_word_nobody_followed_up_puts_the_socket_back_to_armed(monkeypatch):
    monkeypatch.setattr(service_module, 'VOICE_WAKE_WINDOW', 0.0)
    detector = wake.Detector(paths=['wednesday.onnx'], threshold=0.5, load=lambda paths: FakeWakeModel([0.9] + [0.0] * 10))
    make_env(monkeypatch, detector=detector, segmenter=fake_segmenter(voiced_frames=0))
    conn = await run(['{"type":"mode","value":"wake"}', pcm(wake.FRAME_SIZE), pcm(wake.FRAME_SIZE)])

    assert [frame.get('error', {}).get('code') for frame in conn.sent] == [None, None, 'VOICE_WAKE_TIMEOUT']


async def test_stop_without_speech_reports_an_empty_utterance(monkeypatch):
    make_env(monkeypatch, segmenter=fake_segmenter(voiced_frames=0))
    conn = await run(['{"type":"stop"}'])

    assert conn.sent[1]['error']['code'] == 'AUDIO_EMPTY'


async def test_stop_transcribes_what_is_buffered(monkeypatch):
    make_env(monkeypatch, segmenter=fake_segmenter(voiced_frames=3, silence_ms=1000, min_ms=30))
    conn = await run([pcm(vad.FRAME_SIZE * 3), '{"type":"stop"}'])

    assert conn.sent[-1]['type'] == 'final'
    assert conn.sent[-1]['text'] == '你好'


async def test_a_transcription_failure_keeps_the_socket_open(monkeypatch):
    make_env(monkeypatch, segmenter=fake_segmenter(voiced_frames=3, silence_ms=1000, min_ms=30))

    async def timeout(samples):
        raise AsrTimeoutError('too slow')

    monkeypatch.setattr(service_module.asr_engine, 'transcribe', timeout)
    conn = await run([pcm(vad.FRAME_SIZE * 3), '{"type":"stop"}', '{"type":"start"}'])

    assert conn.sent[-2]['error']['code'] == 'ASR_TIMEOUT'
    assert conn.sent[-1] == {'type': 'started'}
    assert conn.close_code is None


async def test_a_busy_transcriber_is_waited_out_instead_of_failing(monkeypatch):
    make_env(monkeypatch, segmenter=fake_segmenter(voiced_frames=3, silence_ms=1000, min_ms=30))
    monkeypatch.setattr(service_module, 'ASR_BUSY_DELAY', 0)
    calls = []

    async def busy_once(samples):
        calls.append(samples)
        if len(calls) == 1:
            raise AsrBusyError('the asr queue is full')
        return '你好'

    monkeypatch.setattr(service_module.asr_engine, 'transcribe', busy_once)
    conn = await run([pcm(vad.FRAME_SIZE * 3), '{"type":"stop"}'])

    assert conn.sent[-1]['type'] == 'final'
    assert len(calls) == 2


async def test_cancel_drops_the_audio(monkeypatch):
    make_env(monkeypatch, segmenter=fake_segmenter(voiced_frames=3, silence_ms=1000, min_ms=30))
    conn = await run([pcm(vad.FRAME_SIZE * 3), '{"type":"cancel"}', '{"type":"stop"}'])

    assert conn.sent[-1]['error']['code'] == 'AUDIO_EMPTY'


async def test_bad_json_is_reported_and_the_socket_stays_open():
    conn = await run(['not json', '{"type":"start"}'])

    assert conn.sent[1]['error']['code'] == 'BAD_FRAME'
    assert conn.sent[2] == {'type': 'started'}
    assert conn.close_code is None


async def test_unknown_frame_type_is_reported():
    conn = await run(['{"type":"heard-you"}'])

    assert conn.sent[1]['error']['code'] == 'BAD_FRAME'


@pytest.mark.parametrize('frame', ['[]', 'null', '5', '"start"'])
async def test_a_json_frame_that_is_not_an_object_is_reported(frame):
    conn = await run([frame, '{"type":"start"}'])

    assert conn.sent[1]['error']['code'] == 'BAD_FRAME'
    assert conn.sent[2] == {'type': 'started'}
    assert conn.close_code is None


async def test_start_also_accepts_kind():
    conn = await run(['{"kind":"start"}'])

    assert conn.sent[1] == {'type': 'started'}


async def test_missing_token_closes_4401():
    conn = await run([], token=None)

    assert conn.close_code == 4401
    assert conn.sent == []


async def test_a_user_without_id_closes_4401(monkeypatch):
    make_env(monkeypatch, user={'email': 'a@b.c'})
    conn = await run([])

    assert conn.close_code == 4401


async def test_disconnect_ends_the_loop_quietly():
    conn = await run([WebSocketDisconnect()])

    assert conn.close_code is None


async def test_a_second_connection_for_one_user_is_closed_4429():
    registry._sockets['u1'] = {'other'}

    conn = await run([])

    assert conn.sent[0]['error']['code'] == 'VOICE_BUSY'
    assert conn.close_code == 4429


async def test_the_socket_is_released_on_disconnect():
    await run([WebSocketDisconnect()])

    assert registry.total == 0


async def test_an_idle_socket_is_closed(monkeypatch):
    monkeypatch.setattr(service_module, 'VOICE_IDLE_TIMEOUT', 0.01)

    class SlowConn(FakeConn):
        async def receive(self):
            await asyncio.sleep(0.2)
            return {'type': 'websocket.disconnect'}

    conn = SlowConn([], 't')
    await service_module.voice_websocket(conn)

    assert conn.sent[-1]['error']['code'] == 'VOICE_IDLE'
    assert conn.close_code == 4408


async def test_a_broken_wake_model_is_reported_and_the_socket_stays_up(monkeypatch):
    async def broken():
        return None, 'cannot load wake word model /tmp/x.onnx'

    monkeypatch.setattr(service_module, '_build_detector', broken)
    conn = await run([])

    assert conn.sent[0]['type'] == 'ready'
    assert conn.sent[1]['error']['code'] == 'WAKE_UNAVAILABLE'
    assert conn.close_code is None


async def test_an_oversized_frame_is_refused(monkeypatch):
    monkeypatch.setattr(service_module, 'VOICE_MAX_FRAME_BYTES', 16)
    conn = await run([pcm(64), '{"type":"start"}'])

    assert conn.sent[1]['error']['code'] == 'FRAME_TOO_LARGE'
    assert conn.sent[2] == {'type': 'started'}


async def test_the_byte_budget_closes_the_socket(monkeypatch):
    monkeypatch.setattr(service_module, 'VOICE_MAX_BYTES', 8)
    conn = await run([pcm(64)])

    assert conn.sent[1]['error']['code'] == 'AUDIO_TOO_LARGE'
    assert conn.close_code == 1009


async def test_an_unexpected_transcription_error_keeps_the_socket_open(monkeypatch):
    make_env(monkeypatch, segmenter=fake_segmenter(voiced_frames=3, silence_ms=1000, min_ms=30))

    async def crash(samples):
        raise RuntimeError('ctranslate2 exploded')

    monkeypatch.setattr(service_module.asr_engine, 'transcribe', crash)
    conn = await run([pcm(vad.FRAME_SIZE * 3), '{"type":"stop"}', '{"type":"start"}'])

    assert conn.sent[-2]['error']['code'] == 'ASR_ERROR'
    assert conn.sent[-1] == {'type': 'started'}
    assert conn.close_code is None


class CyclicVadModel:
    def __init__(self, period=9):
        self.period = period
        self.frames = 0

    def predict(self, frame, frame_size=480):
        self.frames += 1
        return np.array([1.0 if self.frames % self.period < 3 else 0.0], dtype=np.float32)

    def reset_states(self):
        return None


async def test_the_byte_budget_is_refilled_for_every_utterance(monkeypatch):
    monkeypatch.setattr(service_module, 'VOICE_MAX_BYTES', 10000)
    segmenter = vad.Segmenter(threshold=0.5, silence_ms=60, lead_ms=90, min_ms=30, load=CyclicVadModel)
    make_env(monkeypatch, detector=None, segmenter=segmenter)
    chunks = [pcm(600) for _ in range(30)]

    conn = await run(chunks)

    assert conn.close_code is None
    assert [frame['type'] for frame in conn.sent].count('final') > 1


async def test_a_single_utterance_over_the_budget_closes_the_socket(monkeypatch):
    monkeypatch.setattr(service_module, 'VOICE_MAX_BYTES', 4000)
    make_env(monkeypatch, segmenter=fake_segmenter(voiced_frames=100_000, silence_ms=1000, min_ms=30))
    conn = await run([pcm(vad.FRAME_SIZE * 6)])

    assert conn.sent[-1]['error']['code'] == 'AUDIO_TOO_LARGE'
    assert conn.close_code == 1009


def test_the_registry_refuses_a_second_socket_for_the_same_user():
    local = Registry(max_connections=4, max_per_user=1, use_redis=False)
    local.add('u1', object())

    assert local.reason_to_refuse('u1') is not None
    assert local.reason_to_refuse('u2') is None


def test_the_registry_refuses_past_the_connection_cap():
    local = Registry(max_connections=1, max_per_user=1, use_redis=False)
    local.add('u1', object())

    assert local.reason_to_refuse('u2') is not None


def test_the_registry_forgets_a_user_once_the_last_socket_leaves():
    local = Registry(max_connections=4, max_per_user=1, use_redis=False)
    socket = object()
    local.add('u1', socket)
    local.remove('u1', socket)

    assert local.total == 0
    assert local.state()['users'] == 0


async def test_a_released_lease_frees_the_slot_for_another_worker(monkeypatch, fake_redis):
    async def fake():
        return fake_redis

    from src.apps.voice import registry as registry_module

    monkeypatch.setattr(registry_module, 'get_redis', fake)
    first = Registry(max_connections=1, max_per_user=1, use_redis=True)
    second = Registry(max_connections=1, max_per_user=1, use_redis=True)

    assert await first.acquire('u1', 'a') is None
    assert await second.acquire('u2', 'b') is not None
    await first.release('u1', 'a')

    assert await second.acquire('u2', 'b') is None


async def test_two_workers_share_the_per_user_cap(monkeypatch, fake_redis):
    async def fake():
        return fake_redis

    from src.apps.voice import registry as registry_module

    monkeypatch.setattr(registry_module, 'get_redis', fake)
    first = Registry(max_connections=4, max_per_user=1, use_redis=True)
    second = Registry(max_connections=4, max_per_user=1, use_redis=True)

    assert await first.acquire('u1', 'a') is None
    assert await second.acquire('u1', 'b') == 'this account already has a voice connection'


async def test_a_broken_redis_degrades_instead_of_refusing(monkeypatch):
    async def boom():
        raise ConnectionError('redis is down')

    from src.apps.voice import registry as registry_module

    monkeypatch.setattr(registry_module, 'get_redis', boom)
    local = Registry(max_connections=4, max_per_user=1, use_redis=True)

    assert await local.acquire('u1', 'a') is None
