import { describe, expect, it, beforeEach } from "vitest";
import { useInstrumentStore } from "./instrumentStore";

describe("useInstrumentStore", () => {
  beforeEach(() => {
    useInstrumentStore.setState({ selected: null });
  });

  it("starts with no selection", () => {
    expect(useInstrumentStore.getState().selected).toBeNull();
  });

  it("select() sets the current instrument", () => {
    useInstrumentStore.getState().select("gateio", "BTC/USDT:USDT");
    expect(useInstrumentStore.getState().selected).toEqual({ exchange: "gateio", symbol: "BTC/USDT:USDT" });
  });

  it("select() again overwrites the previous selection, it doesn't merge", () => {
    useInstrumentStore.getState().select("gateio", "BTC/USDT:USDT");
    useInstrumentStore.getState().select("binance", "ETH/USDT:USDT");
    expect(useInstrumentStore.getState().selected).toEqual({ exchange: "binance", symbol: "ETH/USDT:USDT" });
  });

  it("clear() resets the selection", () => {
    useInstrumentStore.getState().select("gateio", "BTC/USDT:USDT");
    useInstrumentStore.getState().clear();
    expect(useInstrumentStore.getState().selected).toBeNull();
  });
});
