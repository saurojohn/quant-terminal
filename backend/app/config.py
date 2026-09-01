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
    redis_db: int = 0
    """Redis 逻辑库序号。

    **可配置是为了让测试和运行中的服务互不干扰。** Postgres 那边一直有这个
    隔离(测试跑在 `<db>_test` 上),Redis 却写死在 0 号库——于是常驻的实时
    行情采集器一边持续写 `last_trade:*`/`mark_price:*`,测试一边往同一批键上
    写夹具,**实测三条用真实 Redis 的测试因此变红**,而失败原因看起来完全
    像是代码问题。测试侧走 `tests/conftest.py` 指定的独立库号。
    """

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

    credential_encryption_key: str = "dev-insecure-credential-key-change-me-in-production"
    """加密交易所 API Key/Secret 用的密钥(实盘下单)——UX 上和 `jwt_secret`
    保持一致(任意长度的随机字符串,`openssl rand -hex 32` 即可),不要求
    用户自己生成一个 Fernet 格式要求的 32 字节 base64 密钥,`app/auth/
    credential_crypto.py` 内部会派生出真正合法的 Fernet key。

    **占位符校验不在这里做**(不同于 `jwt_secret` 按 `auth_mode` 在启动期
    校验)——这个项目绝大多数部署可能完全不用实盘功能,不该强迫每一个
    只想跑模拟盘的人也去配一个用不上的密钥才能启动。真正的校验在
    `app/auth/credential_crypto.py`,发生在"第一次真的要加密/解密点什么"
    这个时刻,而不是进程启动的时刻。
    """

    log_level: str = "INFO"

    log_format: str = "text"
    """`text`(默认,人类可读)或 `json`(结构化,给日志采集器)。

    默认保持 `text` 是刻意的:本地开发盯着终端看的时候,一行 JSON 远不如
    一行文本好读。生产部署设 `LOG_FORMAT=json` 才能按 `account_id` 之类的
    字段做结构化查询(见 `app/observability/logging.py`)。"""

    metrics_enabled: bool = True
    """是否暴露 `GET /metrics`(Prometheus 文本格式)。

    默认开启但**不带鉴权**——这个端点只吐聚合计数,不含任何订单明细/
    凭据/持仓金额,泄露风险极低,而给它加鉴权会让 Prometheus 的抓取配置
    平白复杂一截。真正的边界在部署层:`/metrics` 不该被暴露到公网,与
    数据库端口同等对待。确实需要关掉时置 false。"""

    notify_telegram_bot_token: str = ""
    notify_telegram_chat_id: str = ""
    notify_webhook_url: str = ""
    """告警通知目标(实盘 Phase 5,见 `app/observability/notify.py`)。

    三个都留空 = 关闭通知。Telegram 需要 token + chat_id 两个都填才生效;
    webhook 只要填了 URL 就发。两种可以同时开。

    **为什么这三个是必须有的**:`SUBMISSION_UNKNOWN`(可能已经在交易所成立
    了一笔我们不确定的订单)、自动调仓熔断、持仓与交易所对不上——这几件事
    发生时系统已经停下来等人介入了,而人不会一直盯着终端。只写日志等于
    "发生了但没人知道"。"""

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
        return f"redis://{self.redis_host}:{self.redis_port}/{self.redis_db}"


@lru_cache
def get_settings() -> Settings:
    return Settings()
