from ast import literal_eval
from copy import deepcopy
from math import prod
from typing import AsyncContextManager, Annotated, Awaitable, Any
from asyncio import TaskGroup, sleep
from logging import getLogger
from pathlib import Path
from datetime import datetime, UTC, date, timedelta, time
from functools import partial
from contextlib import asynccontextmanager, AsyncExitStack
from collections.abc import Callable, MutableSequence, MutableSet, MutableMapping

from argon2 import PasswordHasher
from dotenv.main import DotEnv, set_key
from fastapi import FastAPI
from pydantic import BaseModel, BeforeValidator
from pydantic_core import PydanticUndefined


__all__ = ('app_dir_path', 'get_utc_now', 'get_utc_day', 'format_exc_inline', 'multiple_lifespan',
           'settings')
logger = getLogger(__name__)


app_dir_path = Path(__file__).parent.resolve()  # Settings, include_routers()
get_utc_now = partial(datetime.now, tz=UTC)  # sqlalchemy.func.utcnow() fails in asyncpg


def get_utc_day(**kwargs):
    """Get start of the current day with optional timedelta params offset"""
    return datetime.combine(date.today() + timedelta(**kwargs), time.min, UTC)


def format_exc_inline(exc: Exception) -> str:
    """Format exception with last traceback frame inline"""
    tb = exc.__traceback__
    while tb_next := tb.tb_next:
        tb = tb_next
    tb = tb.tb_frame
    f_lineno, f_code = tb.f_lineno, tb.f_code
    return f'{exc!r} at {f_code.co_filename}:{f_lineno} in {f_code.co_name}'


def multiple_lifespan(*lifespans: Callable[[FastAPI], Awaitable | AsyncContextManager]):
    """Provides an ability to assign several lifespans to FastAPI app
    Available lifespan types description:
        1. Awaitable - used when only init is needed
        2. AsyncContextManager - used when needed init and de-init
    Available returns from awaiting Awaitable or AsyncContextManager.__aenter__:
        1. int | float - used as retry delay in seconds to asyncio.sleep (fixable init error)
        2. Any other - is ignored"""

    async def retry_init(result_handler: Awaitable, retry_sec: int | float):
        await sleep(retry_sec)
        await result_handler

    @asynccontextmanager
    async def lifespan_acm(app: FastAPI):
        async with AsyncExitStack() as stack:
            async with TaskGroup() as tg:

                async def handler(lifespan):
                    is_acm = isinstance(prepared := lifespan(app), AsyncContextManager)
                    match result := await (prepared.__aenter__() if is_acm else prepared):
                        case int() | float():
                            tg.create_task(retry_init(handler(lifespan), result))
                        case _:
                            if is_acm:
                                stack.push_async_exit(prepared)

                # Handle lifespans in provided order
                [await handler(lifespan) for lifespan in lifespans]

                yield

                tg._abort()  # noqa didn't find any better solution to abort all running task group
        logger.info('App multiple lifespan is finished!\n\n\n')
    return lifespan_acm


_prepared_paths = {}


def _prepare_path(path_str: str, field: str = None) -> Path:
    if '{' in path_str:
        path_str = path_str.format(**_prepared_paths)

    if not (path := Path(path_str)).is_absolute():
        path = app_dir_path / path

    path.mkdir(exist_ok=True)

    if field is not None:
        _prepared_paths[field] = str(path)

    return path


PathAn = Annotated[Path, BeforeValidator(_prepare_path)]


def path_field_an(field) -> type[PathAn]:
    return Annotated[Path, BeforeValidator(partial(_prepare_path, field=field))]


class Settings(BaseModel):
    """Note: 'pydantic-settings' is overloaded and seems strict .env fields works not correctly"""

    DB_KW: dict
    ADMIN_KW: dict
    FASTAPI_KW: dict
    NEURALNET_KW: dict
    PASSWORD_HASHER_KW: dict
    DOMAIN: str = '127.0.0.1'  # For cookies and redirect back
    LOG_FILE_LIFETIME_DAYS: int = 14
    SESSION_EXPIRE_MINUTES: int = 8 * 24 * 60  # 8 days (1 per week + 1 day for any time in day)
    SESSION_CACHE_EXPIRE_MINUTES: int = 30
    USER_AGENT_CACHE_EXPIRE_MINUTES: int = 60
    NEURALNET_INIT_RETRY_MINUTES: int = 5
    NEURALNET_ERROR_RETRIES: int = 5
    NEURALNET_TIMEOUT_SEC: int = 60
    STORIES_PER_DAY: int = 3
    STORIES_PER_PAGE: int = 10
    STORY_SYMBOLS_MIN: int = 2000  # bug: too low, seems to be some unknown internal limitations
    NEURALNET_SEARCH_AGENT_ID: str = ''
    NEURALNET_SEARCH_AGENT_KW: dict = {
        'model': 'mistral-medium-2505',
        'name': 'Skazo4nik searcher',
        'description': 'Agent used to search web as handoff.',
        'tools': [{'type': 'web_search'}],
        'completion_args': {'top_p': 0.95},
    }
    NEURALNET_STORY_AGENT_ID: str = ''
    NEURALNET_STORY_AGENT_KW: dict = {
        'model': 'mistral-medium-2505',
        'name': 'Skazo4nik writer',
        'description': 'Agent used to generate stories.',
        'completion_args': {'top_p': 0.8, 'max_tokens': 128000},
    }
    NEURALNET_COVER_AGENT_ID: str = ''
    NEURALNET_COVER_AGENT_KW: dict = {
        'model': 'mistral-medium-2505',
        'name': 'Skazo4nik illustrator',
        'description': 'Agent used to generate cover for story.',
        'tools': [{'type': 'image_generation'}],
        'completion_args': {'top_p': 0.95},
    }
    IS_DEBUG: bool = False
    HOST_HEADER: str = ''
    LOGS_DIR: PathAn = 'logs'
    STATIC_DIR: path_field_an('STATIC_DIR') = 'static'
    COVERS_DIR: PathAn = '{STATIC_DIR}/images/covers'
    THUMBS_DIR: PathAn = '{STATIC_DIR}/images/thumbs'

    def __init__(self):
        def check_env(value, field):
            if value is None:
                return None if (value := field.get_default()) is PydanticUndefined else value
            if field.annotation in (str, Path):
                return value
            try:
                return literal_eval(value)
            except ValueError:
                if field.annotation in (int, float):
                    return prod(map(literal_eval, value.split('*')))
                raise

        cls = type(self)
        dotenv = DotEnv(dotenv_path := app_dir_path.parent / '.env')
        if not (data := dotenv.dict()):
            raise EnvironmentError(f'No values at "{str(dotenv_path)}"')
        if wrong_keys := set(data) - set(fields := cls.__pydantic_fields__):
            raise EnvironmentError(f'Wrong keys provided: {", ".join(wrong_keys)}')
        dotenv_getter = data.get
        super().__init__(**{k: check_env(dotenv_getter(k), v) for k, v in fields.items()})

        # Check SESSION_CACHE_EXPIRE_MINUTES
        if self.SESSION_CACHE_EXPIRE_MINUTES >= self.SESSION_EXPIRE_MINUTES:
            logger.error(msg := f'{self.SESSION_CACHE_EXPIRE_MINUTES=}'
                                f' must be less than {self.SESSION_EXPIRE_MINUTES=}')
            raise ValueError(msg)

        # Init password hasher and store it in settings (used in crud and in schemas)
        cls.password_hasher = PasswordHasher(**self.PASSWORD_HASHER_KW)

        # Replace get and set methods
        getter = self.__getattribute__
        set_msg = f'{cls.__name__} is read-only'
        mutable = [k for k in cls.__pydantic_fields__
                   if issubclass(type(getter(k)), (MutableSequence, MutableSet, MutableMapping))]

        def __getattribute__(_, key: str):
            """Returns deepcopy value on mutable fields"""
            return deepcopy(getter(key)) if key in mutable else getter(key)

        def __setattr__(*_):
            """Settings are read-only (at least directly)"""
            logger.error(set_msg)
            raise NotImplementedError(set_msg)

        cls.__getattribute__ = __getattribute__
        cls.__setattr__ = __setattr__

        # Prepare .env setter method
        cls._dotenv_setter = partial(set_key, str(dotenv_path), quote_mode='never')

    def _set_key(self, key: str, value):
        if key not in self.__pydantic_fields__:
            logger.error(msg := f'{key=!r} is not exists in {self!r}')
            raise RuntimeError(msg)
        self._dotenv_setter(key, value)
        super().__setattr__(key, value)

    @property
    def agents(self) -> dict[str, tuple[str, dict, Callable[[str], Any]]]:
        """Need to write .env to cache neuralnet story agents ids through partials"""
        key, getter, setter = 'NEURALNET_{}_AGENT_{}'.format, self.__getattribute__, self._set_key
        return {k: (getter(ID := key(K, 'ID')), getter(key(K, 'KW')), partial(setter, ID))
                for k in ('search', 'story', 'cover') if (K := k.upper())}


settings = Settings()
