import asyncio
import logging
from dataclasses import dataclass, field
from time import monotonic

from src.apps.chat.event import error_event
from src.apps.chat.helper import ChatHelper
from src.apps.chat.lock import ChatLock
from src.apps.chat.replay import clear, read
from src.apps.chat.room import broadcast_stop, has_clients, listen_control, publish
from src.apps.chat.scope import room_key
from src.config import CHAT_SHUTDOWN_TIMEOUT

logger = logging.getLogger(__name__)

_BUSY = 'this session already has a running chat, stop it before sending another'
_STOPPED = 'chat stopped'


@dataclass
class ChatCommand:
    content: str
    provider: str
    agent: str
    images: list[str] = field(default_factory=list)


@dataclass
class StopCommand:
    pass


@dataclass
class RetireCommand:
    pass


type Command = ChatCommand | StopCommand | RetireCommand


class SessionRunner:
    def __init__(self, session_id: str, token: str | None, user_id: str):
        self.session_id = session_id
        self.user_id = user_id
        self.room = room_key(user_id, session_id)
        self._helper = ChatHelper(session_id, token, user_id)
        self._commands: asyncio.Queue[Command] = asyncio.Queue()
        self._chat: asyncio.Task[None] | None = None
        self._worker = asyncio.create_task(self._run())
        self._control = asyncio.create_task(listen_control(self.room, self._cancel, self._adopt_token))
        logger.info('runner created room=%s', self.room)

    def submit(self, command: ChatCommand) -> None:
        self._commands.put_nowait(command)

    def stop(self) -> None:
        self._commands.put_nowait(StopCommand())

    def request_retire(self) -> None:
        self._commands.put_nowait(RetireCommand())

    async def update_token(self, token: str | None) -> None:
        await self._helper.update_token(token)

    async def _adopt_token(self, token: str) -> None:
        logger.info('runner adopts a fresh token room=%s', self.room)
        await self._helper.update_token(token)

    def _busy(self) -> bool:
        return self._chat is not None and not self._chat.done()

    def busy(self) -> bool:
        return self._busy()

    def _start_chat(self, command: ChatCommand, lock: ChatLock) -> None:
        self._chat = asyncio.create_task(self._chat_once(command, lock))
        self._chat.add_done_callback(lambda _: self.request_retire())

    async def _run(self) -> None:
        while True:
            command = await self._commands.get()
            if isinstance(command, RetireCommand):
                if not self._busy() and not has_clients(self.room):
                    await self._retire()
                    return
                logger.debug('retire deferred room=%s busy=%s', self.room, self._busy())
            elif isinstance(command, StopCommand):
                logger.info('stop command room=%s', self.room)
                await self._stop()
            elif self._busy():
                logger.warning('chat rejected busy room=%s', self.room)
                await publish(self.room, error_event(_BUSY))
            else:
                lock = ChatLock(self.room)
                if await lock.acquire():
                    self._start_chat(command, lock)
                else:
                    logger.warning('chat rejected locked room=%s', self.room)
                    await publish(self.room, error_event(_BUSY))

    async def _chat_once(self, command: ChatCommand, lock: ChatLock) -> None:
        frames = await read(self.room)
        await clear(self.room)
        started = monotonic()
        logger.info('chat started room=%s provider=%s agent=%s', self.room, command.provider, command.agent)
        try:
            await self._helper.chat(command.content, command.provider, command.agent, images=command.images, replay=frames)
        except asyncio.CancelledError:
            logger.warning('chat cancelled room=%s elapsed=%.1fs', self.room, monotonic() - started)
            raise
        except Exception as error:
            logger.exception('chat failed room=%s elapsed=%.1fs error=%s', self.room, monotonic() - started, error)
            await publish(self.room, error_event(str(error)))
        else:
            logger.info('chat finished room=%s elapsed=%.1fs', self.room, monotonic() - started)
        finally:
            if lock.lost:
                logger.error('chat ran without lock room=%s', self.room)
            await lock.release()
            if self._helper.persisted:
                await clear(self.room)
            else:
                logger.warning('chat not persisted, replay kept room=%s', self.room)

    async def _stop(self) -> None:
        await broadcast_stop(self.room)
        await self._cancel()

    async def _cancel(self) -> None:
        chat = self._chat
        if chat is None or chat.done():
            return
        logger.warning('cancelling running chat room=%s', self.room)
        self._chat = None
        chat.cancel()
        try:
            await chat
        except asyncio.CancelledError:
            pass
        except Exception as error:
            logger.error('cancelled chat raised room=%s error=%s', self.room, error)
        # The turn is the stored session's business once it is stored; a turn the
        # save could not write keeps its replay, because that is now its only copy.
        if self._helper.persisted:
            await clear(self.room)
        else:
            logger.warning('stopped turn not persisted, replay kept room=%s', self.room)
        await publish(self.room, error_event(_STOPPED))

    async def _retire(self) -> None:
        if _runners.get(self.room) is self:
            _runners.pop(self.room, None)
        self._control.cancel()
        try:
            await self._control
        except asyncio.CancelledError:
            pass
        await self._helper.close()
        logger.info('runner retired room=%s', self.room)


_runners: dict[str, SessionRunner] = {}


async def acquire_runner(session_id: str, token: str | None, user_id: str) -> SessionRunner:
    room = room_key(user_id, session_id)
    runner = _runners.get(room)
    if runner is None:
        runner = SessionRunner(session_id, token, user_id)
        _runners[room] = runner
        return runner
    await runner.update_token(token)
    return runner


def request_retire(session_id: str, user_id: str) -> None:
    runner = _runners.get(room_key(user_id, session_id))
    if runner is not None:
        runner.request_retire()


def is_busy(session_id: str, user_id: str) -> bool:
    runner = _runners.get(room_key(user_id, session_id))
    return runner is not None and runner.busy()


async def shutdown(timeout: float = CHAT_SHUTDOWN_TIMEOUT) -> None:
    """Stop every running turn before the process goes away.

    A deploy kills the worker under a running turn: the answer exists only as
    replay frames, the storage never saw it, and the next process inherits
    nothing. Stopping each runner is the same path a user's stop takes, so the
    turn reaches the session and the conversation resumes from it.
    """
    runners = list(_runners.values())
    if not runners:
        return
    logger.warning('stopping %d running sessions', len(runners))
    try:
        async with asyncio.timeout(timeout):
            await asyncio.gather(*(session_runner._stop() for session_runner in runners), return_exceptions=True)
    except TimeoutError:
        logger.error('gave up stopping running sessions after %.1fs', timeout)
