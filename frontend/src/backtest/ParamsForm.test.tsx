import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { ParamsForm } from "./ParamsForm";
import { defaultParamValues, isValidPeriod, validateParamValues } from "./paramFields";
import type { ParamFieldSchema } from "./types";

const SCHEMA: Record<string, ParamFieldSchema> = {
  top_n: { type: "int", default: 3, description: "做多标的数" },
  leverage: { type: "decimal", default: "1", description: "目标组合杠杆" },
  allow_short: { type: "bool", default: false, description: "是否做空" },
  weighting: { type: "weighting", default: "equal", description: "权重方案" },
  rebalance: { type: "period", default: "1d", description: "调仓周期" },
};

describe("isValidPeriod", () => {
  it.each(["1d", "4h", "30m", "1w"])("accepts %s", (v) => expect(isValidPeriod(v)).toBe(true));
  it.each(["1x", "d1", "", "1", "1dd"])("rejects %s", (v) => expect(isValidPeriod(v)).toBe(false));
});

describe("defaultParamValues", () => {
  it("pulls one value per field straight from the schema defaults", () => {
    expect(defaultParamValues(SCHEMA)).toEqual({
      top_n: 3,
      leverage: "1",
      allow_short: false,
      weighting: "equal",
      rebalance: "1d",
    });
  });

  it("produces an independent object each call — mutating one must not affect the schema", () => {
    const a = defaultParamValues(SCHEMA);
    a.top_n = 999;
    expect(SCHEMA.top_n.default).toBe(3);
  });
});

describe("validateParamValues", () => {
  it("passes for the schema's own defaults", () => {
    expect(validateParamValues(SCHEMA, defaultParamValues(SCHEMA))).toEqual({});
  });

  it("rejects a non-positive top_n", () => {
    const errors = validateParamValues(SCHEMA, { ...defaultParamValues(SCHEMA), top_n: 0 });
    expect(errors).toHaveProperty("top_n");
  });

  it("rejects a non-positive leverage", () => {
    const errors = validateParamValues(SCHEMA, { ...defaultParamValues(SCHEMA), leverage: "-2" });
    expect(errors).toHaveProperty("leverage");
  });

  it("rejects a malformed rebalance period", () => {
    const errors = validateParamValues(SCHEMA, {
      ...defaultParamValues(SCHEMA),
      rebalance: "not-a-period",
    });
    expect(errors).toHaveProperty("rebalance");
  });

  it("does not flag bool/weighting fields — any stored value is already constrained by their controls", () => {
    const errors = validateParamValues(SCHEMA, {
      ...defaultParamValues(SCHEMA),
      allow_short: true,
      weighting: "risk_parity",
    });
    expect(errors).toEqual({});
  });
});

describe("<ParamsForm />", () => {
  it("renders one labelled control per schema field", () => {
    render(
      <ParamsForm schema={SCHEMA} values={defaultParamValues(SCHEMA)} errors={{}} onChange={vi.fn()} />,
    );
    for (const name of Object.keys(SCHEMA)) {
      expect(screen.getByLabelText(name)).toBeInTheDocument();
    }
  });

  it("calls onChange with the field name and new value when an int field is edited", () => {
    const onChange = vi.fn();
    render(
      <ParamsForm schema={SCHEMA} values={defaultParamValues(SCHEMA)} errors={{}} onChange={onChange} />,
    );
    // `ParamsForm` is fully controlled and this test doesn't feed `onChange`
    // back into `values` — with `userEvent.type`, React would snap the DOM
    // back to the unchanged `value` prop between keystrokes, so a one-shot
    // `fireEvent.change` is the right tool here, not character-by-character typing.
    fireEvent.change(screen.getByLabelText("top_n"), { target: { value: "5" } });
    expect(onChange).toHaveBeenLastCalledWith("top_n", "5");
  });

  it("shows the per-field error message when one is supplied", () => {
    render(
      <ParamsForm
        schema={SCHEMA}
        values={defaultParamValues(SCHEMA)}
        errors={{ top_n: "必须为正整数" }}
        onChange={vi.fn()}
      />,
    );
    expect(screen.getByText("必须为正整数")).toBeInTheDocument();
  });

  it("renders nothing for an empty schema rather than an empty fieldset", () => {
    const { container } = render(
      <ParamsForm schema={{}} values={{}} errors={{}} onChange={vi.fn()} />,
    );
    expect(container.querySelector("fieldset")).toBeNull();
  });
});
