import { describe, expect, it } from "vitest";
import {
  buildUniverseRequest,
  emptyUniverseFormState,
  validateUniverseForm,
  type UniverseFormState,
} from "./universeFormValidation";

function validState(overrides: Partial<UniverseFormState> = {}): UniverseFormState {
  return {
    ...emptyUniverseFormState(),
    name: "my-universe",
    members: [{ exchange: "gateio", symbol: "BTC/USDT:USDT" }],
    ...overrides,
  };
}

describe("validateUniverseForm", () => {
  it("passes for a valid form", () => {
    expect(validateUniverseForm(validState())).toEqual({});
  });

  it("requires a name", () => {
    expect(validateUniverseForm(validState({ name: "" }))).toHaveProperty("name");
  });

  it("requires a name that is not just whitespace", () => {
    expect(validateUniverseForm(validState({ name: "   " }))).toHaveProperty("name");
  });

  it("requires at least one member", () => {
    expect(validateUniverseForm(validState({ members: [] }))).toHaveProperty("members");
  });
});

describe("buildUniverseRequest", () => {
  it("sends null description when blank", () => {
    const body = buildUniverseRequest(validState({ description: "  " }));
    expect(body.description).toBeNull();
  });

  it("carries through the description when present", () => {
    const body = buildUniverseRequest(validState({ description: "测试标的池" }));
    expect(body.description).toBe("测试标的池");
  });

  it("carries through members unchanged", () => {
    const members = [
      { exchange: "gateio", symbol: "BTC/USDT:USDT" },
      { exchange: "binance", symbol: "ETH/USDT:USDT" },
    ];
    const body = buildUniverseRequest(validState({ members }));
    expect(body.members).toEqual(members);
  });
});
