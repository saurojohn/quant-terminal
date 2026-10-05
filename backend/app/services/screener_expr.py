"""选股筛选表达式:一个很小的、只认识因子和四则运算的语言(纯函数)。

**此前每个条件只能把一个因子和一个常数比。** `momentum_7 > 0.05` 写得出来,
但下面这些写不出来:

  - `momentum_7 / volatility_20 > 2`    —— 风险调整后的动量
  - `momentum_7 > momentum_20`          —— 动量在加速
  - `funding_rate * 3 > momentum_7`     —— 持仓成本吃掉了趋势
  - `(momentum_7 > 0 and rank(volatility_20) < 0.3) or funding_rate < -0.001`

前两类是量化选股里最基本的表达,第三类是这个系统特有的(永续合约的资金费
直接决定持仓成本),第四类是"两套互不相同的入场理由"——而旧的 `logic` 字段
是全局一个 and/or,`(A and B) or C` 这种形状根本表达不出来。

## 实现上的几条硬规矩

**绝不用 `eval()`。** 表达式来自用户输入,`eval` 意味着任意代码执行。这里是
一个手写的递归下降解析器,词法上只认识因子名、数字、四则运算符、比较符、
`and`/`or`/`not`、括号和 `rank(...)`——没有属性访问、没有函数调用(除了那
一个白名单)、没有下标,可利用的面为零。

**算不出来一律判为"不满足",不是"跳过这个条件"。** 与旧的筛选实现同一条
规则:某个标的缺数据时静默放行,会让"筛选"这个动作失去意义。因子缺失、
除零、非有限结果,统统返回 False。

**除零返回"不满足",不返回无穷。** 无穷会悄悄通过 `> 100` 这类条件——一个
分母恰好为 0 的标的会出现在"风险调整动量最高"的结果里,而那纯粹是它的
波动率没算出来。

**`==` 用 `math.isclose`。** 因子值是浮点数,精确相等几乎永远不成立;写
`== 0` 的人要的是"约等于 0",不是"恰好是那个二进制浮点数"。
"""

import math
import re
from dataclasses import dataclass
from typing import Literal

MAX_EXPRESSION_LENGTH = 500
"""表达式长度上限。

不是防"复杂查询",是防病态输入:几千个嵌套括号会让递归下降解析器把 Python
的栈打穿,而那是一个 500 错误而不是一句"你的表达式写错了"。
"""

MAX_DEPTH = 32
"""括号嵌套深度上限,理由同上。真实的筛选条件嵌套三四层已经很深了。"""

_TOKEN_RE = re.compile(
    r"""
    (?P<number>\d+\.?\d*(?:[eE][+-]?\d+)?)
  | (?P<name>[A-Za-z_][A-Za-z0-9_]*)
  | (?P<op><=|>=|==|!=|[<>+\-*/()])
  | (?P<space>\s+)
    """,
    re.VERBOSE,
)

_KEYWORDS = {"and", "or", "not", "rank"}
_COMPARISONS = {"<", "<=", ">", ">=", "==", "!="}


class ScreenerExprError(ValueError):
    """表达式写错了。消息面向用户,不是给开发者看的堆栈。"""


@dataclass(frozen=True)
class _Token:
    kind: Literal["number", "name", "op"]
    text: str
    position: int


def tokenize(source: str) -> list[_Token]:
    if len(source) > MAX_EXPRESSION_LENGTH:
        raise ScreenerExprError(f"表达式过长(上限 {MAX_EXPRESSION_LENGTH} 个字符)")

    tokens: list[_Token] = []
    index = 0
    while index < len(source):
        match = _TOKEN_RE.match(source, index)
        if match is None:
            raise ScreenerExprError(f"第 {index + 1} 个字符 {source[index]!r} 看不懂")
        index = match.end()
        if match.lastgroup == "space":
            continue
        if match.lastgroup == "number":
            tokens.append(_Token("number", match.group(), match.start()))
        elif match.lastgroup == "name":
            tokens.append(_Token("name", match.group(), match.start()))
        else:
            tokens.append(_Token("op", match.group(), match.start()))
    return tokens


# ----------------------------------------------------------------------
# 语法树。刻意分成"数值表达式"和"布尔表达式"两套——顶层必须是布尔,
# `momentum_7 + 1` 单独一个不是一个筛选条件,它得在解析期就被拒绝,
# 而不是在求值时得到一个说不清是什么意思的结果。
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class Number:
    value: float


@dataclass(frozen=True)
class FactorRef:
    name: str
    rank: bool = False
    """`rank(x)` 取的是横截面分位(0..1),`x` 取的是原始值。"""


@dataclass(frozen=True)
class BinaryOp:
    op: Literal["+", "-", "*", "/"]
    left: "Numeric"
    right: "Numeric"


@dataclass(frozen=True)
class Negate:
    operand: "Numeric"


Numeric = Number | FactorRef | BinaryOp | Negate


@dataclass(frozen=True)
class Comparison:
    op: str
    left: Numeric
    right: Numeric


@dataclass(frozen=True)
class Not:
    operand: "Boolean"


@dataclass(frozen=True)
class AndOr:
    op: Literal["and", "or"]
    left: "Boolean"
    right: "Boolean"


Boolean = Comparison | Not | AndOr


class _Parser:
    def __init__(self, tokens: list[_Token]) -> None:
        self.tokens = tokens
        self.index = 0
        self.depth = 0

    def _peek(self) -> _Token | None:
        return self.tokens[self.index] if self.index < len(self.tokens) else None

    def _take(self) -> _Token:
        token = self._peek()
        if token is None:
            raise ScreenerExprError("表达式在这里就结束了,后面还缺东西")
        self.index += 1
        return token

    def _expect(self, text: str) -> None:
        token = self._peek()
        if token is None or token.text != text:
            got = "结尾" if token is None else repr(token.text)
            raise ScreenerExprError(f"这里应该是 {text!r},实际是 {got}")
        self.index += 1

    def parse(self) -> Boolean:
        if not self.tokens:
            raise ScreenerExprError("表达式是空的")
        node = self._or()
        if self._peek() is not None:
            raise ScreenerExprError(f"表达式在 {self._peek().text!r} 之后还有多余内容")  # type: ignore[union-attr]
        return node

    def _or(self) -> Boolean:
        node = self._and()
        while (token := self._peek()) is not None and token.text == "or":
            self._take()
            node = AndOr("or", node, self._and())
        return node

    def _and(self) -> Boolean:
        node = self._not()
        while (token := self._peek()) is not None and token.text == "and":
            self._take()
            node = AndOr("and", node, self._not())
        return node

    def _not(self) -> Boolean:
        token = self._peek()
        if token is not None and token.text == "not":
            self._take()
            return Not(self._not())
        return self._comparison()

    def _comparison(self) -> Boolean:
        # `(A and B)` 这种括号里裹着布尔表达式的形状要先试一次——否则
        # 它会被当成数值表达式的括号,然后在里面碰到 `and` 报一个很怪的错。
        token = self._peek()
        if token is not None and token.text == "(":
            saved = self.index
            self._take()
            self._enter()
            try:
                node = self._or()
                self._expect(")")
            except ScreenerExprError:
                self.index = saved
                self.depth -= 1
            else:
                self.depth -= 1
                return node

        left = self._sum()
        token = self._peek()
        if token is None or token.text not in _COMPARISONS:
            raise ScreenerExprError(
                "筛选条件必须是一个比较(比如 `momentum_7 > 0`),"
                "单独一个数值表达式不构成条件"
            )
        op = self._take().text
        return Comparison(op, left, self._sum())

    def _enter(self) -> None:
        self.depth += 1
        if self.depth > MAX_DEPTH:
            raise ScreenerExprError(f"括号嵌套超过 {MAX_DEPTH} 层")

    def _sum(self) -> Numeric:
        node = self._product()
        while (token := self._peek()) is not None and token.text in ("+", "-"):
            # 分支里直接写字面量,而不是 `BinaryOp(op, ...)` —— 后者要靠
            # 一个 assert 去给 mypy 收窄类型,而 assert 在 -O 下会被去掉。
            if self._take().text == "+":
                node = BinaryOp("+", node, self._product())
            else:
                node = BinaryOp("-", node, self._product())
        return node

    def _product(self) -> Numeric:
        node = self._unary()
        while (token := self._peek()) is not None and token.text in ("*", "/"):
            if self._take().text == "*":
                node = BinaryOp("*", node, self._unary())
            else:
                node = BinaryOp("/", node, self._unary())
        return node

    def _unary(self) -> Numeric:
        token = self._peek()
        if token is not None and token.text == "-":
            self._take()
            return Negate(self._unary())
        return self._atom()

    def _atom(self) -> Numeric:
        token = self._take()
        if token.kind == "number":
            return Number(float(token.text))
        if token.text == "(":
            self._enter()
            node = self._sum()
            self._expect(")")
            self.depth -= 1
            return node
        if token.kind == "name":
            if token.text == "rank":
                self._expect("(")
                inner = self._take()
                if inner.kind != "name" or inner.text in _KEYWORDS:
                    raise ScreenerExprError("rank(...) 里面只能写一个因子名")
                self._expect(")")
                return FactorRef(inner.text, rank=True)
            if token.text in _KEYWORDS:
                raise ScreenerExprError(f"{token.text!r} 是关键字,不能当因子名用")
            return FactorRef(token.text)
        raise ScreenerExprError(f"这里不该出现 {token.text!r}")


def parse(source: str) -> Boolean:
    """把表达式解析成语法树。写错了抛 `ScreenerExprError`,消息给用户看。"""
    return _Parser(tokenize(source)).parse()


def referenced_factors(node: Boolean | Numeric) -> set[str]:
    """表达式里引用了哪些因子。

    调用方据此决定要算哪些因子——**尤其是 ML 因子,一次引用就是一次真的
    模型推理**,没被引用的模型不该被顺带跑一遍。
    """
    match node:
        case FactorRef(name=name):
            return {name}
        case Number():
            return set()
        case Negate(operand=operand) | Not(operand=operand):
            return referenced_factors(operand)
        case BinaryOp(left=left, right=right) | Comparison(left=left, right=right):
            return referenced_factors(left) | referenced_factors(right)
        case AndOr(left=bleft, right=bright):
            return referenced_factors(bleft) | referenced_factors(bright)
    return set()


class _Unavailable(Exception):
    """这个标的算不出这个值。内部信号,不外泄。"""


def _eval_numeric(node: Numeric, values: dict[str, tuple[float, float | None]]) -> float:
    match node:
        case Number(value=value):
            return value
        case FactorRef(name=name, rank=rank):
            entry = values.get(name)
            if entry is None:
                raise _Unavailable
            value, rank_pct = entry
            if rank:
                if rank_pct is None:
                    raise _Unavailable
                return rank_pct
            return value
        case Negate(operand=operand):
            return -_eval_numeric(operand, values)
        case BinaryOp(op=op, left=left, right=right):
            a = _eval_numeric(left, values)
            b = _eval_numeric(right, values)
            if op == "+":
                result = a + b
            elif op == "-":
                result = a - b
            elif op == "*":
                result = a * b
            else:
                # **除零判"算不出来",不返回无穷。** 无穷会悄悄通过 `> 100`
                # 这类条件,让一个分母恰好为 0 的标的出现在"风险调整动量
                # 最高"的结果里,而那纯粹是它的波动率没算出来。
                if b == 0:
                    raise _Unavailable
                result = a / b
            if not math.isfinite(result):
                raise _Unavailable
            return result
    raise _Unavailable


def _try_boolean(node: Boolean, values: dict[str, tuple[float, float | None]]) -> bool | None:
    """求值,算不出来返回 None——`and`/`or` 需要区分"假"和"不知道"。"""
    try:
        return _eval_boolean(node, values)
    except _Unavailable:
        return None


def _eval_boolean(node: Boolean, values: dict[str, tuple[float, float | None]]) -> bool:
    match node:
        case Comparison(op=op, left=left, right=right):
            a = _eval_numeric(left, values)
            b = _eval_numeric(right, values)
            if op == "<":
                return a < b
            if op == "<=":
                return a <= b
            if op == ">":
                return a > b
            if op == ">=":
                return a >= b
            if op == "==":
                return math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-12)
            return not math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-12)
        case Not(operand=operand):
            return not _eval_boolean(operand, values)
        case AndOr(op=op, left=bleft, right=bright):
            # **不做短路。** 短路会让 `A or B` 在 A 缺数据时直接判 False,
            # 哪怕 B 明明成立——而 `or` 的语义恰恰是"任一成立即可"。两边
            # 都算,各自的"算不出来"只影响自己那一半。
            left_result = _try_boolean(bleft, values)
            right_result = _try_boolean(bright, values)
            if op == "and":
                if left_result is None or right_result is None:
                    raise _Unavailable
                return left_result and right_result
            if left_result is True or right_result is True:
                return True
            if left_result is None and right_result is None:
                raise _Unavailable
            return False
    raise _Unavailable


def matches(node: Boolean, values: dict[str, tuple[float, float | None]]) -> bool:
    """这个标的满不满足表达式。

    `values` 是 `{因子名: (原始值, 横截面分位)}`。**任何算不出来的情况一律
    判为不满足**——与旧的筛选实现同一条规则:某个标的缺数据时静默放行,会让
    "筛选"这个动作失去意义。
    """
    try:
        return _eval_boolean(node, values)
    except _Unavailable:
        return False
