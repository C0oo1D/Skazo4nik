from fastapi import APIRouter

from app.routers import api, Message, fmt_errors


router = APIRouter()


class LoginMessage(Message):
    message: str = "Logged in"


class LogoutMessage(Message):
    message: str = "Logged out"


@router.post("/login", response_model=LoginMessage, responses=fmt_errors(403, 409))
async def login_user(_: api.LoginAnDep):
    """Fill cookies with api session at successful login"""
    return LoginMessage()

@router.post("/logout", response_model=LogoutMessage, responses=fmt_errors(409))
async def logout_user(_: api.LogoutAnDep):
    """Remove api session from cookies"""
    return LogoutMessage()
