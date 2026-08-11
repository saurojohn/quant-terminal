"""密码哈希与 JWT 签发/校验(Task 32)。纯函数,不碰数据库——鉴权层
真正"读用户""判断当前模式"的逻辑在 `dependencies.py`,这里只提供两组
底层原语:`hash_password`/`verify_password`,`create_access_token`/
`decode_access_token`。
"""

from datetime import UTC, datetime, timedelta

import bcrypt
import jwt

from app.config import Settings


class InvalidTokenError(Exception):
    """token 格式不对、签名不对、或压根不是这个 app 签发的——统一归成一类,
    调用方(鉴权依赖)不需要关心 PyJWT 内部到底抛的是哪个具体异常子类,
    只需要知道"这个 token 不可信"。
    """


class ExpiredTokenError(InvalidTokenError):
    """单独区分过期——过期是"曾经有效,现在该重新登录了",不是"伪造的
    token",两者在 401 响应里给用户的提示应该不一样。
    """


def hash_password(password: str) -> str:
    # bcrypt 硬性限制输入不能超过 72 字节,超出会直接抛异常——截断而不是
    # 让注册接口对一个"密码太长"的正常输入返回 500。
    raw = password.encode("utf-8")[:72]
    return bcrypt.hashpw(raw, bcrypt.gensalt()).decode("ascii")


def verify_password(password: str, password_hash: str) -> bool:
    raw = password.encode("utf-8")[:72]
    try:
        return bcrypt.checkpw(raw, password_hash.encode("ascii"))
    except ValueError:
        # 哈希本身格式不对(比如 seed 脚本写的哨兵值 "unset")——当作校验
        # 失败处理,不是让调用方再包一层 try/except。
        return False


def create_access_token(user_id: int, settings: Settings) -> str:
    now = datetime.now(UTC)
    payload = {
        "sub": str(user_id),
        "iat": now,
        "exp": now + timedelta(minutes=settings.jwt_expiry_minutes),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str, settings: Settings) -> int:
    """返回 token 里的 user_id。token 缺失/签名不对/过期都不在这里判断
    "该不该 401"——那是路由层的事,这里只负责"这个 token 到底解不解得开",
    统一抛 `InvalidTokenError`/`ExpiredTokenError` 两种内部异常。
    """
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
    except jwt.ExpiredSignatureError as exc:
        raise ExpiredTokenError("token 已过期") from exc
    except jwt.InvalidTokenError as exc:
        raise InvalidTokenError("token 无效") from exc

    subject = payload.get("sub")
    if subject is None:
        raise InvalidTokenError("token 缺少 sub 字段")
    try:
        return int(subject)
    except (TypeError, ValueError) as exc:
        raise InvalidTokenError("token 的 sub 字段不是合法用户 id") from exc
