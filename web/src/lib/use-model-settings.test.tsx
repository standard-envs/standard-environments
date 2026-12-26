import { renderHook } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { useModelSettings } from "./use-model-settings";

it("awaits verification before allowing the launch to continue", async () => {
  const { result } = renderHook(() => useModelSettings());
  let resolve!: (value: boolean) => void;
  const verified = new Promise<boolean>((done) => { resolve = done; });
  result.current.register({endpointId: "studio", gatewayAlias: "muse"}, () => verified);
  const submit = vi.fn();
  const launch = result.current.save().then(submit);
  expect(submit).not.toHaveBeenCalled();
  resolve(true);
  await launch;
  expect(submit).toHaveBeenCalledOnce();
});

it("never submits after a failed save and forgets removed cards", async () => {
  const { result } = renderHook(() => useModelSettings());
  result.current.register({endpointId: "studio", gatewayAlias: "muse"}, async () => false);
  const submit = vi.fn();
  await expect(result.current.save().then(submit)).rejects.toThrow("not applied");
  expect(submit).not.toHaveBeenCalled();
  result.current.register({endpointId: "studio", gatewayAlias: "muse"}, null);
  await result.current.save();
});

it("captures the forms once when a save refreshes and registers its card again", async () => {
  const { result } = renderHook(() => useModelSettings());
  const apply = vi.fn(async () => {
    result.current.register({endpointId: "studio", gatewayAlias: "muse"}, null);
    result.current.register({endpointId: "studio", gatewayAlias: "muse"}, apply);
    return true;
  });
  result.current.register({endpointId: "studio", gatewayAlias: "muse"}, apply);
  await result.current.save();
  expect(apply).toHaveBeenCalledOnce();
});

 it("rejects competing aliases before applying any Studio settings", async () => {
  const {result} = renderHook(() => useModelSettings());
  const entry = vi.fn().mockResolvedValue(true);
  const judge = vi.fn().mockResolvedValue(true);
  result.current.register({endpointId: "studio", gatewayAlias: "muse"}, entry);
  result.current.register({endpointId: "studio", gatewayAlias: "nemotron"}, judge);
  await expect(result.current.save()).rejects.toThrow("one model at a time");
  expect(entry).not.toHaveBeenCalled();
  expect(judge).not.toHaveBeenCalled();
});

it("applies aliases on separate Studio endpoints", async () => {
  const {result} = renderHook(() => useModelSettings());
  const first = vi.fn().mockResolvedValue(true);
  const second = vi.fn().mockResolvedValue(true);
  result.current.register({endpointId: "first", gatewayAlias: "muse"}, first);
  result.current.register({endpointId: "second", gatewayAlias: "nemotron"}, second);
  await result.current.save();
  expect(first).toHaveBeenCalledOnce();
  expect(second).toHaveBeenCalledOnce();
});

it("allows different aliases on one endpoint in separate submitted groups", async () => {
  const {result} = renderHook(() => useModelSettings());
  const first = vi.fn().mockResolvedValue(true);
  const second = vi.fn().mockResolvedValue(true);
  result.current.register({endpointId: "studio", gatewayAlias: "muse"}, first);
  result.current.register({endpointId: "studio", gatewayAlias: "nemotron"}, second);
  await result.current.save([["muse"], ["nemotron"]]);
  expect(first).toHaveBeenCalledOnce();
  expect(second).toHaveBeenCalledOnce();
});

it("checks every submitted group before applying a shared judge", async () => {
  const {result} = renderHook(() => useModelSettings());
  const first = vi.fn().mockResolvedValue(true);
  const second = vi.fn().mockResolvedValue(true);
  result.current.register({endpointId: "studio", gatewayAlias: "muse"}, first);
  result.current.register({endpointId: "studio", gatewayAlias: "nemotron"}, second);
  await expect(result.current.save([["muse"], ["nemotron", "muse"]])).rejects.toThrow("one model at a time");
  expect(first).not.toHaveBeenCalled();
  expect(second).not.toHaveBeenCalled();
});

it("checks every aliased member of a grouped Studio entry against competing models", async () => {
  const { result } = renderHook(() => useModelSettings());
  const first = vi.fn().mockResolvedValue(true);
  const second = vi.fn().mockResolvedValue(true);
  result.current.register({ endpointId: "studio", gatewayAlias: "muse-v2", aliases: ["muse", "muse-v2"] }, first);
  result.current.register({ endpointId: "studio", gatewayAlias: "nemotron" }, second);
  await expect(result.current.save([["muse", "nemotron"], ["muse-v2"]])).rejects.toThrow("one model at a time");
  expect(first).not.toHaveBeenCalled();
  expect(second).not.toHaveBeenCalled();
});
