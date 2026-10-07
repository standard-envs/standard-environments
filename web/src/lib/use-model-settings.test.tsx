import { renderHook } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { useModelSettings } from "./use-model-settings";

it("awaits verification before allowing the launch to continue", async () => {
  const { result } = renderHook(() => useModelSettings());
  let resolve!: (value: boolean) => void;
  const verified = new Promise<boolean>((done) => { resolve = done; });
  result.current.register("muse", () => verified);
  const submit = vi.fn();
  const launch = result.current.save().then(submit);
  expect(submit).not.toHaveBeenCalled();
  resolve(true);
  await launch;
  expect(submit).toHaveBeenCalledOnce();
});

it("never submits after a failed save and forgets removed cards", async () => {
  const { result } = renderHook(() => useModelSettings());
  result.current.register("muse", async () => false);
  const submit = vi.fn();
  await expect(result.current.save().then(submit)).rejects.toThrow("not applied");
  expect(submit).not.toHaveBeenCalled();
  result.current.register("muse", null);
  await result.current.save();
});

it("captures the forms once when a save refreshes and registers its card again", async () => {
  const { result } = renderHook(() => useModelSettings());
  const apply = vi.fn(async () => {
    result.current.register("muse", null);
    result.current.register("muse", apply);
    return true;
  });
  result.current.register("muse", apply);
  await result.current.save();
  expect(apply).toHaveBeenCalledOnce();
});
