from __future__ import annotations

from enum import IntEnum, auto
from uuid import UUID, uuid4
from typing import Self, Any, Iterable, Mapping, TypeVar
from logging import getLogger
from datetime import datetime
from functools import cached_property, cache

from sqlalchemy import ForeignKey, DateTime
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.associationproxy import AssociationProxy, association_proxy
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


logger = getLogger(__name__)


class TagType(IntEnum):
    CHARACTER = auto()
    GENRE = auto()

    @cached_property
    def category(self) -> str:
        return f'{self.name.lower()}s'

    @classmethod
    @property
    @cache
    def categories(cls) -> dict[str, Self]:  # noqa pycharm linter bug
        return {tag_type.category: tag_type for tag_type in cls}


class TableBase(DeclarativeBase):
    __repr_args__: tuple[str, ...] = ('id',)
    __repr_kwargs__: tuple[str, ...] = ()

    @property
    def _fields(self) -> list[str]:
        """Returns args and kwargs repr list"""
        result = []
        getter = self.__getattribute__
        args_handled = False
        for args_kwargs in self.__repr_args__, self.__repr_kwargs__:
            filled = {}
            for arg in args_kwargs:
                if isinstance(arg, tuple):
                    key = value = None
                    for key in arg:
                        if (value := getter(key)) is not None:
                            break
                    filled[key] = value
                else:
                    filled[arg] = getter(arg)
            if args_handled:
                result.extend(f'{k}={v!r}' for k, v in filled.items())
            else:
                result.extend(map(repr, filled.values()))
                args_handled = True
        return result

    def __repr__(self):
        return f"{type(self).__name__}({', '.join(self._fields)})"

    def update(self, other_row: Self | None = None, *, _kwargs_priority: bool = True, **kwargs
               ) -> dict[str, tuple[Any, Any]]:
        """Update current row instance by another row, or/and by kwargs
        Note: by default kwargs is most important, can be changed by _kwargs_priority"""
        if not other_row and not kwargs:
            logger.error(msg := f"Nothing provided for update {self!r}")
            raise ValueError(msg)

        # Get new data by provided order
        ordered = []
        if other_row:
            ordered.append({k: getattr(other_row, k) for k in other_row.__mapper__.columns.keys()})
        if kwargs:
            ordered.append(kwargs)
        new_data = {k: v for _d in ordered[::1 if _kwargs_priority else -1] for k, v in _d.items()}

        # Check fields
        if error := set(new_data) - set(self.__mapper__.columns.keys()):
            logger.error(msg := f"Unknown fields for update {self!r} provided: {', '.join(error)}")
            raise ValueError(msg)

        # Update current row
        changes = {}
        for field, new_value in new_data.items():
            if (old_value := getattr(self, field)) != new_value:
                setattr(self, field, new_value)
                changes[field] = (old_value, new_value)
        return changes


class UserDB(TableBase):
    """Note: [id] User cannot be renamed, but id is needed for admin detection.. maybe remove?"""
    __tablename__ = "users"
    __repr_kwargs__ = ('username',)

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(unique=True, index=True)
    nickname: Mapped[str | None] = mapped_column(unique=True)
    man: Mapped[bool]
    age: Mapped[int]
    contact: Mapped[str | None]
    dark_theme: Mapped[bool]
    hashed_password: Mapped[str]


class SessionDB(TableBase):
    __tablename__ = "sessions"
    __repr_args__ = ('uuid',)
    __repr_kwargs__ = ('username',)

    uuid: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    username: Mapped[str] = mapped_column(ForeignKey("users.username"))
    user_agent: Mapped[str]
    dark_theme: Mapped[bool]
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class StoryDB(TableBase):
    """Note: [id] StoryDB.title can be renamed, access is also by title"""
    __tablename__ = "stories"
    __repr_kwargs__ = ('title',)
    cols = TypeVar('C', int, str, datetime)

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(ForeignKey("users.username"))
    prompt: Mapped[str]
    title: Mapped[str] = mapped_column(unique=True, index=True)
    text: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    story_tag_rel: Mapped[list[StoryTagDB]] = relationship(back_populates="story")

    @cached_property
    def tags(self) -> tuple[tuple[str, TagType], ...]:
        return tuple((story_tag.tag.name, story_tag.type) for story_tag in self.story_tag_rel)

    def add_tags(self, tags: Iterable[tuple[str, TagType]], exists: Mapping[str, TagDB]
                 ) -> tuple[StoryTagDB, ...]:
        result, exists = [], dict(exists)
        for name, type_ in tags:
            if not (tag := exists.get(name)):
                exists[name] = tag = TagDB(name=name)
            result.append(StoryTagDB(tag=tag, type=type_))
        self.story_tag_rel.extend(result)
        self.__dict__.pop('tags', None)  # Remove cached value of property
        return tuple(result)


class TagDB(TableBase):
    """Note: [id] TagDB.name can be renamed"""
    __tablename__ = 'tags'
    __repr_kwargs__ = ('name',)

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(unique=True)

    aliases: Mapped[list[TagAliasDB]] = relationship(back_populates="tag")
    story_tag_rel: Mapped[list[StoryTagDB]] = relationship(back_populates="tag")
    stories: AssociationProxy[list[StoryDB]] = association_proxy("story_tag_rel", "story")

    async def move_to_alias(self, db: AsyncSession, alias_to: TagDB | str):
        raise NotImplementedError


class StoryTagDB(TableBase):
    __tablename__ = 'stories_tags'
    __repr_args__ = ()
    __repr_kwargs__ = (('story', 'story_id'), ('tag', 'tag_id'), 'type')

    story_id: Mapped[int] = mapped_column(ForeignKey("stories.id"), primary_key=True)
    tag_id: Mapped[int] = mapped_column(ForeignKey("tags.id"), primary_key=True)
    type: Mapped[TagType] = mapped_column(primary_key=True)

    story: Mapped[StoryDB] = relationship(back_populates="story_tag_rel")
    tag: Mapped[TagDB] = relationship(back_populates="story_tag_rel")


class TagAliasDB(TableBase):
    """Note: Reads only at StoryDB add (to remove duplicates), writes are strictly manual"""
    __tablename__ = 'tag_aliases'
    __repr_args__ = ('name',)
    __repr_kwargs__ = (('tag', 'tag_id'),)

    name: Mapped[str] = mapped_column(primary_key=True)
    tag_id: Mapped[int] = mapped_column(ForeignKey("tags.id"))

    tag: Mapped[TagDB] = relationship(back_populates="aliases")

#
# class UserPreferenceDB(TableBase):
#     __tablename__ = "user_preferences"
#     __table_args__ = (UniqueConstraint("username", "story", name="_username_story_uc"),)
#     __repr_kwargs__ = ('username', 'story')
#
#     id: Mapped[int] = mapped_column(primary_key=True)
#     username: Mapped[str] = mapped_column(ForeignKey("users.username"))
#     story: Mapped[str] = mapped_column(ForeignKey("stories.title"))
#     rating: Mapped[int]
#     liked: Mapped[str]
#     disliked: Mapped[str]
#
#
# class TaskDB(TableBase):
#     __tablename__ = "tasks"
#     __repr_kwargs__ = ('reward',)
#
#     id: Mapped[int] = mapped_column(primary_key=True)
#     description: Mapped[str]
#     reward: Mapped[int]
#
#
# class UserTaskDB(TableBase):
#     __tablename__ = "user_tasks"
#     __repr_kwargs__ = ('username', 'task_id')
#
#     id: Mapped[int] = mapped_column(primary_key=True)
#     username: Mapped[str] = mapped_column(ForeignKey("users.username"))
#     task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"))
#     completed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
