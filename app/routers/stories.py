from fastapi import APIRouter

from app.routers import api, fmt_errors
from app.schemas import Story


router = APIRouter()


@router.get("/{title}", response_model=Story, responses=fmt_errors(404))
async def get_story(story: api.GetStoryAnDep) -> Story:
    return story


@router.post("/", response_model=Story, responses=fmt_errors(422, 425, 500, 503))
async def new_story(story: api.NewStoryAnDep) -> Story:
    return story
