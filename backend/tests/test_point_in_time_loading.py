"""决策路径上的时间序列加载必须带右端界(point-in-time 纪律)的静态扫描。

`load_funding_rates` 的文档字符串把这件事说得很清楚:point-in-time 计算里
"最新"必须是**截止某个历史时刻**的最新,读到那之后的数据是**数据层面的
未来函数,比策略逻辑里的未来函数更隐蔽**——因子值和权益曲线看着完全正常,
查不出来。

`test_no_lookahead.py` 守的是**内核**那一层(策略只能通过 `ctx.history` 看
数据,那条路上没有未来)。但内核拿到什么数据,是**服务层**决定的:如果
`load_klines` 少写一个 `end=`,喂进内核的那批 bar 里就已经含着未来,内核
再纯也没用。这一层此前只靠人工 review 守着。

**做成静态扫描而不是靠 review,理由和 `test_kernel_has_no_exchange_hardcoding`
一样**:这种约束会在某次"先跑通再说"里悄悄失效,而后果要到结论荒谬时才显现。

不在决策路径上的调用(数据质量审计要看全量、图表接口要显示完整历史)通过
**在调用处写一行豁免注释**放行——把理由留在它该在的地方,而不是维护一份
会腐烂的模块白名单。
"""

import ast
import re
from pathlib import Path

APP_ROOT = Path(__file__).parent.parent / "app"

TIME_SERIES_LOADERS = frozenset(
    {
        "load_klines",
        "load_klines_for",
        "load_funding_rates",
        "load_funding_rates_for",
        "load_series",
        "load_open_interest",
        "load_open_interest_for",
    }
)
"""按时间范围返回序列的加载器。它们都接受 `end=`。"""

EXEMPTION = re.compile(r"#\s*point-in-time-exempt:\s*\S+")
"""豁免标记。**必须带理由**——`# point-in-time-exempt: 数据质量审计要看全量`。

要求写理由不是形式主义:漏 `end=` 和"这里确实该读全量"在代码上长得一模一样,
唯一能区分的是当时的意图,而意图只有写的人知道。
"""

#: 豁免注释允许出现在调用起始行往上/往下这么多行内——多行调用很常见。
EXEMPTION_SEARCH_RADIUS = 2


def _loader_calls_missing_end(path: Path) -> list[str]:
    source = path.read_text()
    lines = source.splitlines()
    tree = ast.parse(source, filename=str(path))

    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        if name not in TIME_SERIES_LOADERS:
            continue
        if any(kw.arg == "end" for kw in node.keywords):
            continue

        lo = max(0, node.lineno - 1 - EXEMPTION_SEARCH_RADIUS)
        hi = min(len(lines), (node.end_lineno or node.lineno) + EXEMPTION_SEARCH_RADIUS)
        if any(EXEMPTION.search(line) for line in lines[lo:hi]):
            continue
        offenders.append(f"第 {node.lineno} 行 {name}(...) 没有 end=,也没有豁免注释")
    return offenders


def _scanned_files() -> list[Path]:
    # 扫全部 app/,不维护"决策路径"白名单:白名单会腐烂,而豁免注释留在
    # 调用处,新增模块自动被覆盖。仓储层自身定义这些方法,跳过。
    return sorted(
        p
        for p in APP_ROOT.rglob("*.py")
        if p.name != "__init__.py" and "repositories" not in p.parts
    )


def _hits_by_loader() -> dict[str, int]:
    counts = dict.fromkeys(TIME_SERIES_LOADERS, 0)
    for path in _scanned_files():
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
                if name in counts:
                    counts[name] += 1
    return counts


def test_every_listed_loader_is_actually_found_in_the_source() -> None:
    """**逐个加载器都要扫到,不能只看总数。**

    第一版这里断言的是"总命中数 ≥ 10"。把 `load_klines`(用得最多的那个,
    12 处)在名单里拼错一个字母,其余六个加起来仍然过线,测试照样绿——
    而 `load_klines` 的所有调用从此不受任何检查。**一个只看总量的哨兵,
    正好在最重要的那一项上失明。**

    改成逐项检查:名单里的名字如果在整个 app/ 里一次都没出现,要么是拼错了,
    要么是这个加载器已经不存在了,两种都得有人来看一眼。
    """
    missing = sorted(name for name, hits in _hits_by_loader().items() if hits == 0)
    assert not missing, (
        f"这些加载器在 app/ 里一次都没被扫到:{'、'.join(missing)}。"
        "要么名字拼错了(那它的所有调用都不再受检查),要么它已经不存在了。"
    )


def test_every_time_series_load_is_bounded_or_explicitly_exempt() -> None:
    failures = {
        str(path.relative_to(APP_ROOT.parent)): found
        for path in _scanned_files()
        if (found := _loader_calls_missing_end(path))
    }
    assert not failures, (
        "以下时间序列加载没有右端界,也没有说明为什么不需要:\n"
        + "\n".join(f"  {f}:\n    " + "\n    ".join(items) for f, items in failures.items())
        + "\n\npoint-in-time 计算里「最新」必须是截止某个历史时刻的最新。"
        "\n确实需要读全量时,在调用处加一行 `# point-in-time-exempt: <理由>`。"
    )
