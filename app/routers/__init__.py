from ast import literal_eval
from uuid import UUID
from types import ModuleType
from base64 import b64encode, b64decode
from typing import Iterable, Annotated, Any, overload, Literal, NamedTuple
from logging import getLogger
from functools import partial
from importlib import import_module
from collections.abc import Callable

from fastapi import FastAPI, APIRouter, Request, Response, HTTPException, status, Depends, Form
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.openapi.models import OAuthFlows, OAuthFlowPassword
from fastapi.routing import APIRoute
from fastapi.security import OAuth2, OAuth2PasswordRequestForm
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse
from fastapi.templating import Jinja2Templates
from fastapi.exception_handlers import http_exception_handler
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.crud import create_story, authenticate_user, get_story
from app.utils import settings, app_dir_path, format_exc_inline
from app.schemas import Story, User
from app.session import Session, SessionItem
from app.database import DBAnDep
from app.neuralnet import NeuralNet


__all__ = ('html_response', 'LoginFormDep', 'form', 'Message', 'Error', 'fmt_errors',
           'obj_to_base64', 'base64_to_obj', 'redirect', 'redirect_back', 'HTMLRouter',
           'SessionData', 'api', 'html', 'include_routers')
logger = getLogger(__name__)


html_response = Jinja2Templates(directory="app/templates").TemplateResponse
LoginFormDep = Annotated[OAuth2PasswordRequestForm, Depends()]


def form(form_schema):
    """Form factory for single field or whole form schema"""
    return Annotated[form_schema, Form()]


class Message(BaseModel):
    message: str


class Error(BaseModel):
    error: str


def fmt_errors(*codes: int) -> dict[int, dict[Literal['model'], type[Error]]]:
    """Format possible response codes as errors"""
    return {code: {'model': Error} for code in codes}  # noqa pycharm linter bug


def obj_to_base64(obj: object) -> str:
    return b64encode(repr(obj).encode()).decode()


def base64_to_obj[T: object](raw: str) -> T:
    return literal_eval(bytes(b64decode(raw)).decode())


def add_messages[T: Response](request: Request, response: T, *messages: str | HTTPException) -> T:
    """Add exception and/or message to cookies (for example to handling by redirected page)"""
    if messages:
        items = []
        if (raw := request.cookies.get('notifications')) is not None:
            try:
                items.extend(base64_to_obj(raw))
            except Exception as exc:
                logger.exception(repr(exc))
                items.append((status.HTTP_500_INTERNAL_SERVER_ERROR,
                              'Не удалось распознать предыдущие уведомления'))
        items.extend((0, x) if isinstance(x, str) else (x.status_code, x.detail) for x in messages)
        response.set_cookie('notifications', obj_to_base64(tuple(items)))
    return response


def redirect(request: Request, page: str, messages: Iterable[str | HTTPException] = ()
             ) -> RedirectResponse:
    """Redirect to provided page with adding messages"""
    return add_messages(request, RedirectResponse(page, status.HTTP_302_FOUND), *messages)


def redirect_back(request: Request, default: str = '/', *, log_default: bool = True,
                  messages: Iterable[str | HTTPException] = ()) -> RedirectResponse:
    """Redirect to the previous page, or to default if no referrer, with adding messages"""
    error, referrer = True, None
    if raw_referer := request.headers.get("referer"):
        if len(raw_list := raw_referer.split(settings.DOMAIN, maxsplit=1)) == 2:
            protocol, referrer = raw_list
            if protocol.endswith('://'):
                error = False
    if error:
        referrer = None
        if log_default:
            logger.error(f"Can't parse referer ({raw_referer=!r}) at url={request.url},"
                         f" redirecting to {default=!r}")
    return redirect(request, referrer or default, messages)


if _host_key := settings.HOST_HEADER:
    def _get_host(request):
        if host := request.headers.get(_host_key):
            return host
        logger.warning(f'Cannot find host by {_host_key!r} key in {request.headers=}')
        return request.client.host
else:
    def _get_host(request):
        return request.client.host


def _get_info(request: Request, exception: Exception | None = None) -> str:
    """Get request information"""
    return (f'{request.method} {request.url} from {_get_host(request)} - {request.headers}'
            + (f'\n\t {exception!r}' if exception else ''))


class HTMLRoute(APIRoute):
    def get_route_handler(self) -> Callable:
        """Wrap http exception in cookies and redirect to the previous page for handling it"""
        original_route_handler = super().get_route_handler()

        async def custom_route_handler(request: Request) -> Response:
            try:
                return await original_route_handler(request)
            except HTTPException as exc:
                logger.warning(_get_info(request, exc))
                return redirect_back(request, messages=[exc])

        return custom_route_handler


class HTMLRouter(APIRouter):
    def __init__(self, root: bool = False, hidden: bool = True, **kwargs):
        """Root routers included by root path, all HTML routers are hidden from docs by default"""
        if (route_class := kwargs.get('route_class')) is not None:
            logger.error(msg := f'{type(self).__name__} received {route_class=}, but must not')
            raise ValueError(msg)
        if (response_class := kwargs.get('response_class')) is not None:
            logger.error(msg := f'{type(self).__name__} received {response_class=}, but must not')
            raise ValueError(msg)

        self.root = root
        self.hidden = hidden
        super().__init__(route_class=HTMLRoute, default_response_class=HTMLResponse, **kwargs)


class SessionData[T: UUID](NamedTuple):
    cookie: T
    item: SessionItem
    new: T | None


class RouteHandler:
    """Session related handler for API and HTML routes with Cookies
    TODO: Must be a part of AuthenticationMiddleware

    NOTE: 1 year expires used for browser non-session cookies - fully handled at server side
    TODO: Must be deleted when cookie reloading (for example once per day) will be implemented"""
    cookie_key_base = "__Secure-session"

    CookieAnDep: type[Annotated]
    SessionAnDep: type[Annotated]
    UserAnDep: type[Annotated]

    LoginAnDep: type[Annotated]
    LogoutAnDep: type[Annotated]

    GetStoryAnDep: type[Annotated]
    NewStoryAnDep: type[Annotated]

    def __init__(self, api_login_url: str | None = None, **oauth2_kwargs):
        # Check for correct mode selection (API or HTML)
        if not (is_api := api_login_url is not None):
            api_login_url = ''
        self.is_api = is_api

        # Configure instance params
        self.cookie_key = f'{self.cookie_key_base}-{"api" if is_api else "html"}'
        _cookie_setter = partial(Response.set_cookie, key=self.cookie_key, domain=settings.DOMAIN,
                                 httponly=True, secure=True, samesite='strict')
        self._cookie_set = partial(_cookie_setter, expires=365 * 24 * 60 * 60)
        self._cookie_del = partial(_cookie_setter, expires=0, max_age=0)

        # Fill Cookie Annotated Depends
        def _cookie(request: Request) -> UUID | None:
            """FastAPI "Depends" destination to get session UUID from cookie
            Raise an error at api if not exists"""
            if not (cookie := self.cookie(request)) and is_api:
                raise HTTPException(status.HTTP_403_FORBIDDEN, "Not authenticated")
            return cookie

        self.CookieAnDep = Annotated[UUID | None, Depends(_cookie)]

        # Fill Session Annotated Depends
        async def _session(request: Request, db: DBAnDep, cookie: self.CookieAnDep) -> SessionData:
            """FastAPI "Depends" destination to get session data from cache or db"""
            return await self.session(request, db, cookie)

        self.SessionAnDep = Annotated[SessionData, Depends(_session)]

        # Fill User Annotated Depends
        class OAuth2PasswordCookie(OAuth2):
            async def __call__(self, session_data: self.SessionAnDep
                               ) -> tuple[SessionData, User]:
                """FastAPI "Depends" destination to get user from session data
                NOTE: OAuth2 Authorization header is ignored..."""
                if (user := _user(session_data)) is None:
                    raise HTTPException(status.HTTP_403_FORBIDDEN, "Not authenticated")
                return session_data, user

        _user = self.user
        flows = OAuthFlows(password=OAuthFlowPassword(tokenUrl=api_login_url))
        self.security = OAuth2PasswordCookie(flows=flows, auto_error=is_api, **oauth2_kwargs)
        self.UserAnDep = Annotated[tuple[SessionData, User], Depends(self.security)]

        # Fill Login Annotated Depends
        if is_api:
            async def _login(request: Request, db: DBAnDep, login_form: LoginFormDep,
                             response: Response):
                return await self.login_user(request, db, login_form, response)
        else:
            async def _login(request: Request, db: DBAnDep, login_form: LoginFormDep):
                return await self.login_user(request, db, login_form, messages=['С возвращением!'])

        self.LoginAnDep = Annotated[Any, Depends(_login)]  # NOTE: Cannot set Response as type

        # Fill Logout Annotated Depends
        if is_api:
            async def _logout(request: Request, db: DBAnDep, cookie: self.CookieAnDep,
                              response: Response):
                return await self.logout_user(request, db, cookie, response)
        else:
            async def _logout(request: Request, db: DBAnDep, cookie: self.CookieAnDep):
                return await self.logout_user(request, db, cookie, messages=['Всего доброго!'])

        self.LogoutAnDep = Annotated[Any, Depends(_logout)]  # NOTE: Cannot set Response as type

        # Fill Get Story Annotated Depends
        async def _get_story(db: DBAnDep, title: str) -> Story:
            if story_db := await get_story(db, title):
                return Story.from_db(story_db)
            raise HTTPException(status.HTTP_404_NOT_FOUND,
                                f"Сказка с названием {title!r} не найдена")

        self.GetStoryAnDep = Annotated[Story, Depends(_get_story)]

        # Fill New Story Annotated Depends
        async def _new_story(db: DBAnDep, fields: self.UserAnDep, prompt: form(str)) -> Story:
            story = await NeuralNet.compose_story(user := fields[1], prompt)
            try:
                await create_story(db, story, user, prompt)
            except IntegrityError as exc:
                msg = 'Что-то сломалось...'
                if (title := story.title) in exc.params:
                    msg += f' сказка с названием {title!r} уже существует, что странно...'
                raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, msg)
            return story

        self.NewStoryAnDep = Annotated[Story, Depends(_new_story)]

    def dynamic_api_init(self, api_login_url: str):
        """Provide API login url at runtime"""
        if not api_login_url:
            logger.error(msg := f'Wrong {api_login_url=} provided, must be non-empty str')
            raise ValueError(msg)
        if not self.is_api or (password := self.security.model.flows.password).tokenUrl:
            logger.error(msg := 'Must be used only when api_login_url is not exists at api init')
            raise ValueError(msg)
        password.tokenUrl = api_login_url

    def cookie(self, request: Request) -> UUID | None:
        """Get session UUID from cookie"""
        return UUID(cookie_raw) if (cookie_raw := request.cookies.get(self.cookie_key)) else None

    @staticmethod
    @overload
    async def session(request: Request, db: AsyncSession, cookie: UUID | None, *,
                      add: Literal[True] = True) -> SessionData: ...
    @staticmethod
    @overload
    async def session(request: Request, db: AsyncSession, cookie: UUID | None, *,
                      add: Literal[False] = True) -> SessionData | None: ...
    @staticmethod
    async def session(request: Request, db: AsyncSession, cookie: UUID | None, *,
                      add: bool = True) -> SessionData | None:
        """Get session data from cache or db, return created, if allowed and not exists"""
        user_agent = request.headers.get("user-agent")
        if cookie and (item := await Session.get(db, cookie, user_agent)):
            return SessionData(cookie, item, None)
        if add:
            cookie, item = Session.add_cache(user_agent)
            return SessionData(cookie, item, cookie)
        return None

    @staticmethod
    def user(session_data: SessionData) -> User | None:
        """Get user from session data, if exists"""
        return session_data.item.user

    def _check_response[T: Response](self, request_response: Request | T, **redirect_kwargs) -> T:
        if isinstance(request_response, Request):
            if self.is_api:
                logger.error(msg := 'Response must be provided in api session')
                raise ValueError(msg)
            return redirect_back(request_response, **redirect_kwargs)
        return request_response

    def cookie_handler[T: Response](self, request_response: Request | T,
                                    new_session_cookie: UUID | None = None,
                                    handled: Iterable[str] = (), **redirect_kwargs) -> T:
        """Remove handled cookies, update session cookie if needed
        TODO: Must be called in AuthenticationMiddleware, not by user!"""
        response = self._check_response(request_response, **redirect_kwargs)

        tuple(map(response.delete_cookie, handled))

        if new_session_cookie:
            self._cookie_set(response, value=str(new_session_cookie))
        return response

    async def login_user[T: Response](self, request: Request, db: AsyncSession,
                                      login_form: OAuth2PasswordRequestForm,
                                      response: T | None = None, **redirect_kwargs) -> T:
        """Authenticate user by provided credentials (login/password) and then login it"""
        cookie = self.cookie(request)
        user_db = await authenticate_user(db, login_form.username, login_form.password)
        user = User.model_validate(user_db)
        return await self.handle_user(request, db, cookie, user, response, **redirect_kwargs)

    async def handle_user[T: Response](self, request: Request, db: AsyncSession,
                                       cookie: UUID | None, user: User,
                                       response: T | None = None, **redirect_kwargs) -> T:
        """Add provided user to current session"""
        cookie, item, new = await self.session(request, db, cookie)

        # Check that user is not logged in already
        if online_user := item.user:
            if online_user != user:
                msg = f"Выделенная для {user.username} сессия уже занята другим"
                logger.error(f"{msg}: {online_user.username}")
                raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, msg)
            logger.warning(msg := f"{user.username} уже вошёл в текущей сессии")
            raise HTTPException(status.HTTP_409_CONFLICT, msg)

        # Add session with assigned user to db
        try:
            new_cookie, item = (await Session.add_db(db, user, cookie, item))
            if new_cookie == cookie and not new and not self.is_api:
                new_cookie = None
        except RuntimeError as exc:
            logger.exception(msg := f"Cессия для {user.username} не была создана")
            raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, msg) from exc

        return self.cookie_handler(response or request, new_cookie, **redirect_kwargs)

    async def logout_user[T: Response](self, request: Request, db: AsyncSession, cookie: UUID,
                                       response: T | None = None, **redirect_kwargs) -> T:
        """Remove current session if exists and with user"""
        if session := await self.session(request, db, cookie, add=False):
            if session.item.user:
                await Session.remove(db, cookie)
                response = self._check_response(response or request, **redirect_kwargs)
                self._cookie_del(response)
                return response
            raise HTTPException(status.HTTP_409_CONFLICT, "Некому выходить из текущей сессии")
        raise HTTPException(status.HTTP_409_CONFLICT, "Сессия не существует")


api = RouteHandler('')  # empty url will be filled at include_routers()
html = RouteHandler()


def add_favicon_handler(root: FastAPI | APIRouter | HTMLRouter, enabled: bool):
    """Add favicon to root path (root router or app)"""
    try:
        @root.get("/favicon.ico", include_in_schema=False)
        async def favicon():
            if enabled:
                return FileResponse(settings.STATIC_DIR / 'images/favicons/favicon.ico')
            return Response(status_code=status.HTTP_204_NO_CONTENT)
    except Exception as exc:
        logger.exception(f'Cannot add favicon route to the {root}: {exc!r}')
        return False
    return True


def include_routers(app: FastAPI, routers_dir_name: str = 'routers',
                    api_prefix: str = 'api', html_prefix: str = '',
                    root_routers: Iterable[str] = (), hidden_routers: Iterable[str] = (),
                    favicon_handler: bool = True, api_login_route_contains: str = 'login',
                    api_logout_route_contains: str = 'logout') -> dict[str, ModuleType]:
    """Dynamic import of all available routers with default settings (enough for now)
    Add exception handler for HTMLRouter if it is root! (enough for now, dive into docs needed)
    Add modified docs to handle cookies in logout route by logout button under Authorize button
    TODO: Add ordering"""
    included, html_root = {}, False
    base = f'{app_dir_path.name}.{routers_dir_name}.'
    include_router = app.include_router  # noqa pycharm linter / SQLAlchemy type hinting bug?
    favicon_handler_added = False

    api_auth = {('login', api_login_route_contains): None,
                ('logout', api_logout_route_contains): None}

    errors: list[Exception] = []

    # Add logging middleware for all routes when debug is enabled
    if settings.IS_DEBUG:
        @app.middleware("http")
        async def log_request_info(request: Request, call_next):
            logger.info(_get_info(request))
            return await call_next(request)

    # Include only not internal python modules, all must have an initialized router
    for file in (app_dir_path / routers_dir_name).iterdir():
        name, *left = file.name.rsplit('.py', maxsplit=1)
        if not left or left[0] or name.startswith('_'):
            continue

        try:
            module = import_module(base + name)

            # Fill router-specific values
            prefix, root, hidden = api_prefix, name in root_routers, name in hidden_routers
            if html_router := isinstance(router := module.router, HTMLRouter):
                prefix = html_prefix
                root = root if root else router.root
                hidden = hidden if hidden else router.hidden
                if root:
                    html_root = True

            # Prepare kwargs for api.include_router
            kwargs: dict[str, Any] = {"tags": [name]}
            if root:
                root, prefix = ' root', '/'
                if not favicon_handler_added:
                    favicon_handler_added = add_favicon_handler(router, enabled=favicon_handler)
            else:
                root, prefix = '', f'/{prefix}/{name}' if prefix else f'/{name}'
                kwargs['prefix'] = prefix

            if hidden:
                hidden = ' hidden'
                kwargs['include_in_schema'] = False
            else:
                hidden = ''

            # Dynamic fill of api login and logout paths
            if not html_router:
                for route in router.routes:
                    path = route.path
                    for (operation, contains), value in api_auth.items():
                        if contains in path:
                            if value is None:
                                api_auth[(operation, contains)] = prefix + path
                            else:
                                errors.append(ValueError(f'Several API {operation} paths found'
                                                         f' ({contains=}):'
                                                         f' {value!r} and {prefix + path!r}'))

            # Include router with prepared kwargs
            _as = f' as{hidden}{root}' if root or hidden else ''
            logger.debug(f'Including {type(router).__name__} {name!r}{_as} at {prefix}')
            include_router(router, **kwargs)
            included[name] = module
        except Exception as exc:
            logger.exception(f'Cannot include router {name!r}: {exc!r}')

    # API paths errors handling
    if errors:
        msg = 'Errors at dynamic filling of api login/logout paths occurred'
        logger.error('\n\t'.join((f'{msg}:', *map(str, errors))))
        raise ExceptionGroup(msg, errors)

    # If favicon needed but no root router found - add it to the app
    if not favicon_handler_added:
        add_favicon_handler(app, enabled=favicon_handler)

    # Add universal exception handler only if HTMLRouter is root!
    if html_root:
        @app.exception_handler(Exception)
        async def exception_handler(request: Request, exc_: Exception):
            url = request.scope.get('path') or str(request.url)
            logger.error(f'Exception at {request.method} {url!r}: {format_exc_inline(exc_)}')

            # Prepare HTTPException error, if something unexpected occurred
            if not issubclass(type(exc_), StarletteHTTPException):
                exc_ = HTTPException(500, 'Произошла внутренняя ошибка')

            # Default Starlette HTTPException handler for api route
            if (url := request.url.path)[1:].startswith(api_prefix):
                return await http_exception_handler(request, exc_)

            # Redirect back (or to main page) with error notification
            if exc_.status_code == 404:
                exc_.detail = f'Страница по адресу {url!r} не найдена'
            return redirect_back(request, messages=[exc_])

    # Check that dynamic api login and logout paths are filled
    if not all(api_auth.values()):
        ((op1, _), v1), ((op2, _), v2) = api_auth.items()
        msg = f'Wrong {op1} ({v1}) and/or {op2} ({v2}) paths after dynamic api init'
        logger.error(msg)
        raise ValueError(msg)
    api.dynamic_api_init(api_auth[('login', api_login_route_contains)])  # noqa pycharm linter bug
    api_logout_path = api_auth[('logout', api_logout_route_contains)]

    # Add modified docs route (logout js script)
    try:
        response = get_swagger_ui_html(openapi_url="/openapi.json", title="FastAPI - Swagger UI")
        html_page = response.body.decode()
        js_with_placeholder = (app_dir_path / 'swagger_ui_logout_handler.js').read_text()
        js = js_with_placeholder.replace('__LOGOUT_ROUTE__', api_logout_path, 1)  # noqa pycharm linter bug
        docs = HTMLResponse(html_page.replace("</body>", f"\n<script>\n{js}\n</script>\n</body>"))

        @app.get("/docs", include_in_schema=False)
        async def modified_docs():
            """Add cookie handling for logout button in docs with js code"""
            return docs
    except Exception as exc:
        msg = 'Cannot add modified docs'
        logger.exception(f'{msg}: {exc}')
        raise

    return included
