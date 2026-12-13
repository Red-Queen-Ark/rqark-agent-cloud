import logging

from src.apps.chat.scope import room_key
from src.utils.redis import get_redis

logger = logging.getLogger(__name__)

_BUSY_PREFIX = 'chat:busy:'


def _session_id(key: str, user_id: str) -> str | None:
    prefix = f'{_BUSY_PREFIX}{user_id}:'
    if not key.startswith(prefix):
        return None
    session_id = key[len(prefix) :]
    return session_id or None


async def active_sessions(user_id: str) -> list[str]:
    redis = await get_redis()
    if redis is None:
        return []
    pattern = f'{_BUSY_PREFIX}{room_key(user_id, "*")}'
    found: set[str] = set()
    try:
        async for key in redis.scan_iter(match=pattern):
            session_id = _session_id(key, user_id)
            if session_id:
                found.add(session_id)
    except Exception as error:
        logger.warning('active scan failed user=%s error=%s', user_id, error)
        return []
    return sorted(found)
