from uuid import UUID
from typing import Sequence, overload
from logging import getLogger
from datetime import datetime

from argon2.exceptions import VerifyMismatchError
from fastapi import HTTPException, status
from sqlalchemy import select, update, delete, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute as _Col, joinedload

from app.utils import get_utc_now, settings
from app.models import (TableBase, SessionDB, UserDB, StoryDB, TagDB, StoryTagDB, TagType,
                        TagAliasDB)
from app.schemas import RegistrationForm, Story, User

logger = getLogger(__name__)


# Helper functions
def _is_session(var: UUID | SessionDB) -> bool:
    match var:
        case UUID():
            return False
        case SessionDB():
            return True
    logger.error(msg := f'Wrong uuid/session parameter provided: {var!r} ({type(var)})')
    raise ValueError(msg)


# Create operations
async def _create[T: TableBase](db: AsyncSession, row: T) -> T:
    db.add(row)
    await db.commit()
    return row

async def create_user(db: AsyncSession, user: RegistrationForm) -> UserDB:
    return await _create(db, UserDB(**user.model_dump()))

async def create_session(db: AsyncSession, uuid: UUID, username: str, user_agent: str,
                         dark_theme: bool) -> SessionDB:
    return await _create((kw := locals()).pop('db'), SessionDB(**kw, updated_at=get_utc_now()))

async def create_story(db: AsyncSession, story: Story, user: User, prompt: str) -> StoryDB:
    try:
        # Convert story shema data to suit db model
        kwargs = story.model_dump() | {'username': user.username, 'prompt': prompt,
                                       'created_at': get_utc_now()}
        tags_struct = [(tag_name, type_) for category, type_ in TagType.categories.items()  # noqa pycharm linter bug
                       if (tags := kwargs.pop(category)) for tag_name in tags]

        # Get exists aliases and update tags_struct
        found, needed = {}, set(x[0] for x in tags_struct)
        for alias in await _get_many(db, TagAliasDB, TagAliasDB.name.in_(needed),
                                     options=joinedload(TagAliasDB.tag), limit=0):
            affected = [(alias_name := alias.name), (tag_name := (tag := alias.tag).name)]

            # Recreate tags_struct preserving order by replacing aliases and removing duplicates
            iter_struct, tags_struct, handled = tags_struct, [], []
            for key in iter_struct:
                key_tag_name, key_type = key
                if key_tag_name in affected:
                    if (key := (tag_name, key_type)) in handled:  # replace alias
                        continue  # skip adding duplicate
                    handled.append(key)
                tags_struct.append(key)

            # Tag is found, alias and tag is not needed anymore
            found[tag_name] = tag
            needed.discard(alias_name)
            needed.discard(tag_name)

        # Get exists tags, when not all needed tags found in aliases
        if needed:
            found |= {tag.name: tag
                      for tag in await _get_many(db, TagDB, TagDB.name.in_(needed), limit=0)}

        # Create story with filled tags
        db.add(story_db := StoryDB(**kwargs))
        story_db.add_tags(tags_struct, found)
        await db.commit()
        return story_db

    except Exception as exc:
        logger.exception(f'Cannot create story: {exc!r}')
        await db.rollback()
        raise


# Read single operations
async def _get_one[T: TableBase](db: AsyncSession, table: type[T] | _Col, where, options=None,
                                 unique: bool = False) -> T | None:
    stmt = select(table).where(where)
    if options:
        stmt = stmt.options(options)

    result = await db.execute(stmt)
    if unique:
        result = result.unique()
    return result.scalar_one_or_none()

@overload
async def get_user(db: AsyncSession, username: str) -> UserDB | None: ...
@overload
async def get_user(db: AsyncSession, user_id: int) -> UserDB | None: ...
async def get_user(db: AsyncSession, var: int | str) -> UserDB | None:
    field = UserDB.id if isinstance(var, int) else UserDB.username
    return await _get_one(db, UserDB, field == var)

async def get_session(db: AsyncSession, uuid: UUID) -> SessionDB | None:
    return await _get_one(db, SessionDB, SessionDB.uuid == uuid)

async def get_story(db: AsyncSession, title: str) -> StoryDB | None:
    return await _get_one(db, StoryDB, StoryDB.title == title, unique=True,
                          options=joinedload(StoryDB.story_tag_rel).joinedload(StoryTagDB.tag))


# Read multiple operations
@overload
async def _get_many[T: TableBase, C](db: AsyncSession, table_col: type[T], where=None, *,
                                     order_by=None, options=None, offset: int = 0, limit: int = 10
                                     ) -> Sequence[T]: ...
@overload
async def _get_many[T: TableBase, C](db: AsyncSession, table_col: _Col[C], where=None, *,
                                     order_by=None, options=None, offset: int = 0, limit: int = 10
                                     ) -> Sequence[C]: ...
async def _get_many[T: TableBase, C](db: AsyncSession, table_col: type[T] | _Col[C], where=None, *,
                                     order_by=None, options=None, offset: int = 0, limit: int = 10
                                     ) -> Sequence[T] | Sequence[C]:
    stmt = select(table_col)
    if order_by is not None:
        stmt = stmt.order_by(order_by)
    if where is not None:
        stmt = stmt.where(where)
    if options:
        stmt = stmt.options(options)
    if offset:
        stmt = stmt.offset(offset)
    if limit:
        stmt = stmt.limit(limit)
    return (await db.scalars(stmt)).all()

@overload
async def get_stories(db: AsyncSession, table_col: type[StoryDB] = StoryDB,
                      limit=settings.STORIES_PER_PAGE, **kwargs
                      ) -> Sequence[StoryDB]: ...
@overload
async def get_stories(db: AsyncSession, table_col: _Col[StoryDB.cols] = StoryDB,
                      limit=settings.STORIES_PER_PAGE, **kwargs
                      ) -> Sequence[StoryDB.cols]: ...
async def get_stories(db: AsyncSession, table_col: type[StoryDB] | _Col[StoryDB.cols] = StoryDB,
                      limit=settings.STORIES_PER_PAGE, **kwargs
                      ) -> Sequence[StoryDB] | Sequence[StoryDB.cols]:
    return await _get_many(db, table_col, limit=limit, **kwargs)

async def get_count(db: AsyncSession, table: type[TableBase]) -> int:
    return await db.scalar(select(func.count()).select_from(table))

# async def get_users(db: AsyncSession, users: Iterable[str] | Iterable[int], **kwargs
#                     ) -> Sequence[UserDB]:
#     if where := kwargs.pop('where', None):
#         raise ValueError(f"Getting users using where clause is prohibited: {where=!r}")
#     if not users:
#         raise ValueError(f'No users provided: {users=}')
#     if all(isinstance(user, str) for user in users):
#         return await _get_many(db, UserDB, where=UserDB.username.in_(users))
#     elif all(isinstance(user, int) for user in users):
#         return await _get_many(db, UserDB, where=UserDB.id.in_(users))
#     raise ValueError('Wrong users provided, only all str or all int is allowed:'
#                      f' {", ".join(f"{x!r} ({type(x).__name__})" for x in users)}')


# Update operations
@overload
async def update_session(db: AsyncSession, uuid: UUID, updated_at: datetime, **kwargs): ...
@overload
async def update_session(db: AsyncSession, session: SessionDB): ...
async def update_session(db: AsyncSession, var: UUID | SessionDB,
                         updated_at: datetime | None = None, **kwargs):
    if not _is_session(var):
        kwargs |= {'updated_at': updated_at}
        await db.execute(update(SessionDB).where(SessionDB.uuid == var).values(**kwargs))
    await db.commit()


# Delete operations
@overload
async def delete_session(db: AsyncSession, uuid: UUID): ...
@overload
async def delete_session(db: AsyncSession, session: SessionDB): ...
async def delete_session(db: AsyncSession, var: UUID | SessionDB):
    if _is_session(var):
        await db.delete(var)
    else:
        await db.execute(delete(SessionDB).where(SessionDB.uuid == var))
    await db.commit()


# Security operations
def _check_password(hashed_password: str, password: str) -> str | None:
    """Returns None at wrong password or new hash for password if rehash needed, else empty str"""
    hasher = settings.password_hasher
    try:
        hasher.verify(hashed_password, password)
        if hasher.check_needs_rehash(hashed_password):
            return hasher.hash(password)
        return ''
    except VerifyMismatchError:
        return None

async def check_admin_at_startup(db: AsyncSession):
    admin_data = settings.ADMIN_KW
    admin_db = await get_user(db, 1)
    admin_name_db = await get_user(db, admin_data['username'])

    # Admin config not in db
    if admin_db is None and admin_name_db is None:
        await _create(db, UserDB(id=1, **RegistrationForm(**admin_data).model_dump()))
        logger.warning('Created admin credentials at startup')
        return

    # Admin config is not the first in db
    if admin_name_db and admin_name_db != admin_db:
        logger.error(msg := 'Admin found as user! Modify DB manually!')
        raise RuntimeError(msg)

    # Prepare admin config for check (hashed_password always differ from the same password)
    hashed_password = admin_db.hashed_password
    if (rehashed := _check_password(hashed_password, admin_data['password'])) is None:  # noqa pycharm sqlalchemy Mapped linter bug
        details = ' (password was changed)'
        admin_config = UserDB(id=1, **RegistrationForm(**admin_data).model_dump())
    else:
        admin_data.pop('password')
        details, hp = (' (rehashing was needed)', rehashed) if rehashed else ('', hashed_password)
        admin_config = UserDB(id=1, hashed_password=hp, **admin_data)

    # Commit changes if config is different
    if changes := admin_db.update(admin_config):
        await db.commit()
        changes = [f'{k}: {old!r} -> {new!r}' if k != 'hashed_password' else k
                   for k, (old, new) in changes.items()]
        logger.warning(f'Changed admin credentials at startup: {", ".join(changes)}{details}')

async def authenticate_user(db: AsyncSession, username: str, password: str) -> UserDB:
    if user_db := await get_user(db, username):
        if (rehashed := _check_password(str(user_db.hashed_password), password)) is not None:
            if rehashed:
                user_db.update(hashed_password=rehashed)
                await db.commit()
                logger.info(f'Rehashed {user_db} password')
            return user_db
    raise HTTPException(status.HTTP_403_FORBIDDEN, "Неправильный логин или пароль")
