import os

from rqark_sandbox.config import DEFAULT_IMAGE as DEFAULT_IMAGE
from rqark_sandbox.config import DEFAULT_IMAGE_DIGEST as DEFAULT_IMAGE_DIGEST
from rqark_sandbox.config import WORKSPACE_MAX_BYTES as WORKSPACE_MAX_BYTES
from rqark_sandbox.config import WORKSPACE_SHELL_MAX_BYTES as WORKSPACE_SHELL_MAX_BYTES
from rqark_sandbox.config import image_ref as image_ref


def _bool_env(name: str, default: str) -> bool:
    return os.getenv(name, default).strip().lower() == 'true'


def _int_env(name: str, default: str) -> int:
    return int(os.getenv(name, default))


def _float_env(name: str, default: str) -> float:
    return float(os.getenv(name, default))


# App
API_PREFIX = os.getenv('API_PREFIX', '/api')
DOCS_URL = os.getenv('DOCS_URL', '/api/docs')
REDOC_URL = os.getenv('REDOC_URL', '/api/redoc')
OPENAPI_URL = os.getenv('OPENAPI_URL', '/api/openapi.json')

# CORS
CORS_ORIGINS = os.getenv('CORS_ORIGINS', '*').split(',')
CORS_ALLOW_CREDENTIALS = _bool_env('CORS_ALLOW_CREDENTIALS', 'true')

# Redis
REDIS_SERVER = os.getenv('REDIS_SERVER', 'localhost')
REDIS_PORT = os.getenv('REDIS_PORT', '6379')
REDIS_URL = os.getenv('REDIS_URL') or f'redis://{REDIS_SERVER}:{REDIS_PORT}/0'

# Data cloud
DATA_CLOUD_URL = os.getenv('DATA_CLOUD_URL', 'http://localhost:7302')
DATA_CLOUD_TIMEOUT = _float_env('DATA_CLOUD_TIMEOUT', '30')
INTERNAL_TOKEN = os.getenv('INTERNAL_TOKEN', '')

# Chat
CHAT_IDLE_TIMEOUT = _float_env('CHAT_IDLE_TIMEOUT', '900')
CHAT_IDLE_CHECK = _float_env('CHAT_IDLE_CHECK', '5')
# How many provider failures in a row, with no content between them, end a turn.
# A single provider that keeps refusing answers once a second, so the idle
# timeout above would take 15 minutes to report something the user could see in
# seconds. Content progress resets the streak, so a flaky model that recovers is
# not cut off.
CHAT_RETRY_LIMIT = _int_env('CHAT_RETRY_LIMIT', '5')
CHAT_SHUTDOWN_TIMEOUT = _float_env('CHAT_SHUTDOWN_TIMEOUT', '30')

# Images
IMAGE_MAX_BYTES = _int_env('IMAGE_MAX_BYTES', str(5 * 1024 * 1024))
IMAGE_MAX_PER_MESSAGE = _int_env('IMAGE_MAX_PER_MESSAGE', '4')

# Voice
SPEECH_ENABLED = _bool_env('SPEECH_ENABLED', 'false')

# Sandbox
SANDBOX_ENABLED = _bool_env('SANDBOX_ENABLED', 'true')
SANDBOX_IMAGE = os.getenv('SANDBOX_IMAGE', DEFAULT_IMAGE)
SANDBOX_IMAGE_DIGEST = os.getenv('SANDBOX_IMAGE_DIGEST', DEFAULT_IMAGE_DIGEST)
SANDBOX_IMAGE_REF = image_ref(SANDBOX_IMAGE, SANDBOX_IMAGE_DIGEST)
WORKSPACE_START_TIMEOUT = _float_env('WORKSPACE_START_TIMEOUT', '30')
WORKTREE_SESSIONS = _bool_env('WORKTREE_SESSIONS', 'true')
