from uuid import UUID, uuid4
from typing import Self, overload, Literal, NamedTuple
from logging import getLogger
from asyncio import create_task, sleep
from datetime import datetime, timedelta
from contextlib import asynccontextmanager
from collections.abc import Iterable, Callable, Awaitable

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud import get_user, get_session, create_session, update_session, delete_session
from app.utils import settings, get_utc_now
from app.schemas import User


__all__ = ('Session', 'SessionItem')
logger = getLogger(__name__)


class Cache[K, V]:
    """Inheriting-only cache class
    Note: Must be inherited at the first place! (__new__ must be called)"""
    type _CacheCleanerFunc = Callable[[type[Self]], Awaitable]
    _cache: dict[K, V]
    _cache_timestamps: dict[K, datetime]
    _cache_expire_sec: int
    _cache_cleaner_before_funcs: tuple[_CacheCleanerFunc, ...]
    _cache_cleaner_after_funcs: tuple[_CacheCleanerFunc, ...]
    _cache_access_methods: tuple  # temporary method that exists only when cache is not inited
    _cache_cleaner_min_interval: int = 60

    def __new__(cls, *args, **kwargs):
        """Set class-level cache dicts at the first new class instance and prepare for init"""
        if cls == Cache:
            logger.error(msg := f'Cannot create {Cache.__name__} instance directly,'
                                f' use as first class at inheritance')
            raise NotImplementedError(msg)
        try:
            cls._cache
        except AttributeError:
            cls._cache = {}
            cls._cache_timestamps = {}
            cls._cache_block()
        return super().__new__(cls, *args, **kwargs)

    @classmethod
    def _cache_init_exception(cls, *args, **kwargs):
        """Placeholder exception when cache is not inited"""
        logger.error(msg := f'{cls.__name__}.cache_init() async context manager must be used'
                            f' before any cache operations, provided {args=!r}, {kwargs=!r}')
        raise AssertionError(msg)

    @classmethod
    def _cache_unblock(cls, expire_sec: int | None = None,
                       cleaner_before_funcs: Iterable[_CacheCleanerFunc] = (),
                       cleaner_after_funcs: Iterable[_CacheCleanerFunc] = ()):
        """Unblock cache access methods and fill cache expire time"""
        logger.debug(f'{cls.__name__} unblock cache access methods')
        if expire_sec is None:
            try:
                cls._cache_expire_sec
            except AttributeError:
                logger.error(msg := f'{cls.__name__}.cache_init(expire_sec=) must be provided')
                raise ValueError(msg)
        else:
            cls._cache_expire_sec = expire_sec

        cls._cache_cleaner_before_funcs = tuple(cleaner_before_funcs)
        cls._cache_cleaner_after_funcs = tuple(cleaner_after_funcs)
        cls._cache_get, cls._cache_set, cls._cache_del = cls._cache_access_methods
        del cls._cache_access_methods

    @classmethod
    def _cache_block(cls):
        """Block cache access methods until initialization"""
        logger.debug(f'{cls.__name__} block cache access methods')
        cls._cache_access_methods = (cls._cache_get, cls._cache_set, cls._cache_del)
        cls._cache_get = cls._cache_set = cls._cache_del = cls._cache_init_exception

    @classmethod
    @asynccontextmanager
    async def cache_init(cls, _=None, /, expire_sec: int | None = None,
                         cleaner_before_funcs: Iterable[_CacheCleanerFunc] = (),
                         cleaner_after_funcs: Iterable[_CacheCleanerFunc] = ()):
        """Initialize an async running task. Should be used as FastAPI(lifetime=) argument"""
        logger.debug(f'{cls.__name__}.cache_init()')
        cls._cache_unblock(expire_sec, cleaner_before_funcs, cleaner_after_funcs)

        cache_cleaner = create_task(cls._cache_cleaner())
        yield
        cache_cleaner.cancel()

        cls._cache_block()
        cls._cache.clear()
        cls._cache_timestamps.clear()

    @classmethod
    @overload
    def _cache_get(cls, key: K, default: V | None = None, *, with_timestamp: Literal[False] = False
                   ) -> V | None: ...
    @classmethod
    @overload
    def _cache_get(cls, key: K, default: V | None = None, *, with_timestamp: Literal[True] = False
                   ) -> tuple[V, datetime] | tuple[None, None]: ...
    @classmethod
    def _cache_get(cls, key: K, default: V | None = None, *, with_timestamp: bool = False):
        """Get value from cache and recreate timestamp at each cache hit"""
        timestamp = None
        if (value := cls._cache.get(key, default)) is not None and value != default:
            cls._cache_timestamps.pop(key, None)
            cls._cache_timestamps[key] = timestamp = get_utc_now()
            logger.debug(f'{cls.__name__} cache get exists {key!r}')
        else:
            logger.debug(f'{cls.__name__} cache get missed {key!r}')
        return (value, timestamp) if with_timestamp else value

    @classmethod
    def _cache_set(cls, key: K, value: V, timestamp: datetime | None = None) -> datetime:
        """Set value to cache with timestamp provided, generate new if not provided"""
        logger.debug(f'{cls.__name__} cache set {key!r} with {value!r}')
        cls._cache[key] = value
        cls._cache_timestamps[key] = timestamp or (timestamp := get_utc_now())
        return timestamp

    @classmethod
    def _cache_del(cls, key: K):
        """Delete value from cache with timestamp"""
        logger.debug(f'{cls.__name__} cache deleting {key!r}')
        if cls._cache.pop(key, None) is None:
            logger.error(f'{cls!r} {key!r} is not found in cache')
        if cls._cache_timestamps.pop(key, None) is None:
            logger.error(f'{cls!r} {key!r} cache timestamp lost!')

    @classmethod
    async def _cache_cleaner(cls):
        """Cache cleaner coroutine runs in the background as an asyncio task after cache_init()"""
        _task = f'{cls.__name__} cache cleaner'
        expire_sec = cls._cache_expire_sec
        ts = cls._cache_timestamps
        expire_td = timedelta(seconds=expire_sec)
        while True:
            logger.debug(f'{_task} started')
            next_check = expire_sec

            try:
                [await func(cls) for func in cls._cache_cleaner_before_funcs]

                while ts:
                    if (left := (ts[key := next(iter(ts))] + expire_td - get_utc_now())).days < 0:
                        cls._cache_del(key)
                        continue
                    if (left := left.seconds + 1) < next_check:  # milliseconds compensation
                        next_check = left
                    break

                [await func(cls) for func in cls._cache_cleaner_after_funcs]
            except Exception as exc:
                logger.exception(f'{_task} exception occurred: {exc!r}')

            # Add minimal interval for next check
            if next_check < (min_interval := cls._cache_cleaner_min_interval):
                next_check = min_interval

            logger.debug(f'{_task} sleep for {next_check}s')
            await sleep(next_check)


class UserAgent(Cache[Self, dict], str):
    """User agents with caching parsed items for fast similarity check"""
    items: dict  # Always not exist - for lazy getting from cache (to recreate timestamp)
    _cache_expire_sec: int = settings.USER_AGENT_CACHE_EXPIRE_MINUTES * 60
    _similar_error: str = 'Common {}/{} {} - less than required ({:.2} < {:.2})'

    def __getattr__(self, attr):
        """Lazy get items from cache (to recreate timestamp), parse with caching if missed"""
        if attr != 'items':
            return super().__getattr__(attr)  # noqa pycharm doesn't know about link with __getattribute__

        # Get items from cache (to recreate timestamp)
        if items := self._cache_get(self, {}):
            return items

        # Parse items with caching
        logger.debug(f'Parsing started: {self!r}')
        left: str = self
        while left := left.strip():
            item, *left = left.split(maxsplit=1)
            left = left[0] if left else ''
            key, *value = item.strip().split('/', maxsplit=1)
            items[key] = value[0] if value else ''
            if left.startswith('('):
                if (end := left.find(')')) < 0:
                    logger.warning(f'Parsing terminated - comment is not closed: {self!r}')
                    left = ''
                for item in left[1:end].split(';'):
                    item = item.strip()
                    for sep in '/: ':
                        if item.count(sep) == 1:
                            key, value = item.strip().split(sep, maxsplit=1)
                            items[key] = value
                            break
                    else:
                        items[item.strip()] = ''
                left = left[end + 1:]
        logger.debug(f'Parsing finished: {self!r}')
        self._cache_set(self, items)
        return items

    def similar(self, other: str, keys: float = 0.9, values: float = 0.8) -> Self | None:
        """Check the similarity by equal keys and values percentages (0.0 <= x <= 1.0)"""
        total = max(len(items := self.items), len(compared := (other := UserAgent(other)).items))
        if (kl := len(common := set(items) & set(compared))) / total >= keys:
            if (vl := len([k for k in common if items[k] == compared[k]])) / total >= values:
                return other
            else:
                error = self._similar_error.format(vl, total, 'values', vl / total, values)
        else:
            error = self._similar_error.format(kl, total, 'keys', kl / total, keys)
        logger.info('UserAgents is not similar:\n'
                    f'\tExpected: {self}\n'
                    f'\tProvided: {other}\n'
                    f'\tError: {error}')
        return None


class SessionItem(NamedTuple):
    user: User | None
    user_agent: UserAgent
    dark_theme: bool


_default_item = SessionItem(None, UserAgent(''), False)


class Session(Cache[UUID, SessionItem]):
    """User session management with cache"""
    _expire_ts: timedelta = timedelta(minutes=settings.SESSION_EXPIRE_MINUTES)
    _cache_expire_sec: int = settings.SESSION_CACHE_EXPIRE_MINUTES * 60

    def __new__(cls, *args, **kwargs):
        if hasattr(cls, '_cache'):
            logger.error(msg := f'Instances of {cls.__name__} is prohibited, use it directly')
            raise AssertionError(msg)
        super().__new__(cls, *args, **kwargs)
        # UserAgent is inited by _default_item

    @classmethod
    @asynccontextmanager
    async def init(cls, _=None, **kwargs):
        async with cls.cache_init(**kwargs), UserAgent.cache_init():
            yield

    @classmethod
    def _new_uuid(cls) -> UUID:
        while (uuid := uuid4()) in cls._cache:
            pass
        return uuid

    @classmethod
    def add_cache(cls, user_agent: str, dark_theme: bool = False) -> tuple[UUID, SessionItem]:
        """Add session to cache only - no user exists yet, but session needed for theme settings"""
        cls._cache_set(uuid := cls._new_uuid(),
                       item := SessionItem(None, UserAgent(user_agent), dark_theme))
        return uuid, item

    @classmethod
    async def _add(cls, db: AsyncSession, user: User, uuid: UUID, item: SessionItem
                   ) -> tuple[UUID, SessionItem]:
        """Add with checking uuid in db (uuid4() is random, not unique)"""
        item = item._replace(user=user, dark_theme=user.dark_theme)

        uuids = []
        while len(uuids) < 3:
            try:
                session = await create_session(db, uuid, user.username, item.user_agent,
                                               item.dark_theme)
                break
            except IntegrityError as exc:
                logger.warning(f'Seems {uuid=} exists in db at creating session\n\t{exc!r}')
                uuids.append(uuid)
                uuid = cls._new_uuid()
        if uuids:
            cls._cache_del(uuids[0])
            if len(uuids) >= 3:
                logger.error(msg := f'Cannot create session for {user.username}, tried {uuids=}')
                raise RuntimeError(msg)

        cls._cache_set(uuid, item, session.updated_at)  # noqa pycharm linter bug
        return uuid, item

    @classmethod
    async def add_db(cls, db: AsyncSession, user: User, uuid: UUID,
                     item: SessionItem | None = None) -> tuple[UUID, SessionItem]:
        """Add session to db only, update exists in cache"""
        if item is None and (item := cls._cache_get(uuid)) is None:
            logger.error(msg := f'Session {uuid} is not found in cache, but uuid exists!')
            raise RuntimeError(msg)
        return await cls._add(db, user, uuid, item)

    @classmethod
    async def add(cls, db: AsyncSession, user: User, user_agent: str, dark_theme: bool = False
                  ) -> tuple[UUID, SessionItem]:
        """Add session user to db with caching"""
        return await cls._add(db, user, *cls.add_cache(user_agent, dark_theme))

    @classmethod
    async def get(cls, db: AsyncSession, uuid: UUID, user_agent: str) -> SessionItem | None:
        """Get SessionItem from cache (recreating timestamp at each hit) or from db with caching
        If user exists - return SessionItem only if user-agent check passed"""
        if not uuid:
            logger.warning(f'{cls.__name__}.get({uuid=!r}) provided, must be valid uuid!')
            return None

        # Get stored details from cache or from db session, return session if cached without a user
        session_db = None
        item, timestamp = cls._cache_get(uuid, _default_item, with_timestamp=True)
        if item != _default_item:
            if item.user is None:
                return item
            current_user_agent = item.user_agent
        elif session_db := await get_session(db, uuid):  # todo: find second repeated read from db starting from this first
            current_user_agent = UserAgent(session_db.user_agent)  # noqa pycharm sqlalchemy Mapped linter bug
        else:
            logger.info(f'Session {uuid} is not found in cache and in db')
            return None

        # Check user-agent similarity
        new_user_agent = None
        if user_agent != current_user_agent:
            if not (new_user_agent := current_user_agent.similar(user_agent)):
                logger.warning(f'Session {uuid} provided with not similar user-agent:\n'
                               f'\tExpected: {current_user_agent}\n'
                               f'\tProvided: {user_agent})')
                return None
        user_agent = new_user_agent or current_user_agent

        # Update session at cache hit (session is always valid)
        if item.user:
            kwargs = {'user_agent': user_agent} if new_user_agent else {}
            await update_session(db, uuid, timestamp, **kwargs)
            return item

        # Next operations only with DB session, if exists
        if session_db is None and (session_db := await get_session(db, uuid)) is None:
            logger.warning(f'Session {uuid} is not found in db, but must be there')
            return None

        # Check for expired session
        if (now := get_utc_now()) > (expired_datetime := session_db.updated_at + cls._expire_ts):
            await delete_session(db, session_db)
            logger.info(f'Session {uuid} is expired at {expired_datetime}')
            return None

        # Update session with new data
        session_db.updated_at = now
        if new_user_agent:
            session_db.user_agent = user_agent
        await update_session(db, session_db)

        # Get db user and set it in cache
        if user_db := await get_user(db, session_db.username):  # noqa pycharm sqlalchemy Mapped linter bug
            new_item = SessionItem(User.model_validate(user_db), user_agent, session_db.dark_theme)  # noqa pycharm sqlalchemy Mapped linter bug
            cls._cache_set(uuid, new_item, now)
            return new_item
        logger.error(f'Session {uuid} is wrong: user {session_db.username!r} not exists in db')
        return None

    @classmethod
    async def remove(cls, db: AsyncSession, uuid: UUID):
        """Remove session from db, and from cache"""
        cls._cache_del(uuid)
        await delete_session(db, uuid)

    @classmethod
    async def set_dark_theme(cls, db: AsyncSession, uuid: UUID, item: SessionItem, state: bool):
        """Set dark theme state to db with caching"""
        cls._cache_set(uuid, item := item._replace(dark_theme=state), timestamp := get_utc_now())
        if item.user:
            await update_session(db, uuid, timestamp, dark_theme=state)


Session()  # Launch Session and UserAgent cache operations
