from math import ceil
from typing import Any, NamedTuple, Literal
from logging import getLogger
from collections.abc import Callable

from fastapi import Request, HTTPException, status
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError

from app.crud import get_stories, get_user, create_user, get_count
from app.utils import settings
from app.models import StoryDB
from app.routers import (HTMLRouter, base64_to_obj, html_response, html, SessionData, redirect,
                         form, redirect_back)
from app.session import Session
from app.schemas import RegistrationForm, User
from app.database import DBAnDep
from app.neuralnet import NeuralNet


logger = getLogger(__name__)
router = HTMLRouter(root=True)
_limits = NeuralNet.limits
_error = NeuralNet.error
_page_size = settings.STORIES_PER_PAGE


class PageInfo(NamedTuple):
    data: int | Literal['...'] = '...'
    href: str = ''
    disabled: bool = True


# Page subroutines
async def _page(request: Request, session: SessionData, page: str,
                context: dict[str, Any] | None = None,
                context_user: dict[str, Callable[[User], Any]] | None = None):
    _context = {"user": (user := (item := session.item).user),
                "dark_theme": item.dark_theme,
                "stories_left": _limits[user.username] if user else 0,
                "error": _error}
    if context is not None:
        _context |= context
    if context_user is not None:
        _context |= {k: v(user) for k, v in context_user.items()}

    cookies = []
    if notifications := request.cookies.get(notifications_str := 'notifications'):
        try:
            _context |= {notifications_str: base64_to_obj(notifications)}
        except Exception as exc:
            msg = 'Извините, в процессе пересылки уведомления превратились в нечитаемый вид...'
            logger.exception(repr(exc))
            _context |= {notifications_str: (500, msg)}
        cookies.append(notifications_str)

    return html.cookie_handler(html_response(request, page, _context), session.new, cookies)


def _add_pages(start, end, page):
    return (PageInfo(i, f"/?page={i}", page == i) for i in range(start, end + 1))


# Page routes
@router.get("/")
async def main_page(request: Request, db: DBAnDep, session: html.SessionAnDep, page: int = 1):
    """TODO: rewrite get_stories to user-relevant trough recommendations"""
    # Access only exists pages
    if (total := ceil(await get_count(db, StoryDB) / _page_size)) and not 1 <= page <= total:
        return redirect_back(request, messages=[HTTPException(status.HTTP_404_NOT_FOUND,
                                                              f'Страницы {page} не существует')])

    # Pagination
    pages = [PageInfo(1, '/', page == 1)]
    if total <= 10:
        pages.extend(_add_pages(2, total, page))
    elif page < 7:
        pages.extend((*_add_pages(2, 7, page),
                      PageInfo(),
                      *_add_pages(total - 1, total, page)))
    elif total - page < 5:
        pages.extend((*_add_pages(2, 3, page),
                      PageInfo(),
                      *_add_pages(total - 5, total, page)))
    else:
        pages.extend((*_add_pages(2, 3, page),
                      PageInfo(),
                      *_add_pages(page - 1, page + 1, page),
                      PageInfo(),
                      *_add_pages(total - 1, total, page)))

    return await _page(request, session, "index.html", {
        "current_page": page,
        "pages": pages,
        "titles": await get_stories(db, StoryDB.title, order_by=StoryDB.created_at.desc(),
                                    offset=(page - 1) * _page_size)})

@router.get("/stories/{title}")
async def story_page(request: Request, session: html.SessionAnDep, story: html.GetStoryAnDep):
    return await _page(request, session, "story.html", {"title": story.title, "story": story})


# Action routes
@router.post("/register")
async def register_user(request: Request, db: DBAnDep, cookie: html.CookieAnDep,
                        registration_form: form(RegistrationForm)):
    if await get_user(db, registration_form.username):
        raise HTTPException(status.HTTP_409_CONFLICT, "Данный пользователь уже существует")

    # Create user, first attempt can be failed due to index exists in db, SQLAlchemy bug or what?
    first_attempt = True
    while True:
        try:
            user_db = await create_user(db, registration_form)
            break
        except IntegrityError:
            if first_attempt:
                first_attempt = False
                continue
            raise
    user = User.model_validate(user_db)  # noqa pycharm linter bug

    return await html.handle_user(request, db, cookie, user, messages=['Добро пожаловать!'])

@router.post("/login")
async def login_user(response: html.LoginAnDep):
    return response

@router.post("/logout")
async def logout_user(response: html.LogoutAnDep):
    return response

@router.post("/stories")
async def new_story(request: Request, story: html.NewStoryAnDep):
    return html.cookie_handler(redirect(request, f'/stories/{story.title}',
                                        messages=['Сказка создана!']))

@router.post("/toggle_theme")
async def toggle_theme(request: Request, db: DBAnDep, session: html.SessionAnDep,
                       reload: form(bool) = False, state: form(bool) = False):
    if reload:
        state = not state  # when scripts disabled - previous state was sent

    await Session.set_dark_theme(db, *session[:2], state)

    message = f'{"Тёмная" if state else "Светлая"} тема применена (для этой сессии)'
    if reload:
        return html.cookie_handler(request, session.new, messages=[message])
    else:
        return JSONResponse({'message': message})
