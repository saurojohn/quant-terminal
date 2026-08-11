"""`get_current_user` 的可插拔实现(Task 32)。

单用户模式(`AUTH_MODE=single`,默认值)下直接返回 seed 出来的默认用户,
不校验任何 token——这就是"业务代码零改动"的落地方式:所有路由早就在用
`user = await seed_default_user(session)`,这里换成 `Depends()` 之后
行为完全不变。切到 `AUTH_MODE=multi` 才会真的解析 `Authorization: Bearer
<token>`,对缺失/格式错误/签名不对/过期的 token 统一返回 401。
"""

from collections.abc import AsyncIterator, Awaitable, Callable

from fastapi import Depends, Header, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import ExpiredTokenError, InvalidTokenError, decode_access_token
from app.config import Settings, get_settings
from app.models.user import User
from app.scripts.seed import seed_default_user

SessionDependency = Callable[[], AsyncIterator[AsyncSession]]


def build_current_user_dependency(
    session_dependency: SessionDependency,
) -> Callable[..., Awaitable[User]]:
    """按调用方模块自己的 `_session` 依赖生成一个绑定版的
    `get_current_user`。

    不直接在这里写死某一个全局 `_session`——项目里每个 `app/api/*.py`
    文件从 Task 21 起就各自定义了一份逻辑等价但对象不同的 `_session`,
    FastAPI 的请求内依赖缓存按函数对象本身区分,鉴权依赖如果绑死另一个
    session 来源,会导致同一个请求里业务端点和鉴权各开一条数据库连接/
    事务,行为上可能不一致。用工厂函数在每个 router 模块里生成"跟这个
    模块的业务端点共用同一个 `_session`"的鉴权依赖,比强行把 5 个路由
    模块的 `_session` 定义合并成一个共享依赖(那样连带 5 个测试文件的
    `app.dependency_overrides[_session]` 覆盖点都要跟着改)风险小得多。
    """

    async def get_current_user(
        authorization: str | None = Header(default=None),
        session: AsyncSession = Depends(session_dependency),
        settings: Settings = Depends(get_settings),
    ) -> User:
        if settings.auth_mode == "single":
            return await seed_default_user(session)

        if authorization is None or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="缺少鉴权信息")

        token = authorization.removeprefix("Bearer ").strip()
        if token == "":
            raise HTTPException(status_code=401, detail="缺少鉴权信息")

        try:
            user_id = decode_access_token(token, settings)
        except ExpiredTokenError as exc:
            raise HTTPException(status_code=401, detail="token 已过期,请重新登录") from exc
        except InvalidTokenError as exc:
            raise HTTPException(status_code=401, detail="无效的鉴权信息") from exc

        user = await session.get(User, user_id)
        if user is None:
            # token 签名/过期都没问题,但里面的用户 id 已经不存在了
            # (比如用户被删除)——同样归为"这份凭证不可信",不是 404。
            raise HTTPException(status_code=401, detail="无效的鉴权信息")
        return user

    return get_current_user
