"""鉴权 API(Task 32):注册/登录/查当前模式/查当前用户。

`register`/`login` 在 `AUTH_MODE=single` 下也能用——不因为模式而隐藏这两个
端点,只是单用户模式下签出来的 token 没有任何接口会去校验它(见
`app/auth/dependencies.py`),纯粹无害。真正决定"要不要强制带 token"的
开关只在 `get_current_user` 这一处。
"""

from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Request
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import build_current_user_dependency
from app.auth.rate_limit import enforce_rate_limit
from app.auth.security import create_access_token, hash_password, verify_password
from app.config import Settings, get_settings
from app.db import get_session
from app.models.user import User
from app.redis_client import get_redis
from app.schemas.auth import AuthModeOut, LoginRequest, RegisterRequest, TokenResponse, UserOut

router = APIRouter(prefix="/api/auth", tags=["auth"])

LOGIN_RATE_LIMIT = (10, 300)
"""10 次 / 5 分钟,按 IP。挡脚本化撞库,不挡手滑打错密码的正常用户。"""
REGISTER_RATE_LIMIT = (5, 3600)
"""5 次 / 1 小时,按 IP——注册频率天然远低于登录,超出这个量级基本可以
认定是自动化探测(枚举已注册邮箱,或批量占用邮箱),不是真实用户在试。"""

_DUMMY_PASSWORD_HASH = hash_password("only-used-to-keep-bcrypt-timing-constant")
"""邮箱不存在时也要跑一次真的 bcrypt 比对(陪跑用的固定哈希),耗时才能
跟"邮箱存在但密码错"这条分支一致——bcrypt.checkpw 本身要几十到上百毫秒,
跳过它会让响应时间变成一个能被计时攻击利用的旁路信号,等价于暴露了
"这个邮箱是否已注册"(见本次代码审查的安全发现,login 的注释曾经声称
两种情况返回"同一句提示"就足够防枚举,但没考虑到响应时间本身也是信号)。
"""


async def _session() -> AsyncIterator[AsyncSession]:
    async with get_session() as session:
        yield session


_current_user = build_current_user_dependency(_session)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@router.get("/mode", response_model=AuthModeOut)
async def get_auth_mode(settings: Settings = Depends(get_settings)) -> AuthModeOut:
    return AuthModeOut(mode=settings.auth_mode)


@router.post("/register", response_model=TokenResponse, status_code=201)
async def register(
    body: RegisterRequest,
    request: Request,
    session: AsyncSession = Depends(_session),
    settings: Settings = Depends(get_settings),
    redis: Redis = Depends(get_redis),
) -> TokenResponse:
    await enforce_rate_limit(
        redis,
        f"auth:register:{_client_ip(request)}",
        max_attempts=REGISTER_RATE_LIMIT[0],
        window_seconds=REGISTER_RATE_LIMIT[1],
    )

    existing = await session.execute(select(User.id).where(User.email == body.email))
    if existing.scalar_one_or_none() is not None:
        # **这一句本身就会暴露邮箱是否已注册,这是刻意接受的权衡,不是
        # 疏漏。** 与 `login` 不同,注册接口天生就需要告诉用户"这个邮箱
        # 已经被占用了"——完全隐藏这条信息意味着重复注册会静默失败,
        # 对一个自用/自托管的量化终端来说,这个 UX 代价大于它防住的那点
        # 枚举风险。真正的缓解手段是上面的限流:枚举需要海量尝试,
        # 而这条路径每小时每个 IP 只放行 5 次。
        raise HTTPException(status_code=409, detail="该邮箱已注册")

    user = User(email=body.email, password_hash=hash_password(body.password))
    session.add(user)
    await session.commit()
    await session.refresh(user)

    return TokenResponse(access_token=create_access_token(user.id, settings))


@router.post("/login", response_model=TokenResponse)
async def login(
    body: LoginRequest,
    request: Request,
    session: AsyncSession = Depends(_session),
    settings: Settings = Depends(get_settings),
    redis: Redis = Depends(get_redis),
) -> TokenResponse:
    await enforce_rate_limit(
        redis,
        f"auth:login:{_client_ip(request)}",
        max_attempts=LOGIN_RATE_LIMIT[0],
        window_seconds=LOGIN_RATE_LIMIT[1],
    )

    result = await session.execute(select(User).where(User.email == body.email))
    user = result.scalar_one_or_none()
    # 邮箱不存在时也要跑一次 bcrypt 比对(对着陪跑哈希),不能靠 `and`
    # 短路跳过它——短路虽然响应内容(同一句提示)一样,但耗时不一样:
    # 真实邮箱要跑一次 bcrypt.checkpw(几十上百毫秒),不存在的邮箱如果
    # 直接短路返回,几乎是瞬时的。这个耗时差本身就是一个能被计时攻击
    # 利用的旁路信号,足以枚举出哪些邮箱已注册——发现于本次代码审查。
    password_ok = verify_password(
        body.password, user.password_hash if user is not None else _DUMMY_PASSWORD_HASH
    )
    if user is None or not password_ok:
        raise HTTPException(status_code=401, detail="邮箱或密码不正确")

    return TokenResponse(access_token=create_access_token(user.id, settings))


@router.get("/me", response_model=UserOut)
async def get_me(user: User = Depends(_current_user)) -> UserOut:
    return UserOut(id=user.id, email=user.email)
