"""内核无交易所硬编码的静态扫描(Task 5b 验收项)。

DESIGN.md AD-2 的核心约束:**撮合内核、回测引擎、因子引擎中零交易所常量
硬编码**。维持保证金公式、合约乘数、资金费周期都必须经 `ExchangeAdapter`
获取,内核只调用不实现。

这条约束靠人工 review 守不住——它会在某次"就先写死 8 小时,回头再改"里
悄悄失效,而后果要到回测结论荒谬时才显现。所以用静态扫描把它变成一条
会响的测试。

扫描范围随内核目录的增长自动扩大(`app/engine`、`app/factors`、
`app/strategies`),新增模块无需修改本文件即可被覆盖。
"""

import ast
from pathlib import Path

import pytest

APP_ROOT = Path(__file__).parent.parent / "app"

KERNEL_PACKAGES = ("domain", "engine", "factors", "strategies")
"""内核目录。撮合、回测、因子、策略,以及它们共用的纯值对象/纯函数层
(`app/domain`)——这些是"只认协议、不认交易所"的部分。`app/domain` 曾经
不在这份名单里(代码审查发现),但 `app/engine` 大量依赖它(`margin.py`
的维持保证金分档计算、`instruments.py` 的合约规格值对象),同样受 AD-1/
AD-2 约束,漏扫是真实的覆盖缺口,不是"暂时用不到"。

`app/exchanges` 与 `app/services` 不在此列:适配器本来就该知道交易所细节,
那正是它存在的意义。
"""

FORBIDDEN_NAMES = ("gate", "gateio", "binance", "okx", "bybit", "ccxt")
"""交易所名称。内核里出现任何一个都意味着抽象泄漏了。"""

SUSPICIOUS_NUMBERS = {
    8: "资金费周期小时数(实测 Gate.io 38%、Binance 79% 的合约不是 8 小时)",
    28800: "资金费周期秒数",
    14400: "资金费周期秒数(4 小时)",
    3600: "资金费周期秒数(1 小时)",
    0.0001: "合约乘数(BTC/USDT:USDT 在 Gate.io 上的 quanto_multiplier)",
}
"""可疑的魔数。这些值只应来自 adapter,不该在内核里字面出现。"""


def kernel_files() -> list[Path]:
    files: list[Path] = []
    for package in KERNEL_PACKAGES:
        directory = APP_ROOT / package
        if directory.is_dir():
            files.extend(p for p in directory.rglob("*.py") if p.name != "__init__.py")
    return sorted(files)


def test_kernel_packages_exist() -> None:
    """守护扫描本身:内核目录若被重命名,这个测试要先响,
    否则下面的扫描会静默地无事可做,看起来永远通过。"""
    existing = [p for p in KERNEL_PACKAGES if (APP_ROOT / p).is_dir()]
    assert existing, f"内核目录都不存在,KERNEL_PACKAGES 可能已过期: {KERNEL_PACKAGES}"


def test_scan_scope_is_visible() -> None:
    """把扫描范围显式打印出来。

    内核目前是空的(Phase 3 才开始填撮合引擎)。空扫描"通过"是**正确**的,
    但它必须是**看得见的**空 —— 之前用 pytest 参数化时,空列表会让三个扫描
    静默 SKIP,看起来在跑实则什么也没查。这正是这条约束最容易失效的方式。

    Phase 3 起内核文件出现后,下面的扫描会自动覆盖,无需改动本文件。
    """
    files = kernel_files()
    print(f"\n内核扫描范围: {len(files)} 个文件")
    for path in files:
        print(f"  {path.relative_to(APP_ROOT.parent)}")
    if not files:
        print("  (内核尚未实现 —— Phase 3 起本扫描将自动生效)")


def _docstring_constant_ids(tree: ast.AST) -> set[int]:
    """字符串字面量作为"文档"而非"数据"出现的两种形态:模块/类/函数体的
    首语句(`ast.get_docstring` 认得),以及紧跟在赋值后面的"属性文档字符串"
    (`ast.get_docstring` 不认得——它只看 Module/ClassDef/FunctionDef 的首
    语句,`app/domain/enums.py` 里 `TIERED_DEDUCTION = "..."` 后面单独一行
    三引号说明文字这种写法会被漏判)。这里改成按 AST 形状统一识别:
    **任何作为独立表达式语句出现的字符串字面量都算文档**,
    不区分它是不是紧跟在第一条语句——裸字符串语句在实践里就是文档,不会
    有人真拿它当业务逻辑用。用 `id()` 记录节点本身而非按内容比较字符串:
    两处巧合写了同一段说明文字时,内容比较会漏放行其中一处。
    """
    return {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    }


def _find_exchange_names(path: Path) -> list[str]:
    """在源码中查找交易所名称——注释与文档字符串除外。

    注释里提到"Gate.io 的合约乘数"是有价值的说明;代码里出现才是问题。
    因此扫描的是 AST 中的标识符与字符串字面量,而非原始文本。
    """
    tree = ast.parse(path.read_text(), filename=str(path))
    docstring_ids = _docstring_constant_ids(tree)

    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) in docstring_ids:
                continue
            lowered = node.value.lower()
            offenders.extend(
                f"第 {node.lineno} 行字符串含 {name!r}: {node.value[:60]!r}"
                for name in FORBIDDEN_NAMES
                if name in lowered
            )
        elif isinstance(node, ast.Name | ast.Attribute):
            identifier = (node.id if isinstance(node, ast.Name) else node.attr).lower()
            offenders.extend(
                f"第 {node.lineno} 行标识符 {identifier!r} 含交易所名 {name!r}"
                for name in FORBIDDEN_NAMES
                if name in identifier
            )
    return offenders


def _find_exchange_imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(), filename=str(path))
    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            offenders.extend(
                f"第 {node.lineno} 行 import {alias.name}"
                for alias in node.names
                if any(n in alias.name.lower() for n in FORBIDDEN_NAMES)
            )
        elif isinstance(node, ast.ImportFrom) and node.module:
            module = node.module.lower()
            # 允许 from app.exchanges.base import ExchangeAdapter —— 那是协议本身。
            if module.endswith("exchanges.base"):
                continue
            offenders.extend(
                f"第 {node.lineno} 行 from {node.module} import ..."
                for n in FORBIDDEN_NAMES
                if n in module
            )
    return offenders


def _find_magic_numbers(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(), filename=str(path))
    return [
        f"第 {node.lineno} 行出现 {node.value} —— {SUSPICIOUS_NUMBERS[node.value]}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, int | float)
        and not isinstance(node.value, bool)
        and node.value in SUSPICIOUS_NUMBERS
    ]


# AD-1 要求内核是纯函数:不做 IO,不碰时钟,不碰随机源。
# 这些是"内核里出现即为违规"的模块;时钟与随机源同样禁止,因为它们会让
# 同一份输入产出不同结果,回测的可复现性直接崩掉。
IMPURE_MODULES = frozenset(
    {
        "asyncio", "httpx", "aiohttp", "requests", "socket", "urllib",
        "sqlalchemy", "asyncpg", "psycopg", "redis", "arq",
        "pathlib", "os", "sys", "io", "subprocess", "shutil", "tempfile",
        "random", "time",
    }
)
IMPURE_CALLS = frozenset({"open", "print", "input", "eval", "exec"})


def _find_impurity(path: Path) -> list[str]:
    """找出内核里的 IO / 时钟 / 随机源痕迹(AD-1:内核纯函数)。

    `datetime` 不在禁列——内核需要它做类型标注与时间算术;但 `datetime.now()`
    这类**读取当前时刻**的调用会被单独拦下,因为读时钟和读文件一样会让纯函数
    失去可复现性。
    """
    tree = ast.parse(path.read_text(), filename=str(path))
    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            offenders.extend(
                f"第 {node.lineno} 行 import {alias.name} —— 内核不得做 IO/读时钟"
                for alias in node.names
                if alias.name.split(".")[0] in IMPURE_MODULES
            )
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.module.split(".")[0] in IMPURE_MODULES:
                offenders.append(
                    f"第 {node.lineno} 行 from {node.module} import ... —— 内核不得做 IO/读时钟"
                )
        elif isinstance(node, ast.AsyncFunctionDef):
            offenders.append(f"第 {node.lineno} 行 async def {node.name} —— 内核应为同步纯函数")
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in IMPURE_CALLS:
                offenders.append(f"第 {node.lineno} 行调用 {func.id}() —— 内核不得做 IO")
            elif isinstance(func, ast.Attribute) and func.attr in ("now", "today", "utcnow"):
                offenders.append(
                    f"第 {node.lineno} 行调用 .{func.attr}() —— 内核不得读当前时刻,"
                    "时间必须由调用方传入"
                )
    return offenders


def test_kernel_is_pure() -> None:
    """**AD-1:内核为纯函数,无 IO、无时钟、无随机源。**

    这是回测与模拟盘能共用同一套内核的前提。一旦内核里出现读时钟或读数据库,
    两条路径就会各自漂移——而这正是"回测很好看、实盘对不上"的头号根因
    (DESIGN.md §2)。
    """
    failures = {
        str(path.relative_to(APP_ROOT.parent)): found
        for path in kernel_files()
        if (found := _find_impurity(path))
    }
    assert not failures, (
        "内核中出现 IO / 时钟 / 随机源:\n"
        + "\n".join(f"  {f}:\n    " + "\n    ".join(items) for f, items in failures.items())
        + "\n内核必须是纯函数(DESIGN.md AD-1)。"
    )


def test_no_exchange_name_in_kernel_source() -> None:
    """内核源码中不得出现交易所名称。"""
    failures = {
        str(path.relative_to(APP_ROOT.parent)): found
        for path in kernel_files()
        if (found := _find_exchange_names(path))
    }
    assert not failures, (
        "内核中出现交易所特定标识:\n"
        + "\n".join(f"  {f}:\n    " + "\n    ".join(items) for f, items in failures.items())
        + "\n内核必须经 ExchangeAdapter 获取这些信息(DESIGN.md AD-2)。"
    )


def test_no_exchange_import_in_kernel() -> None:
    """内核不得 import ccxt 或任何具体适配器,只能依赖协议。"""
    failures = {
        str(path.relative_to(APP_ROOT.parent)): found
        for path in kernel_files()
        if (found := _find_exchange_imports(path))
    }
    assert not failures, (
        "内核中存在交易所相关 import:\n"
        + "\n".join(f"  {f}:\n    " + "\n    ".join(items) for f, items in failures.items())
        + "\n内核只能依赖 ExchangeAdapter 协议(DESIGN.md AD-2)。"
    )


def test_no_suspicious_magic_numbers_in_kernel() -> None:
    """内核不得出现交易所参数的魔数字面量。"""
    failures = {
        str(path.relative_to(APP_ROOT.parent)): found
        for path in kernel_files()
        if (found := _find_magic_numbers(path))
    }
    assert not failures, (
        "内核中出现交易所参数魔数:\n"
        + "\n".join(f"  {f}:\n    " + "\n    ".join(items) for f, items in failures.items())
        + "\n这些值必须经 ExchangeAdapter 获取(DESIGN.md AD-2)。"
    )


class TestScannerActuallyWorks:
    """守护扫描器本身:一个永远通过的检查等于没有检查。

    内核目前是空的(Phase 3 才开始填),所以尤其需要证明——真放进去一个
    违规写法,扫描会抓到。这里调用的是**上面那几个真实的扫描函数**,
    不是复制一份逻辑;复制品测不出真实实现的 bug。
    """

    @staticmethod
    def _write(tmp_path: Path, source: str) -> Path:
        path = tmp_path / "offender.py"
        path.write_text(source)
        return path

    def test_catches_exchange_name_in_string_literal(self, tmp_path: Path) -> None:
        found = _find_exchange_names(self._write(tmp_path, 'EXCHANGE = "gateio"\n'))
        assert found and "gateio" in found[0]

    def test_catches_exchange_name_in_identifier(self, tmp_path: Path) -> None:
        source = "binance_fee = 1\nx = binance_fee\n"
        assert _find_exchange_names(self._write(tmp_path, source))

    def test_allows_exchange_name_in_docstring(self, tmp_path: Path) -> None:
        """注释里说明"Gate.io 的合约乘数"是有价值的,不该被误报。"""
        source = '"""说明 Gate.io 与 binance 的差异。"""\nVALUE = 1\n'
        assert _find_exchange_names(self._write(tmp_path, source)) == []

    def test_allows_exchange_name_in_attribute_docstring(self, tmp_path: Path) -> None:
        """代码审查发现:紧跟在赋值后面的"属性文档字符串"不是
        `ast.get_docstring` 认得的那种(module/class/function 首语句),
        `app/domain/enums.py` 里 `TIERED_DEDUCTION = "..."` 后面跟一行
        `\"\"\"分档 + 速算额,如 Binance。\"\"\"` 这种写法曾经会被误报——
        补进 `KERNEL_PACKAGES` 前先证明扫描器自己认得这种写法。"""
        source = (
            "class M:\n"
            "    A = 1\n"
            '    """如 Binance。"""\n'
        )
        assert _find_exchange_names(self._write(tmp_path, source)) == []

    def test_catches_ccxt_import(self, tmp_path: Path) -> None:
        found = _find_exchange_imports(self._write(tmp_path, "import ccxt\n"))
        assert found and "ccxt" in found[0]

    def test_catches_concrete_adapter_import(self, tmp_path: Path) -> None:
        source = "from app.exchanges.gateio import GateioAdapter\n"
        assert _find_exchange_imports(self._write(tmp_path, source))

    @pytest.mark.parametrize(
        ("source", "label"),
        [
            ("import asyncio\n", "异步 IO"),
            ("import redis\n", "缓存客户端"),
            ("from sqlalchemy import select\n", "数据库"),
            ("from pathlib import Path\n", "文件系统"),
            ("import random\n", "随机源"),
            ("async def f():\n    return 1\n", "async 函数"),
            ("x = open('a.txt')\n", "打开文件"),
            ("from datetime import datetime\nx = datetime.now()\n", "读当前时刻"),
            ("import datetime\nx = datetime.datetime.utcnow()\n", "读当前时刻(utcnow)"),
        ],
    )
    def test_purity_scanner_catches_injected_impurity(
        self, tmp_path: Path, source: str, label: str
    ) -> None:
        """**证明纯度扫描器会失败。** 九种注入缺陷逐一验证。

        一个永远通过的检查等于没有检查——Task 7 的教训(扫描器因参数化空列表
        被静默跳过)之后,每个检查器都必须自证能失败。
        """
        assert _find_impurity(self._write(tmp_path, source)), f"未能识别{label}"

    def test_purity_scanner_allows_legitimate_kernel_code(self, tmp_path: Path) -> None:
        """反向自证:合法内核代码不该被误报,否则检查器会被当成噪音关掉。"""
        source = (
            "from dataclasses import dataclass\n"
            "from decimal import Decimal\n"
            "from datetime import datetime, timedelta\n"
            "def f(ts: datetime, x: Decimal) -> Decimal:\n"
            "    return x * 2 if ts else x\n"
        )
        assert _find_impurity(self._write(tmp_path, source)) == []

    def test_allows_protocol_import(self, tmp_path: Path) -> None:
        """`from app.exchanges.base import ExchangeAdapter` 是内核**应该**做的事。"""
        source = "from app.exchanges.base import ExchangeAdapter\n"
        assert _find_exchange_imports(self._write(tmp_path, source)) == []

    def test_catches_magic_funding_interval(self, tmp_path: Path) -> None:
        found = _find_magic_numbers(self._write(tmp_path, "def hours() -> int:\n    return 8\n"))
        assert found and "资金费" in found[0]

    def test_catches_magic_contract_size(self, tmp_path: Path) -> None:
        found = _find_magic_numbers(self._write(tmp_path, "SIZE = 0.0001\n"))
        assert found and "合约乘数" in found[0]

    def test_ignores_innocuous_numbers(self, tmp_path: Path) -> None:
        assert _find_magic_numbers(self._write(tmp_path, "X = 42\nY = 3.14\n")) == []
