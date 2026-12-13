from src.apps.chat import active as active_module
from src.apps.chat.active import active_sessions


async def test_reports_the_running_sessions(fake_redis, monkeypatch):
    monkeypatch.setattr(active_module, 'get_redis', lambda: _returns(fake_redis))
    fake_redis.store['chat:busy:u1:s1'] = 'owner'
    fake_redis.store['chat:busy:u1:s2'] = 'owner'

    assert await active_sessions('u1') == ['s1', 's2']


async def test_leaves_out_another_users_session(fake_redis, monkeypatch):
    monkeypatch.setattr(active_module, 'get_redis', lambda: _returns(fake_redis))
    fake_redis.store['chat:busy:u1:s1'] = 'owner'
    fake_redis.store['chat:busy:u2:s1'] = 'owner'

    assert await active_sessions('u1') == ['s1']


async def test_reports_nothing_when_redis_is_unavailable(monkeypatch):
    async def no_redis():
        return None

    monkeypatch.setattr(active_module, 'get_redis', no_redis)
    assert await active_sessions('u1') == []


async def test_reports_nothing_when_the_scan_fails(fake_redis, monkeypatch):
    async def boom(match=None):
        raise ConnectionError('scan boom')
        yield

    monkeypatch.setattr(active_module, 'get_redis', lambda: _returns(fake_redis))
    monkeypatch.setattr(fake_redis, 'scan_iter', boom)
    assert await active_sessions('u1') == []


def _returns(value):
    async def inner():
        return value

    return inner()
