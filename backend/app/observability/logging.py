"""结构化日志配置(实盘 Phase 5)。

**问题:** 项目里全部日志都是人类可读的格式化文本——
`logger.warning("账户 %d 实盘连接健康检查未通过: %s", account_id, reason)`。
人读没问题,机器读不了:`account_id` 埋在字符串中间,想回答"账户 51 最近
一小时发生了什么"只能靠 `grep "账户 51"`,而这个 grep 会同时匹配到 51、
510、1051。接实盘之后按账户排查问题是最高频的操作,这个成本不该由人承担。

**做法:** 保留现有全部 `logger.xxx("...%d...", value)` 调用点不动(改写
两万行代码里的每一条日志既不现实也不必要),只在**输出层**把记录序列化成
JSON,同时把 `LogRecord` 上的标准字段(logger 名、级别、模块、行号、
异常堆栈)结构化出来。调用点想附加结构化字段时用 `extra={...}`,不想附加
就什么都不用改——渐进式,不是一次性大改。

**为什么不引入 structlog:** 那需要把调用点全部改成 `log.info("event",
key=value)` 风格才能发挥价值,收益不足以支撑对全部现有日志的改写;标准库
的 `logging.Formatter` 子类能达到"输出是 JSON"这个目标,零迁移成本。

**默认仍然是人类可读格式。** 只有显式设置 `LOG_FORMAT=json` 才切到 JSON——
本地开发盯着终端看的时候,一行 JSON 远不如一行文本好读;JSON 是给生产
环境的日志采集器(Loki/ELK/CloudWatch)准备的。
"""

import json
import logging
import sys
from typing import Any

_RESERVED_RECORD_FIELDS = frozenset(
    {
        "args", "asctime", "created", "exc_info", "exc_text", "filename", "funcName",
        "levelname", "levelno", "lineno", "module", "msecs", "message", "msg", "name",
        "pathname", "process", "processName", "relativeCreated", "stack_info",
        "taskName", "thread", "threadName",
    }
)
"""`LogRecord` 自带的属性名。`extra={...}` 传进来的自定义字段会被直接挂到
record 上,与这些内建属性混在一起——序列化时要把两者分开,否则每条日志都
会带上一堆没人关心的 `relativeCreated`/`processName`。"""


class JsonFormatter(logging.Formatter):
    """把 `LogRecord` 序列化成单行 JSON。

    `message` 仍然是格式化之后的完整文本(不是原始的 `%s` 模板)——保留它
    让日志在没有专门查询工具的场合(比如 `docker logs`)依然读得懂,
    结构化字段是**附加**信息,不是替代。
    """

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "module": record.module,
            "line": record.lineno,
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        # `extra={"account_id": 51}` 这类调用点附加的字段。
        payload.update(
            {
                key: value
                for key, value in record.__dict__.items()
                if key not in _RESERVED_RECORD_FIELDS and not key.startswith("_")
            }
        )
        # `default=str` 兜住 Decimal/datetime 这类 JSON 不认识的类型——
        # 日志序列化失败不该让业务代码抛异常,退化成字符串是可接受的。
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(level: str = "INFO", fmt: str = "text") -> None:
    """配置根 logger。`fmt="json"` 切到结构化输出。

    幂等:重复调用会先清掉已有 handler,不会让同一条日志被打印多次
    (`arq` 和 `uvicorn` 都会自己动 logging 配置,这个函数可能被调用多次)。
    """
    root = logging.getLogger()
    for handler in root.handlers[:]:
        root.removeHandler(handler)

    handler = logging.StreamHandler(sys.stdout)
    if fmt == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
        )
    root.addHandler(handler)
    root.setLevel(level.upper())
