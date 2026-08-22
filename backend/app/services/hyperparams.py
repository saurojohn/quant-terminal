"""训练超参的提交期校验。

**此前超参是原样塞给 sklearn 的**:`Ridge(**run.hyperparams)`。写错一个字母
(`alpah=1.0`)不会在提交时被拦下,而是等 worker 真的跑到构造模型那一步才
抛 `TypeError`,把一整条 Python traceback 存进 `ml_model_runs.error`。用户
的体验是:提交、等待、回来看到任务失败、点开一堆堆栈——而这件事在提交那一
刻就已经确定会失败了。

**有效参数名直接问 sklearn 自己要**(`get_params()`),不在这里抄一份清单:
抄下来的清单会随着 sklearn 升级而悄悄过时,而过时的方向恰好是最糟的——
新版本支持的参数被我们拒掉,用户没法用,还看不出为什么。

**只校验参数名,不校验取值。** 取值的合法范围是 sklearn 自己的事(它会在
`fit` 时报出清楚的错误),而在这里复刻一份范围校验既容易写错,又会在
sklearn 放宽限制时变成假阳性。名字打错是纯粹的笔误、没有任何合理用途,
取值超范围则可能是用户在故意试探边界。
"""

from typing import Any

from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import Ridge

from app.models.ml import MLAlgorithm


class UnknownHyperparamError(ValueError):
    """超参名不是这个算法认识的。"""


def known_hyperparams(algorithm: MLAlgorithm) -> frozenset[str]:
    """这个算法接受的全部超参名,问 sklearn 要。"""
    if algorithm is MLAlgorithm.RIDGE:
        return frozenset(Ridge().get_params())
    return frozenset(HistGradientBoostingRegressor().get_params())


def _suggest(name: str, candidates: frozenset[str]) -> str | None:
    """给一个"你是不是想写…"的提示。

    只做一次编辑距离以内的匹配(改一个字母 / 多一个 / 少一个)——`alpah` →
    `alpha` 是典型的笔误形状。放得更宽会给出离谱的建议,那比不给建议更糟。
    """
    for candidate in sorted(candidates):
        if _within_one_edit(name, candidate):
            return candidate
    return None


def _within_one_edit(a: str, b: str) -> bool:
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        # 换位(alpah/alpha)在长度相等时表现为两处不同,单独放行。
        diff = [i for i, (x, y) in enumerate(zip(a, b, strict=True)) if x != y]
        if len(diff) == 1:
            return True
        return len(diff) == 2 and diff[1] == diff[0] + 1 and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]]
    longer, shorter = (a, b) if len(a) > len(b) else (b, a)
    for i in range(len(longer)):
        if longer[:i] + longer[i + 1 :] == shorter:
            return True
    return False


def validate(algorithm: MLAlgorithm, hyperparams: dict[str, Any]) -> None:
    """提交期校验。名字不认识就抛 `UnknownHyperparamError`。

    错误信息里带上"你是不是想写 X"和这个算法的全部可选项——用户提交时看到
    的应当是一句能直接照着改的话,而不是一条 sklearn 的 `TypeError`。
    """
    known = known_hyperparams(algorithm)
    unknown = sorted(set(hyperparams) - known)
    if not unknown:
        return

    parts = []
    for name in unknown:
        suggestion = _suggest(name, known)
        parts.append(f"{name!r}" + (f"(是不是想写 {suggestion!r}?)" if suggestion else ""))
    raise UnknownHyperparamError(
        f"{algorithm.value} 不认识这些超参:{'、'.join(parts)}。"
        f"可选:{', '.join(sorted(known))}"
    )


def validate_grid(algorithm: MLAlgorithm, grid: dict[str, list[Any]]) -> None:
    """网格搜索的每一根轴同样要校验。

    **网格错一个名字的代价比单次训练大得多**:一次提交会展开成几十次训练,
    每一次都会跑到构造模型那一步才失败——几十条一模一样的堆栈,而且都是在
    白白占用 worker。
    """
    validate(algorithm, dict.fromkeys(grid))
