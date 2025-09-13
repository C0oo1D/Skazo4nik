import sys
import logging

from enum import IntEnum
from time import sleep as blocking_sleep
from typing import Mapping
from asyncio import create_task, sleep as async_sleep
from pathlib import Path
from datetime import date, timedelta
from functools import partial
from contextlib import asynccontextmanager
from collections.abc import Iterable

from sqlalchemy import log as sqlalchemy_log

from app.utils import settings, get_utc_day, get_utc_now


__all__ = ('init_logger', 'change_level')
logger = logging.getLogger(__name__)


_logs_dir = settings.LOGS_DIR
sqlalchemy_log._add_default_handler = lambda x: None  # Avoid log records duplicating


class _Handlers:
    root: logging.RootLogger
    file: logging.FileHandler | None = None
    stream: logging.StreamHandler | None = None
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s (%(filename)s:L%(lineno)d): %(message)s")
    fixed: tuple[tuple[tuple[str, ...], int], ...] = ()

    def __new__(cls, *args, **kwargs):
        raise NotImplementedError

    @classmethod
    def change_level(cls, level: int):
        """Change level of root logger and created handlers, also restore fixed level loggers"""
        cls.root.setLevel(level)
        if file := cls.file:
            file.setLevel(level)
        if stream := cls.stream:
            stream.setLevel(level)

        # Set logging levels for fixed loggers
        logger_getter = logging.getLogger
        [logger_getter(name).setLevel(level) for names, level in cls.fixed for name in names]

        logger.debug(f'Logger {logging.getLevelName(level)} level is set')


def init_logger(debug: bool, fixed_levels: Mapping[str | Iterable[str], int] | None = None,
                debug_level: int = logging.DEBUG, default_level: int = logging.WARNING):
    """Initialize logger handlers for debug and default app state
    Any module level can be fixed (not affected by changing root logger level)
    return FastAPI-compatible lifetime context manager"""
    _Handlers.root = root = logging.getLogger()  # noqa seems logging module is not typed
    _Handlers.fixed = tuple(((name_s,) if isinstance(name_s, str) else tuple(name_s), level)
                            for name_s, level in (fixed_levels or {}).items())

    # Add file logger
    _rotate_logs(root, formatter := _Handlers.fmt)

    # Add stream logger at debug
    if debug:
        _Handlers.stream = stream_handler = ColoredStreamHandler()
        stream_handler.setFormatter(formatter)
        root.addHandler(stream_handler)
        logger.debug(f'Log files rotator added {stream_handler=}')

    change_level(debug_level if debug else default_level)

    @asynccontextmanager
    async def lifespan(_=None):
        log_files_rotator = create_task(_log_files_rotator())
        yield
        log_files_rotator.cancel()

    if len(root.handlers) > 1 + debug:
        logger.error(msg := f'Seems logging emit record before init: {root.handlers}')
        raise RuntimeError(msg)
    logger.debug('Logger initialized')
    return lifespan


# Change logging level in all handlers when the system is running
change_level = _Handlers.change_level


async def _log_files_rotator():
    """Holds app running for <1 second per day before logging file rotation"""

    next_day = (get_next_day := partial(get_utc_day, days=1))()
    _delete_old_logs(log_file_lifetime := timedelta(settings.LOG_FILE_LIFETIME_DAYS))
    while True:
        # Wait for the last second of the day
        if (left := next_day - get_utc_now()) >= timedelta(seconds=1):
            sec = left.seconds
            logger.debug(f'Log files rotator sleep for {sec}s')
            await async_sleep(sec)

        # Block app execution for the last second of the current day
        logger.debug('Log files rotator started')
        if not (left := next_day - get_utc_now()).days:
            sec = left.total_seconds()
            logger.debug(f'Log files rotator blocking sleep for {sec}s')
            blocking_sleep(sec)  # float that must be less than one second

        # Main operations
        if not _rotate_logs():
            logger.error(f'Log file rotation failed. {left=}, {get_utc_now() = }')
        _delete_old_logs(log_file_lifetime)
        next_day = get_next_day()


def _rotate_logs(root=None, fmt=None) -> bool:
    """Custom FileHandler rotation procedure
    Note: For rotating TimedRotatingFileHandler it must be running all the time and rename files!
    Note: Loguru is 100% python lib and it runs rotation checks at each log record!"""
    today = date.today().isoformat()
    if not root:
        root = _Handlers.root

    # Check if FileHandler rotation is required or completed
    if file_handler := _Handlers.file:
        if Path(file_handler.baseFilename).stem == today:
            return False

        # Remove old file handler
        logger.debug(f'Log files rotator removing file "{file_handler.baseFilename}"')
        root.removeHandler(file_handler)
        _Handlers.file = None

    # Add new file handler
    file_handler = logging.FileHandler(_logs_dir / (today + '.log'), encoding='utf-8', delay=True)
    file_handler.setFormatter(fmt or _Handlers.fmt)
    file_handler.setLevel(root.level)
    root.addHandler(file_handler)
    _Handlers.file = file_handler
    logger.debug(f'Log files rotator added file "{file_handler.baseFilename}"')
    return True


def _delete_old_logs(log_file_lifetime):
    """Custom old logs cleaner, skip renamed logs"""
    min_log_file_date = date.today() - log_file_lifetime
    logger.debug('\n\t'.join((f'Current log files (min {min_log_file_date.strftime("%Y-%m-%d")}):',
                              *map(str, files := sorted(_logs_dir.glob('*.log'))))))
    for file in files:
        try:
            if date.fromisoformat(file.stem) >= min_log_file_date:
                break
            file.unlink()
            logger.info(f'Log files rotator deleted "{file}"')
        except ValueError as exc:
            logger.debug(f'Log files rotator skipped "{file}": {exc}')
            continue


class AnsiColor(IntEnum):
    """4-bit foreground (and background through self.bg()) colors for ANSI strings"""
    Black = 30
    DarkRed = 31
    DarkGreen = 32
    DarkYellow = 33
    DarkBlue = 34
    DarkMagenta = 35
    DarkCyan = 36
    LightGray = 37
    DarkGray = 90
    Red = 91
    Green = 92
    Yellow = 93
    Blue = 94
    Magenta = 95
    Cyan = 96
    White = 97

    @property
    def bg(self):
        """Add offset for accessing background colors"""
        return self + 10


def template_maker(fg: AnsiColor | None = None, bg: AnsiColor | None = None, *args: int) -> str:
    """Simple template formatter with foreground and background colors, with additional ANSI params
    Details: https://stackoverflow.com/questions/4842424/list-of-ansi-color-escape-sequences"""
    fmt_args: list[int] = []
    if fg is not None:
        fmt_args.append(fg)
    if bg is not None:
        fmt_args.append(bg.bg)
    fmt_args.extend(args)
    return (f'\033[{";".join(map(str, fmt_args))}' + 'm{}\033[0m\n') if fmt_args else '{}\n'


class ColoredStreamHandler(logging.StreamHandler):
    """ANSI colorizing stream handler"""
    def __init__(self, stream=sys.stdout, *,
                 critical: AnsiColor | str | None = template_maker(AnsiColor.Black, AnsiColor.Red),
                 error: AnsiColor | str | None = AnsiColor.Red,
                 warning: AnsiColor | str | None = AnsiColor.Yellow,
                 info: AnsiColor | str | None = AnsiColor.Green,
                 debug: AnsiColor | str | None = AnsiColor.Blue,
                 notset: AnsiColor | str | None = None):
        super().__init__()

        # Fill templates
        templates = {k: v if isinstance(v, str) else template_maker(v) for k, v in
                     {logging.CRITICAL: critical, logging.ERROR: error, logging.WARNING: warning,
                     logging.INFO: info, logging.DEBUG: debug, logging.NOTSET: notset}.items()}

        # Speed-up emit calls
        writer, logfmt = stream.write, self.format
        template, default = templates.get, templates[logging.NOTSET]
        self.emit = lambda record: writer(template(record.levelno, default).format(logfmt(record)))

    @classmethod
    def supported(cls, stream=sys.stdout) -> bool:
        """Returns True if the current platform supports coloring terminal output"""
        if not stream.isatty():
            return False  # auto color only on TTYs
        try:
            import curses
        except ImportError:
            return False
        else:
            try:
                try:
                    return curses.tigetnum("colors") > 2
                except curses.error:
                    curses.setupterm()
                    return curses.tigetnum("colors") > 2
            except:  # noqa any exception
                return False
