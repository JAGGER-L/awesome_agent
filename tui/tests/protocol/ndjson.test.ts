import { describe, expect, it, vi } from "vitest";

import {
  MAX_FRAME_BYTES,
  NdjsonError,
  NdjsonDecoder,
  encodeFrame,
} from "../../src/protocol/ndjson.js";

const encoder = new TextEncoder();

describe("NdjsonDecoder", () => {
  it("keeps cumulative copies linear in fragmented frame size", () => {
    const frame = encodeFrame({ text: "a".repeat(8192) });
    const decoder = new NdjsonDecoder();
    const writes = vi.spyOn(Uint8Array.prototype, "set");
    let frames: unknown[] = [];
    let copied = 0;
    try {
      for (let i = 0; i < frame.length; i += 64)
        frames = decoder.push(frame.subarray(i, i + 64));
      for (const [source] of writes.mock.calls) copied += source.length;
    } finally {
      writes.mockRestore();
    }
    expect(frames).toEqual([{ text: "a".repeat(8192) }]);
    expect(copied).toBeLessThanOrEqual(3 * frame.length);
  });
  it("never borrows a reused read buffer and decodes every byte split", () => {
    const decoder = new NdjsonDecoder();
    const byte = new Uint8Array(1);
    const results: unknown[] = [];
    for (const value of encoder.encode(
      '{"text":"中文👩‍💻"}\r\n\n{"n":2}\n{"last":true}',
    )) {
      byte[0] = value;
      results.push(...decoder.push(byte));
      byte.fill(0);
    }
    results.push(...decoder.finish());
    expect(results).toEqual([{ text: "中文👩‍💻" }, { n: 2 }, { last: true }]);
    expect(() => decoder.finish()).toThrow(NdjsonError);
    expect(() => decoder.push(byte)).toThrow(NdjsonError);
  });
  it("releases large frames before short frames, CRLF and malformed input", () => {
    const decoder = new NdjsonDecoder();
    const exact = { x: "w".repeat(MAX_FRAME_BYTES - 8) };
    const frame = encodeFrame(exact);
    const tail = encoder.encode('\n{"next":true}\r\n[]\n');
    expect(decoder.push(frame.subarray(0, 4000))).toEqual([]);
    expect(decoder.push(frame.subarray(4000, MAX_FRAME_BYTES))).toEqual([]);
    expect(decoder.push(tail)).toEqual([exact, { next: true }, []]);
    expect(() => decoder.push(encoder.encode("bad\n"))).toThrow(
      "not valid JSON",
    );
    expect(decoder.push(encoder.encode("true\n"))).toEqual([true]);
    expect(decoder.finish()).toEqual([]);
  });
  it("discards oversize fragments only to their terminator and bounds EOF", () => {
    const decoder = new NdjsonDecoder();
    decoder.push(new Uint8Array(MAX_FRAME_BYTES - 3));
    expect(() => decoder.push(encoder.encode("four"))).toThrow("exceeds");
    expect(decoder.push(encoder.encode("tail"))).toEqual([]);
    expect(decoder.push(encoder.encode("\r\n1\n2\n3"))).toEqual([1, 2]);
    expect(decoder.finish()).toEqual([3]);
    const partial = new NdjsonDecoder();
    expect(() => partial.push(new Uint8Array(MAX_FRAME_BYTES + 1))).toThrow(
      "exceeds",
    );
    expect(() => partial.finish()).toThrow("not terminated");
  });
  it("decodes split UTF-8 code points", () => {
    const decoder = new NdjsonDecoder();
    const frame = encodeFrame({ text: "😀" });
    const emojiStart = frame.indexOf(0xf0);

    expect(decoder.push(frame.slice(0, emojiStart + 2))).toEqual([]);
    expect(decoder.push(frame.slice(emojiStart + 2))).toEqual([{ text: "😀" }]);
  });

  it("decodes multiple LF/CRLF lines and ignores blank lines", () => {
    const decoder = new NdjsonDecoder();
    const bytes = encoder.encode('\n{"a":1}\r\n\r\n{"b":2}\n');

    expect(decoder.push(bytes)).toEqual([{ a: 1 }, { b: 2 }]);
    expect(decoder.finish()).toEqual([]);
  });

  it("decodes a final line at EOF", () => {
    const decoder = new NdjsonDecoder();
    expect(decoder.push(encoder.encode('{"done":true}'))).toEqual([]);
    expect(decoder.finish()).toEqual([{ done: true }]);
  });

  it("rejects malformed UTF-8 and malformed JSON", () => {
    expect(() =>
      new NdjsonDecoder().push(Uint8Array.from([0xff, 0x0a])),
    ).toThrow(NdjsonError);
    expect(() => new NdjsonDecoder().push(encoder.encode("{bad}\n"))).toThrow(
      NdjsonError,
    );
  });

  it("accepts exactly 1 MiB and rejects one byte over", () => {
    const overhead = encoder.encode('{"x":""}').byteLength;
    const exact = { x: "a".repeat(MAX_FRAME_BYTES - overhead) };
    expect(encodeFrame(exact).byteLength).toBe(MAX_FRAME_BYTES + 1);
    expect(new NdjsonDecoder().push(encodeFrame(exact))).toEqual([exact]);

    const tooLarge = { x: `${exact.x}a` };
    expect(() => encodeFrame(tooLarge)).toThrow(NdjsonError);
  });

  it("recovers its line boundary after an oversized line terminator", () => {
    const decoder = new NdjsonDecoder();
    expect(() =>
      decoder.push(encoder.encode("a".repeat(MAX_FRAME_BYTES + 1))),
    ).toThrow(NdjsonError);
    expect(decoder.push(encoder.encode('\n{"recovered":true}\n'))).toEqual([
      { recovered: true },
    ]);
  });
});

describe("encodeFrame", () => {
  it("uses compact UTF-8 JSON with one LF", () => {
    expect(new TextDecoder().decode(encodeFrame({ value: "你好" }))).toBe(
      '{"value":"你好"}\n',
    );
  });
});
