"""鉴权 API 的请求/响应模型(Task 32)。"""

from typing import Literal

from pydantic import BaseModel, EmailStr, Field


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=256)
    """`max_length` 只是防止一个远超合理密码长度的请求体在真正被
    `hash_password` 截断到 72 字节之前,先在 pydantic 校验层被廉价拒绝
    ——bcrypt 的 72 字节截断已经安全处理了正常范围内的长密码,这里不是
    在补一个正确性缺口,只是不让 pydantic 为一个不可能是真实密码的
    输入白跑内存分配。"""


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(max_length=256)


class TokenResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"


class UserOut(BaseModel):
    id: int
    email: str


class AuthModeOut(BaseModel):
    mode: Literal["single", "multi"]
    """前端据此决定要不要展示登录页——`single` 模式下所有接口本来就不
    检查 token,硬塞一个登录页只会让唯一的用户多点一次无意义的按钮。"""
