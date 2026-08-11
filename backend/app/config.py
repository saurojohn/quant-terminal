"""应用配置。全部从环境变量读取,提供本地开发的默认值。"""

from functools import lru_cache
from typing import Literal

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_INSECURE_JWT_SECRETS = frozenset(
    {
        "dev-insecure-secret-change-me-in-production",  # Settings.jwt_secret 自身的字段默认值
        "change-me-before-enabling-multi-user-mode",  # .env.example / docker-compose.yml 里的占位符
    }
)
"""两个已知的、明摆着写在这个仓库里的占位符——任何看过这份代码的人都知道
它们是什么。`auth_mode=multi` 时如果 `jwt_secret` 还是这两个值之一,意味着
部署时忘了改(或部署脚本有 bug),后果是用任何人都能查到的密钥签发 token,
等价于鉴权形同虚设。见本次代码审查的安全发现:这原本只是代码注释里的
警告,没有运行期强制,是"写在文档里的护栏",不是"真的挡住"。
"""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_user: str = "quant"
    postgres_password: str = "quant"
    postgres_db: str = "quant_terminal"

    redis_host: str = "localhost"
    redis_port: int = 6379

    cors_origins: list[str] = ["http://localhost:5173"]
    """允许跨域访问 API 的前端源。默认只放行 Vite 的开发端口——本项目单用户
    自用,不需要更宽的默认值;部署到其他域名时通过环境变量覆盖。"""

    auth_mode: Literal["single", "multi"] = "single"
    """单用户模式(默认)下 `get_current_user()` 直接返回 seed 出来的默认
    用户,不要求请求带 token,业务代码(路由/仓储)完全不感知这个开关——
    这是 Task 32 的核心约束:鉴权层可插拔,不是"给所有接口加个装饰器"
    那种改一次全量牵动的写法。切到 `multi` 才会真的校验 JWT 并对没带票据
    的请求返回 401。
    """

    jwt_secret: str = "dev-insecure-secret-change-me-in-production"
    """签发/校验 JWT 用的密钥——**必须**通过环境变量覆盖后再部署到任何
    多用户场景;单用户模式下不校验 token,这个值实际上不生效。
    """
    jwt_algorithm: str = "HS256"
    jwt_expiry_minutes: int = 60 * 24
    """access token 有效期,默认 24 小时——本项目没有 refresh token,
    过期后重新登录即可,单用户量化终端不需要更复杂的刷新流程。"""

    model_artifact_dir: str = "./data/ml_models"
    """训练好的 ML 模型(joblib 文件)落盘目录——项目里第一个"写本地文件"
    的用途,之前所有产出(回测结果、模拟盘成交)都是直接落 Postgres 的
    JSONB,模型权重是二进制、体积也不适合塞进 JSONB,才第一次需要这个。
    """

    @model_validator(mode="after")
    def _reject_insecure_jwt_secret_in_multi_mode(self) -> "Settings":
        """`multi` 模式下拒绝已知占位符,把"忘了改"从一次静默的安全漏洞

        变成一次启动即失败的明确报错。`single` 模式下不校验——`jwt_secret`
        在那个模式下本来就不生效(没有任何接口会去验 token),不该为了一个
        用不到的值挡住启动。
        """
        if self.auth_mode == "multi" and self.jwt_secret in _INSECURE_JWT_SECRETS:
            raise ValueError(
                "AUTH_MODE=multi 时 JWT_SECRET 不能是仓库里公开的占位符——"
                "任何人都能看到这个值,拿它就能伪造任意用户的 token。"
                "请设置一个真随机的密钥,例如: openssl rand -hex 32"
            )
        return self

    @property
    def database_url(self) -> str:
        return (
            f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def redis_url(self) -> str:
        return f"redis://{self.redis_host}:{self.redis_port}/0"


@lru_cache
def get_settings() -> Settings:
    return Settings()
