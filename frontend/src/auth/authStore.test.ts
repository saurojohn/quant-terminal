import { describe, expect, it, beforeEach } from "vitest";
import { useAuthStore } from "./authStore";

describe("useAuthStore", () => {
  beforeEach(() => {
    useAuthStore.setState({ token: null });
  });

  it("starts with no token", () => {
    expect(useAuthStore.getState().token).toBeNull();
  });

  it("setToken() stores the token", () => {
    useAuthStore.getState().setToken("abc123");
    expect(useAuthStore.getState().token).toBe("abc123");
  });

  it("clear() resets the token to null", () => {
    useAuthStore.getState().setToken("abc123");
    useAuthStore.getState().clear();
    expect(useAuthStore.getState().token).toBeNull();
  });
});
