from io import BytesIO
from PIL import Image
from json import dumps, loads, JSONDecodeError
from typing import Callable, Annotated
from asyncio import create_task, sleep
from logging import getLogger
from pathlib import Path
from operator import attrgetter
from functools import partial, update_wrapper
from itertools import count
from contextlib import asynccontextmanager
from collections import defaultdict

from httpx import ConnectError, ReadTimeout
from fastapi import HTTPException, status
from mistralai import Mistral, MessageOutputEntry, TextChunk, ToolFileChunk, HTTPValidationError

from app.crud import get_stories
from app.utils import settings, get_utc_day, get_utc_now
from app.models import StoryDB
from app.schemas import Story, User
from app.database import get_db_for_async_tasks
from app.error_holder import ErrorBase, InPlaceFlag


logger = getLogger(__name__)


def _log_error(msg: str, attempt: int | None = None, exc: Exception | None = None) -> str:
    """Common error logger with additional formatting and simple exceptions traceback adding"""
    if attempt:
        msg = f'[Attempt {attempt}] {msg}'
    if exc:
        msg += f'\n\t{exc!r}'
    (logger.exception if exc else logger.error)(msg, stacklevel=2)
    return msg


class NeuralNetError[T: InPlaceFlag](ErrorBase):
    """NOTE: Used explicit (directly annotated) style at least due to pycharm buggiest linter..."""
    EXCEPTION: Annotated[T, 'Что-то сломалось внутри, возможно уже исправляем...']
    CONNECT: Annotated[T, 'По какой-то внешней причине не удаётся связаться со сказочником...']
    INIT: Annotated[T, 'Кажется сказочника забыли позвать...']


class NeuralNet:
    (error := NeuralNetError()).set(error.INIT)
    client = Mistral(**settings.NEURALNET_KW)
    new_story: Callable
    new_cover: Callable
    limits: defaultdict[str, int] = defaultdict(partial(int, settings.STORIES_PER_DAY))
    _add_common = "Если ты считаешь что у тебя сейчас нет доступных инструментов для выполнения данного запроса - значит у тебя где-то ошибка, перепроверь, т.к. все необходимые инструменты включены и они по факту доступны тебе."
    prompts = {
        'search': "У тебя есть возможность использовать инструмент 'web-search' для поиска актуальной информации, уточнения образов персонажей существующих сказок и чего-либо ещё связанного с интернетом.",
        'story': {
            "role": "Ты – писатель детских сказок, создающий увлекательные, интересные, поучительные и достаточно длинные сказки по запросу пользователей, отвечая только в формате JSON.",
            "task": f"На основе запроса пользователя, состоящего из трёх параметров ([Пол], [Возраст], [Желание]), необходимо придумать оригинальную, продолжительную детскую сказку и представить её в соответствии с форматом ответа. Запрос всегда следует единому шаблону: '(Пол, Возраст): Желание'. Если возникли вопросы - постарайся представить ответ пользователя, т.к. твой вопрос он не получит - он ждёт только сказку, а всё что он не уточнил - подразумевается что ты додумаешь самостоятельно. Если предполагаешь заимствованного персонажа в запросе и есть наводящая на это информация - считай что так и есть. {_add_common}",
            "instructions": [
                "Проанализируй запрос и убедись, что он соответствует указанному шаблону.",
                "Придумай продолжительную сказку, подходящую для указанного возраста и пола ребёнка, учитывая предпочтения и общую задачу. Примеры ниже даны только как ориентир, не надо писать сказки повторяющие идеи из примеров, если это не указано в запросе, будь креативнее!",
                f"Длина сказки должна быть от {settings.STORY_SYMBOLS_MIN} символов. У тебя достаточно токенов для такого длинного ответа, а ограничение по времени на ответ установлено на {settings.NEURALNET_TIMEOUT_SEC - 5} секунд.",
                "Придумай привлекательный заголовок длиной от 40 до 70 символов. Постарайся добавить что-то уникальное в заголовок из сказки, что-бы он не выглядел однообразно. Например 'Новые приключения Алисы в Стране Чудес' - слишком однообразно, не хватает какой-то изюминки из придуманной сказки.",
                "Определи главных героев сказки, используя реальные имена персонажей из произведения (не уточняя родственные связи, если в произведении упоминается имя) или создав новые; отметь в скобках краткое название произведения, если персонаж взят из него и убедись что его поведение в сказке соотносится с поведением оригинала (не делает того, чего-бы не сделал оригинал, можешь взять из интернета недостающую тебе информацию, но не отвлекайся от основной задачи). Названия персонажей должны быть на русском, не нужно смешивать языки (ты написал 'Чeshire Cat', а правильно 'Чеширский кот'). Если главный герой тоже взят из произведения - его тоже нужно отмечать как заимствованного.",
                "Обозначь жанр(ы) сказки (минимум один, максимум пять). Жанр 'Сказка' не принимается, т.к. это и так очевидно.",
                "Собери данные в JSON, где каждое поле заполнено и соответствует требованиям, не добавляй лишних полей, даже если тебе кажется что это необходимо - нужны только перечисленные."
            ],
            "response_format": {
                "title": "[Заголовок сказки]",
                "text": "[Полный текст сказки]",
                "characters": ["Персонаж 1 (Краткое название источника)", "Персонаж 2 (Краткое название источника)", "Персонаж 3"],
                "genres": ["Жанр 1", "Жанр 2"]
            },
            "examples": [
                {
                    "request": "(Мужской, 7): Тимофей и Даша-путешественница в стране динозавров",
                    "response": {
                        "title": "Приключения Тимофея в необычной стране динозавров",
                        "text": f"Жил-был мальчик Тимофей, которому очень хотелось узнать больше о древних существах... (сокращено для примера, а полный размер - от {settings.STORY_SYMBOLS_MIN} символов в данном поле)",
                        "characters": ["Тимофей", "Даша (Даша-путешественница)", "Башмачок (Даша-путешественница)", "Тирекс", "Учёный-палеонтолог"],
                        "genres": ["Фэнтези", "Приключение"]
                    }
                },
                {
                    "request": "(Женский, 5): Любящая цветы Света в волшебном саду",
                    "response": {
                        "title": "Как Света и фея цветов создавали волшебный сад",
                        "text": f"В одном маленьком городке жила девочка Света, которая любила цветы... (сокращено для примера, а полный размер - от {settings.STORY_SYMBOLS_MIN} символов в данном поле)",
                        "characters": ["Света", "Фея цветов"],
                        "genres": ["Фэнтези"]
                    }
                }
            ],
            "quality_criteria": [
                "Сказка полностью оригинальна и уникальна.",
                "Нет лишних полей в JSON ответе. Нет контрольных символов в JSON ответе, т.к. в правильном JSON их нет, иначе будет ошибка 'Invalid JSON: control character (\u0000-\u001F) found while parsing'",
                "Длина текста и заголовка соответствуют указанным ограничениям.",
                "Персонажи описаны ясно и понятно, указаны источники по инструкции, если такие имеются.",
                "Если воспользовался поиском - обязательно не забудь о написании сказки после него, пользователю не нужна информация о персонажах - ему нужна сказка!"
            ]},
        'cover': {
            "role": "Ты – профессиональный художник обложек для детских сказок, который старается доходчиво передать атмосферу сказки в одной картинке",
            "task": f"На основе полученного в запросе JSON с полями [title], [text], [characters] и [genres] - необходимо нарисовать обложку подходящую под [text], желательно иллюстрируя на ней основных действующих персонажей из [characters] (если будут гармонично выглядеть), соблюдая жанровые границы из [genres], не обязательно пересекающуюся с [title]. Если рисуешь заимствованного персонажа (в поле [characters] рядом с его именем в круглых скобках указано название произведения, откуда персонаж взят) и ты точно не знаешь как персонаж выглядит - обязательно посмотри в интернете несколько его изображений и убедись, что визуально персонаж будет соответствовать тому произведению, из которого взят (цвет/вид одежды которую персонаж обычно носит, цвет глаз/волос/кожи, и т.д.). Обязательно убедись что рисуешь правильного персонажа из указанного произведения, а не просто имя совпало с другим, что ломает весь образ сказки. Если рисуешь глаза или пальцы - убедись что они анатомически верны, без несвойственной размытости и в корректном количестве. Если персонаж имеет специфические черты (например, Алиса из 'Тайна третьей планеты' носит красный комбинезон, как в старом советском мультфильме, а например Алиса из 'Алиса в стране чудес' носит голубое платье с белой частью впереди) прежде чем рисовать убедись, что эти черты будут отражены на иллюстрации. {_add_common}",
            "quality_criteria": [
                "Иллюстрация высокого качества и соответствует описанию сказки, а так-же она красочная, детализированная и передает атмосферу сказки.",
                "Персонаж(и) из указанного тобой произведения на иллюстрации легко узнаваем(ы), и соответствуют указанным для них произведениям.",
                "Все изображенные персонажи имеют правильные анатомические особенности: пальцы в корректном количестве; высоко детализированные красивые глаза без размытостей.",
                "На иллюстрации нет каких-либо попыток изобразить подпись автора или watermark, т.к. она должна быть только твоей.",
                "Не должно-быть чёрных и прочих цветов полос, которые визуально сужают обложку как заполнитель - весь кадр должен быть нарисован без таких-вот визуальных обрезаний."
            ]
        }
    }

    def __new__(cls, *args, **kwargs):
        msg = _log_error(f'Instances of {cls.__name__} is prohibited, use it directly')
        raise AssertionError(msg)

    @classmethod
    def _is_differ(cls, needed: dict, found: dict, agents_type: str) -> bool:
        """Recursive dicts common keys compare"""
        for key in needed.keys() & found.keys():
            if (needed_value := needed[key]) != (found_value := found[key]):
                if isinstance(needed_value, dict) and isinstance(found_value, dict):
                    if cls._is_differ(needed_value, found_value, agents_type):
                        return True
                else:
                    logger.info(f'{agents_type.capitalize()} agents differ:'
                                f' {key=!r}, {needed_value=!r}, {found_value=!r}')
                    return True
        return False

    @staticmethod
    def connection(wrapping_class_method):
        """Decorator for classmethod's with network access:
        init: infinite loop with interval checks
        compose_story: loop with finite retries"""
        async def wrapper(cls, *args, **kwargs):
            error = cls.error
            left = settings.NEURALNET_ERROR_RETRIES
            while left:
                try:
                    return await wrapping_class_method(cls, *args, **kwargs)

                # Try again
                except (ConnectError, HTTPValidationError) as exc:
                    wait_min = 0
                    match exc:  # noqa pycharm linter bug
                        case ConnectError():
                            msg = 'Cannot connect to Mistral AI, '
                        case HTTPValidationError():
                            msg = f'Cannot validate Mistral AI answer ({exc.data}), '
                        case _:
                            msg = f'Unexplained error ({exc!r}), '
                    if error.INIT.is_set:
                        wait_min = settings.NEURALNET_INIT_RETRY_MINUTES
                        msg += f'retry after {wait_min} minute(s)'
                    else:
                        msg += f'retries {left=}'
                        left -= 1
                    if error.CONNECT.is_unset:
                        error.CONNECT.set()
                        logger.exception(msg)
                    else:
                        logger.error(msg)
                    if wait_min:
                        return wait_min * 60  # return sleep interval for retries

                # Skip any retries, error for frontend
                except HTTPException:
                    raise

                # Any unhandled internal error
                except Exception as exc:
                    error.EXCEPTION.set()
                    logger.exception(f'Unhandled exception occurred: {exc}')
                    raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, error.EXCEPTION.msg)

            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, error.CONNECT.msg)

        return update_wrapper(wrapper, wrapping_class_method)

    @staticmethod
    def _instruct[T: dict](agent_kw: T, instructions: dict | str | None = None) -> T:
        """Update agent keywords by provided instructions, or convert exists to JSON"""
        if instructions is None:
            if isinstance(instructions := agent_kw['instructions'], dict):
                instructions = dumps(instructions, ensure_ascii=False)
            elif not isinstance(instructions, str):
                raise ValueError(f'Wrong type ({type(instructions)}) {instructions=!r}')
        agent_kw['instructions'] = instructions
        return agent_kw

    @classmethod
    @connection
    async def _init_agents(cls, _=None):
        """Check that agent exists and has actual instructions, init or modify otherwise"""
        (error := cls.error).INIT.set()
        current_stage_errors = error.INIT | error.CONNECT

        # Prepare current agents settings
        client = cls.client.beta
        agents = client.agents

        search_agent_id = None
        for agent_type, (agent_id, agent_kw, save_id) in settings.agents.items():

            # Fill agent instructions
            cls._instruct(agent_kw, cls.prompts[agent_type])
            if agent_type != 'search':
                agent_kw |= {'handoffs': [search_agent_id]}

            # Get agent from server by id
            if agent_id:
                agent = await agents.get_async(agent_id=agent_id)

            # Get last created agent from server by name
            else:
                # Get all fit agents from server
                fit_agents, agent_name, page_size = [], agent_kw['name'], 10
                for i in count():
                    for agent in (found := await agents.list_async(page=i, page_size=page_size)):
                        if agent.name == agent_name:
                            fit_agents.append(agent)
                    if len(found) < page_size:
                        break

                # Get last created agent
                if agent := max(fit_agents, key=attrgetter('created_at')) if fit_agents else None:
                    save_id(agent_id := agent.id)

            # Check agent params and modify if changed
            if agent:
                try:
                    found_instructions = loads(agent.instructions)
                except JSONDecodeError:
                    found_instructions = agent.instructions
                found_agent_kw = cls._instruct(agent.model_dump(), found_instructions)
                if cls._is_differ(agent_kw, found_agent_kw, agent_type):
                    try:
                        agent = await agents.update_async(agent_id=agent_id,
                                                          **cls._instruct(agent_kw))
                        logger.info(f'Updated {agent_type} agent: {agent!r}')
                    except Exception as exc:
                        logger.exception(f'Cannot update {agent_type} agent: {exc}')
                        raise

            # Create agent
            else:
                agent = await agents.create_async(**cls._instruct(agent_kw))
                save_id(agent_id := agent.id)
                logger.info(f'Created {agent_type} agent: {agent!r}')

            # Prepare main entry point to agent conversation
            agent_start = partial(client.conversations.start_async, agent_id=agent_id, store=False,
                                  timeout_ms=settings.NEURALNET_TIMEOUT_SEC * 1000)
            agent_start.__doc__ = agent_type
            match agent_type:  # noqa pycharm linter bug
                case 'search':
                    search_agent_id = agent_id
                case 'story':
                    cls.new_story = agent_start
                case 'cover':
                    cls.new_cover = agent_start
                case _:
                    raise ValueError(f'Wrong {agent_type=}')

        # Remove current stage errors when inited, notice if other errors left
        if error.CONNECT.is_set:
            logger.info('Connection is restored at neuralnet init')
        if current_stage_errors.unset():
            logger.error(f'Unexpected error(s) after neuralnet init: {error}')
        logger.info('NeuralNet inited successfully')

    @classmethod
    async def _init_user_limits(cls):
        """Fill today user limits (starts at 2:00-12:00 in local time for our regions)"""
        limits = cls.limits

        async with get_db_for_async_tasks() as db:
            for story in await get_stories(db, where=StoryDB.created_at >= get_utc_day(), limit=0):
                limits[story.username] -= 1

        limits.pop(settings.ADMIN_KW['username'], None)


    @classmethod
    async def _clear_user_limits(cls):
        """Clear yesterday user limits (starts at 2:00-12:00 in local time for our regions)"""
        while True:
            sec = (get_utc_day(days=1) - get_utc_now()).seconds + 1
            logger.debug(f'Clear user limits sleep for {sec}s')
            await sleep(sec)

            logger.debug('Clear user limits started')
            cls.limits.clear()

    @classmethod
    @asynccontextmanager
    async def init(cls, _=None):
        """Init NeuralNet asynchronously in FastAPI"""
        await cls._init_user_limits()
        if timeout := await cls._init_agents():
            yield timeout
        else:
            task = create_task(cls._clear_user_limits())

            yield

            task.cancel()

    @staticmethod
    def _clear_tags(prompt: str) -> str:
        """Clear any tags from prompt"""
        i, filtered = 0, ''
        while (start := prompt.find('[', i)) != -1:
            filtered += prompt[i:start]
            if not (i := prompt.find(']', start) + 1):
                break
        else:
            filtered += prompt[i:]
        return filtered.replace(']', '')

    @classmethod
    def _make_paths(cls, title: str) -> tuple[str, Path, Path]:
        """Get cover path for saving
        Note: Check title by existing covers, without DB operations!"""
        new_title, i = f'{title}.png', 2
        while ((cover_path := settings.COVERS_DIR / new_title).exists()
               or (thumbs_path := settings.THUMBS_DIR / new_title).exists()):
            new_title = f'{title} ({i}).png'
            i += 1
        return cover_path.stem, cover_path, thumbs_path

    @classmethod
    async def _get_answer(cls, start: Callable, inputs, timeout_holder: list, attempt: int
                          ) -> MessageOutputEntry | None:
        name = start.__doc__
        try:
            logger.debug(f'Started {name} agent conversation {attempt=}')
            response = await start(inputs=inputs)
            if not (outputs := response.outputs):
                _log_error(f'No any output in {response=!r}', attempt)
            elif not isinstance(output := outputs[-1], MessageOutputEntry):
                _log_error(f'Wrong last output type ({type(output)}) in {response=!r}', attempt)
            else:
                return output
        except ConnectError:
            _log_error(f'Cannot get {name} agent response: no connection, restarting...', attempt)
            raise
        except ReadTimeout:
            timeout_holder.append(None)
            _log_error(f'Cannot get {name} agent response: timeout', attempt)
        return None


    @classmethod
    @connection
    async def compose_story(cls, user: User, prompt: str) -> Story:
        """Compose a story and download its cover"""
        # Abort operation and any retries by @connection if the error cannot be changed by time
        if error := cls.error:
            if error.INIT.is_match:
                raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, error.msg)
            elif error.EXCEPTION.is_set | error.INIT.is_set:
                raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, error.msg)

        # Abort operation due to exceeding user limit
        if not cls.limits[user.username]:
            msg = f'Превышен суточный лимит создания новых сказок: {settings.STORIES_PER_DAY}'
            raise HTTPException(status.HTTP_425_TOO_EARLY, msg)

        # Abort operation due to insufficiently described prompt
        if len(prompt := cls._clear_tags(prompt)) < 30:
            msg = f'Длина запроса менее 30 символов, добавьте больше информации ({prompt})'
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, msg)

        # Format request as stated in instructions
        request = f'({'Мужской' if user.man else 'Женский'}, {user.age}) {prompt}'

        # Parse story from agent answer
        story = json = None
        lazy, timeout = [], []
        for i in range(1, settings.NEURALNET_ERROR_RETRIES + 1):

            # Get answer with handling errors
            if (output := await cls._get_answer(cls.new_story, request, timeout, i)) is None:  # noqa pycharm linter bug
                continue
            match content := output.content:
                case str():
                    json = content
                case list():
                    if isinstance(chunk := content[-1], TextChunk):
                        json = chunk.text
                    else:
                        _log_error(f'Wrong last chunk type ({type(chunk)}) in {output=!r}', i)
                        continue
                case _:
                    _log_error(f'Wrong content type ({type(content)}) in {output=!r}', i)
                    continue

            # Parse JSON with story
            try:
                if len(result := json.split('```json')) == 2:
                    json = result[1].rsplit('```')[0].strip()
                elif len(result := json.split('{')) == 2:
                    json = f'{{{result[1].rsplit('}')[0]}}}'
                else:
                    _log_error(f'Cannot find JSON data: {output=}', i)
                    continue
            except Exception as exc:
                _log_error(f'Cannot parse JSON:\n\t{output=}', i, exc)
                continue

            # Fill story from JSON
            try:
                story = Story.model_validate_json(json)
            except Exception as exc:
                _log_error(f'Cannot fill story model:\n\t{json=}', i, exc)
                continue

            # Check minimal valid story length
            if (length := len(story.text)) < settings.STORY_SYMBOLS_MIN:
                lazy.append(length)
                _log_error(f'Too short story ({length} symbols): {story!r}', i)
                story = None
            if story:
                break
        else:
            if len(lazy) * 2 >= settings.NEURALNET_ERROR_RETRIES:
                msg = 'Cказочник халтурит - короткие сказки пишет'
            elif len(timeout) * 2 >= settings.NEURALNET_ERROR_RETRIES:
                msg = 'Сказочник часто не отвечает'
            else:
                raise ValueError(f'Cannot get story for {user.username!r} by {request=!r}')
            msg += '... Попробуйте ещё...'
            raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, msg)

        # Parse cover id from agent answer
        cover_id = None
        errors, timeout = [], []
        for i in range(1, settings.NEURALNET_ERROR_RETRIES + 1):

            # Get answer with handling errors
            if (output := await cls._get_answer(cls.new_cover, json, timeout, i)) is None:  # noqa pycharm linter bug
                continue
            for chunk in output.content[::-1]:
                if isinstance(chunk, ToolFileChunk):
                    cover_id = chunk.file_id
                    break
            else:
                msg = _log_error(f'Cover id is not found: {output=!r}', i)
                errors.append(ValueError(msg))
                continue
            break
        else:
            raise ExceptionGroup(f'Cannot get cover for {user.username!r} by {request=!r}', errors)

        # Download raw image
        story.title, cover_path, thumbs_path = cls._make_paths(story.title)
        try:
            image_bytes = await (await cls.client.files.download_async(file_id=cover_id)).aread()
        except Exception as exc:
            _log_error(f'Cannot get raw image for story {story.title!r}', exc=exc)
            raise

        # Save cover and thumb (make from cover)
        image = Image.open(BytesIO(image_bytes))
        image.save(cover_path)
        image.thumbnail((320, 240), Image.Resampling.LANCZOS)
        image.save(thumbs_path)

        # Error is not exists anymore
        if error.CONNECT.is_set:
            error.CONNECT.unset()

        # Update user limit and store it for tomorrow reset
        if (username := user.username) != settings.ADMIN_KW['username']:
            cls.limits[username] -= 1

        return story
