import type { MLAlgorithm, MLModelCreate, MLSweepCreate, WalkForwardScheme } from "./types";

/** 与后端 `app/services/walk_forward.py::MAX_WALK_FORWARD_FOLDS` 一致。 */
export const MAX_WALK_FORWARD_FOLDS = 12;

export interface MLModelFormState {
  name: string;
  algorithm: MLAlgorithm;
  featureFactorNames: string[];
  targetHorizon: number;
  universeId: number | null;
  interval: string;
  // `datetime-local` 输入(不是 formValidation.ts 里 startDate/endDate 那种
  // 纯日期)——训练/验证窗口的边界需要小时级精度,`val_start >= train_end`
  // 这条硬校验在只有日期粒度时太粗,凑不出合法的短窗口配置。
  trainStart: string;
  trainEnd: string;
  valStart: string;
  valEnd: string;
  sampleIntervalHours: number;
  walkForwardFolds: number;
  walkForwardScheme: WalkForwardScheme;
  hyperparamsText: string;

  /** 超参搜索的网格,一根轴一行。留空的行 = 这个超参不扫。 */
  gridAxes: GridAxisDraft[];
}

/** 网格里的一行:超参名 + 逗号分隔的取值。
 *
 * **不用 `Record<超参名, 取值文本>`**(回测那边的 `GridDraft` 是那么写的),
 * 因为那边的参数名来自策略的 `params_schema`、是一份已知的固定清单,而这里
 * 的名字是用户自己敲的——键还没敲完的中间状态(`alph`)在 Record 里会和
 * 敲完的那个变成两行,顺序还会跳。 */
export interface GridAxisDraft {
  name: string;
  values: string;
}

export function emptyGridAxis(): GridAxisDraft {
  return { name: "", values: "" };
}

export function emptyModelFormState(): MLModelFormState {
  return {
    name: "",
    algorithm: "ridge",
    featureFactorNames: [],
    targetHorizon: 1,
    universeId: null,
    interval: "1h",
    trainStart: "",
    trainEnd: "",
    valStart: "",
    valEnd: "",
    sampleIntervalHours: 4,
    // 默认 1 折 = 切分之前的单窗口行为,不擅自替既有用法改语义;要多折
    // 得自己挑,那是一个应该有意识做出的选择。
    walkForwardFolds: 1,
    walkForwardScheme: "expanding",
    hyperparamsText: "",
    gridAxes: [emptyGridAxis()],
  };
}

/** 纯校验函数,不碰 DOM——同 `factorEvalRequest.ts`/`formValidation.ts`
 * 的既有约定,方便直接单测每条规则,不必逐条通过渲染 + 用户交互触发。
 */
export function validateModelForm(state: MLModelFormState): Record<string, string> {
  const errors: Record<string, string> = {};

  if (state.name.trim() === "") errors.name = "必填";
  if (state.featureFactorNames.length === 0) errors.featureFactorNames = "至少选择一个特征因子";
  if (state.universeId === null) errors.universeId = "请先选择一个标的池";
  if (!Number.isInteger(state.targetHorizon) || state.targetHorizon <= 0) {
    errors.targetHorizon = "必须为正整数";
  }
  if (!Number.isInteger(state.sampleIntervalHours) || state.sampleIntervalHours <= 0) {
    errors.sampleIntervalHours = "必须为正整数";
  }

  if (state.trainStart === "") errors.trainStart = "必填";
  if (state.trainEnd === "") errors.trainEnd = "必填";
  if (state.valStart === "") errors.valStart = "必填";
  if (state.valEnd === "") errors.valEnd = "必填";

  if (state.trainStart !== "" && state.trainEnd !== "" && !(state.trainStart < state.trainEnd)) {
    errors.trainEnd = "训练集结束时间必须晚于开始时间";
  }
  if (state.valStart !== "" && state.valEnd !== "" && !(state.valStart < state.valEnd)) {
    errors.valEnd = "验证集结束时间必须晚于开始时间";
  }
  // 与后端 `MLModelCreate._windows_are_ordered` 同一条规则,提前在前端
  // 拦下——验证集不能与训练集在时间上重叠,否则模型会在看过的数据上
  // 被评估,IC 摘要数字会好看得不真实。
  if (state.trainEnd !== "" && state.valStart !== "" && state.valStart < state.trainEnd) {
    errors.valStart = "不能早于训练集结束时间——验证集不能与训练集重叠";
  }

  if (
    !Number.isInteger(state.walkForwardFolds) ||
    state.walkForwardFolds < 1 ||
    state.walkForwardFolds > MAX_WALK_FORWARD_FOLDS
  ) {
    errors.walkForwardFolds = `必须是 1 到 ${MAX_WALK_FORWARD_FOLDS} 之间的整数`;
  }

  if (state.hyperparamsText.trim() !== "") {
    try {
      const parsed: unknown = JSON.parse(state.hyperparamsText);
      if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
        errors.hyperparamsText = "必须是一个 JSON 对象,例如 {\"alpha\": 1.0}";
      }
    } catch {
      errors.hyperparamsText = "不是合法的 JSON";
    }
  }

  return errors;
}

// ----------------------------------------------------------------------
// 超参搜索的网格
// ----------------------------------------------------------------------

/** 与后端 `app/services/sweep_grid.py::MAX_SWEEP_POINTS` 一致。
 *
 * 在前端也算一遍不是不信任后端,而是**这个错误必须在按下提交之前就看见**:
 * 每个网格点都是一次完整训练(还要乘上 walk-forward 的折数),三根轴各填
 * 四档就是 64 次,填的人在填第三行时通常还没意识到组合数已经乘出去了。 */
export const MAX_SWEEP_POINTS = 64;

/** 与后端 `MLSweepCreate.grid` 的 `max_length` / 单轴 `32` 一致。 */
export const MAX_SWEEP_AXES = 8;
export const MAX_AXIS_VALUES = 32;

/** 把一个取值文本转成要发给后端的 JSON 值。
 *
 * 超参的取值类型不像回测的策略参数那样有 schema 可查(sklearn 的超参既有
 * 数值也有字符串枚举,如 `loss="squared_error"`),所以按字面量推断:能当
 * 数字读就是数字,`true`/`false`/`null` 按字面量,其余按字符串原样送出。
 * **不写成"必须加引号的 JSON"**——那会让最常见的 `0.1, 1, 10` 也要带上引号
 * 之外的心智负担,而推断在这三类之外并没有歧义空间。 */
export function parseAxisValue(token: string): string | number | boolean | null {
  if (token === "true") return true;
  if (token === "false") return false;
  if (token === "null") return null;
  const n = Number(token);
  // `Number("")` 是 0,空串在调用处已被过滤;这里再挡一次以防被单独调用。
  if (token !== "" && Number.isFinite(n)) return n;
  return token;
}

export interface GridSummary {
  /** 可直接放进请求体的网格;只含真正填了名字和取值的轴。 */
  grid: Record<string, (string | number | boolean | null)[]>;
  /** 行号 → 该行的错误。 */
  errors: Record<number, string>;
  /** 展开后的网格点数;没有任何有效轴时是 0。 */
  combinations: number;
}

export function summarizeGrid(axes: GridAxisDraft[]): GridSummary {
  const grid: Record<string, (string | number | boolean | null)[]> = {};
  const errors: Record<number, string> = {};
  const seenNames = new Set<string>();

  axes.forEach((axis, index) => {
    const name = axis.name.trim();
    const tokens = axis.values.split(",").map((t) => t.trim()).filter((t) => t !== "");

    // 整行空白 = 还没填,不是错误。一上来就亮红是最常见的误报来源。
    if (name === "" && tokens.length === 0) return;

    if (name === "") {
      errors[index] = "填了取值但没填超参名";
      return;
    }
    if (tokens.length === 0) {
      errors[index] = `超参 ${name} 没有给出任何取值`;
      return;
    }
    if (seenNames.has(name)) {
      // 后一行会静悄悄覆盖前一行(对象键唯一),用户看到的是"我填的两行
      // 怎么只生效了一行"。
      errors[index] = `超参 ${name} 填了不止一行`;
      return;
    }
    if (tokens.length > MAX_AXIS_VALUES) {
      errors[index] = `取值超过 ${MAX_AXIS_VALUES} 个`;
      return;
    }
    // 后端对重复取值是直接拒绝的(悄悄去重会让"我写了 4 个怎么只有 3 行"
    // 变成一个谜)——这里用同样的规则,让用户在本地就看到原因。
    if (new Set(tokens).size !== tokens.length) {
      errors[index] = "取值有重复";
      return;
    }

    seenNames.add(name);
    grid[name] = tokens.map(parseAxisValue);
  });

  const values = Object.values(grid);
  const combinations = values.reduce((acc, axis) => acc * axis.length, values.length > 0 ? 1 : 0);
  return { grid, errors, combinations };
}

/** 网格本身能不能提交(不含训练配置那部分的校验)。 */
export function validateGrid(summary: GridSummary): string | null {
  if (Object.keys(summary.errors).length > 0) return "网格里有非法取值";
  if (summary.combinations === 0) return "至少要给一个超参填上取值";
  if (Object.keys(summary.grid).length > MAX_SWEEP_AXES) {
    return `最多同时扫 ${MAX_SWEEP_AXES} 个超参`;
  }
  if (summary.combinations > MAX_SWEEP_POINTS) {
    return `会展开成 ${summary.combinations} 次训练,超过上限 ${MAX_SWEEP_POINTS}`;
  }
  return null;
}

export function buildSweepRequest(
  state: MLModelFormState,
  grid: GridSummary["grid"],
): MLSweepCreate {
  return { ...buildModelCreateRequest(state), grid };
}

export function buildModelCreateRequest(state: MLModelFormState): MLModelCreate {
  const hyperparams =
    state.hyperparamsText.trim() === "" ? {} : (JSON.parse(state.hyperparamsText) as Record<string, number>);
  return {
    name: state.name,
    algorithm: state.algorithm,
    feature_factor_names: state.featureFactorNames,
    target_horizon: state.targetHorizon,
    universe_id: state.universeId as number,
    interval: state.interval,
    train_start: new Date(state.trainStart).toISOString(),
    train_end: new Date(state.trainEnd).toISOString(),
    val_start: new Date(state.valStart).toISOString(),
    val_end: new Date(state.valEnd).toISOString(),
    sample_interval_hours: state.sampleIntervalHours,
    walk_forward_folds: state.walkForwardFolds,
    walk_forward_scheme: state.walkForwardScheme,
    hyperparams,
  };
}
