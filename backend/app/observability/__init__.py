"""可观测性基础设施(实盘 Phase 5):Prometheus 指标 + 结构化日志。

**独立成包而不是塞进 `app/services/`** —— 这一层不参与任何业务决策,
是横切关注点:`app/worker.py`、`app/live_fill_listener.py`、`app/api/` 都
会用到它,但它不该反过来依赖其中任何一个。放进 `services` 会让"服务层"
的含义变得模糊。

与内核纯度约束(AD-1)的关系:这个包**不能**被 `app/domain`/`app/engine`/
`app/factors`/`app/strategies` 引用——指标上报是 IO,内核必须保持无 IO 的
纯函数。需要统计内核里发生的事情时,由调用内核的服务层在拿到结果之后
上报,而不是让内核自己去打点。
"""
