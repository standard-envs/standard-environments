import { expect, it } from "vitest";
import { crc32, zipStore } from "./zip";

it("crc32 matches the published check value", () => {
  expect(crc32(new TextEncoder().encode("123456789"))).toBe(0xcbf43926);
});

it("writes a store-only archive whose directory lists every file with its size and checksum", () => {
  const files = [{ name: "a.csv", content: "x,y\n1,2\n" }, { name: "m/é.json", content: "{}\n" }];
  const bytes = zipStore(files, new Date(Date.UTC(2026, 9, 14, 12, 30, 40)));
  const view = new DataView(bytes.buffer);
  const end = bytes.length - 22;
  expect(view.getUint32(end, true)).toBe(0x06054b50);
  expect(view.getUint16(end + 10, true)).toBe(2);
  let at = view.getUint32(end + 16, true);
  const decoder = new TextDecoder();
  for (const file of files) {
    expect(view.getUint32(at, true)).toBe(0x02014b50);
    const [crc, compressed, size, nameLength] = [view.getUint32(at + 16, true), view.getUint32(at + 20, true), view.getUint32(at + 24, true), view.getUint16(at + 28, true)];
    const local = view.getUint32(at + 42, true);
    expect(decoder.decode(bytes.subarray(at + 46, at + 46 + nameLength))).toBe(file.name);
    const data = new TextEncoder().encode(file.content);
    expect([compressed, size, crc]).toEqual([data.length, data.length, crc32(data)]);
    expect(view.getUint32(local, true)).toBe(0x04034b50);
    expect(decoder.decode(bytes.subarray(local + 30 + nameLength, local + 30 + nameLength + size))).toBe(file.content);
    at += 46 + nameLength;
  }
});
