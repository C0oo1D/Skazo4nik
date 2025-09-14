from typing import Annotated, Self
from collections import defaultdict

from pydantic import BaseModel as BaseSchema, ConfigDict, Field, AfterValidator, field_validator

from app.utils import settings
from app.models import StoryDB


# HTML form schemas
class RegistrationForm(BaseSchema):
    """TODO: Add checks for fields!"""
    username: str
    nickname: str | None = None
    man: bool
    age: int
    contact: str | None = None
    dark_theme: bool = False
    hashed_password: Annotated[str, Field(validation_alias='password'),
                               AfterValidator(settings.password_hasher.hash)]

    @field_validator('nickname', 'contact', mode='before')  # noqa pycharm linter bug
    @classmethod
    def capitalize(cls, value: str) -> str:
        return value if value else None


# ORM schemas
class OrmSchema(BaseSchema):
    model_config = ConfigDict(from_attributes=True)


class User(OrmSchema):
    username: str
    nickname: str | None
    man: bool
    age: int
    contact: str | None
    dark_theme: bool


class Story(OrmSchema):
    title: str
    text: str
    characters: tuple[str, ...]
    genres: tuple[str, ...]

    @classmethod
    def from_db(cls, story: StoryDB) -> Self:
        """Fill Story from full db instance (with queried tags)"""
        data = {(name := col.name): getattr(story, name) for col in story.__mapper__.columns}
        tuple(map(data.pop, ('id', 'username', 'prompt', 'created_at')))

        tags = defaultdict(list)
        [tags[tag_type].append(name) for name, tag_type in story.tags]
        data |= {tag_type.category: tuple(names) for tag_type, names in tags.items()}

        return Story(**data)


# class Recommendation(BaseSchema):
#     title: str
#     text: str
#
#
# class UserPreference(OrmSchema):
#     username: str
#     story: str
#     rating: int
#     liked: str
#     disliked: str
#
#
# class Task(OrmSchema):
#     description: str
#     reward: int
#
#
# class UserTask(OrmSchema):
#     username: str
#     task_id: int
#     completed_at: datetime
