export const MAX_FRAME_BYTES = 1024 * 1024;

export class NdjsonError extends Error {
  constructor(message: string, options?: ErrorOptions) {
    super(message, options);
    this.name = "NdjsonError";
  }
}

const EMPTY = new Uint8Array();

export class NdjsonDecoder {
  readonly #decoder = new TextDecoder("utf-8", { fatal: true });
  #buffer = EMPTY;
  #length = 0;
  #discardingOversizedLine = false;
  #finished = false;

  push(chunk: Uint8Array): unknown[] {
    if (this.#finished) throw new NdjsonError("Decoder is already finished");
    const values: unknown[] = [];
    let offset = 0;
    while (offset < chunk.byteLength) {
      if (this.#discardingOversizedLine) {
        const terminator = chunk.indexOf(0x0a, offset);
        if (terminator === -1) return values;
        this.#discardingOversizedLine = false;
        offset = terminator + 1;
        continue;
      }

      const terminator = chunk.indexOf(0x0a, offset);
      const end = terminator === -1 ? chunk.byteLength : terminator;
      const segment = chunk.subarray(offset, end);
      if (this.#length + segment.byteLength > MAX_FRAME_BYTES) {
        this.#reset();
        this.#discardingOversizedLine = terminator === -1;
        throw new NdjsonError(`NDJSON frame exceeds ${MAX_FRAME_BYTES} bytes`);
      }
      if (terminator === -1) {
        this.#append(segment);
        return values;
      }

      // Consume complete lines synchronously. Only partial lines must own their bytes.
      let line = segment;
      if (this.#length) {
        this.#append(segment);
        line = this.#take();
      }
      const value = this.#consumeLine(line);
      if (value !== undefined) values.push(value);
      offset = terminator + 1;
    }
    return values;
  }

  finish(): unknown[] {
    if (this.#finished) throw new NdjsonError("Decoder is already finished");
    this.#finished = true;
    if (this.#discardingOversizedLine) {
      throw new NdjsonError("Oversized NDJSON frame was not terminated");
    }
    const value = this.#consumeLine(this.#take());
    return value === undefined ? [] : [value];
  }

  #append(segment: Uint8Array): void {
    const required = this.#length + segment.byteLength;
    if (required > this.#buffer.byteLength) {
      const capacity = Math.min(
        MAX_FRAME_BYTES,
        Math.max(required, 256, this.#buffer.byteLength * 2),
      );
      const grown = new Uint8Array(capacity);
      grown.set(this.#buffer.subarray(0, this.#length));
      this.#buffer = grown;
    }
    this.#buffer.set(segment, this.#length);
    this.#length = required;
  }

  #reset(): void {
    this.#buffer = EMPTY;
    this.#length = 0;
  }

  #take(): Uint8Array {
    const bytes = this.#buffer.subarray(0, this.#length);
    this.#reset();
    return bytes;
  }

  #consumeLine(bytes: Uint8Array): unknown | undefined {
    if (bytes.at(-1) === 0x0d) bytes = bytes.subarray(0, bytes.byteLength - 1);
    if (bytes.byteLength === 0) return undefined;

    let text: string;
    try {
      text = this.#decoder.decode(bytes);
    } catch (error) {
      throw new NdjsonError("NDJSON frame is not valid UTF-8", {
        cause: error,
      });
    }
    try {
      return JSON.parse(text) as unknown;
    } catch (error) {
      throw new NdjsonError("NDJSON frame is not valid JSON", { cause: error });
    }
  }
}

const encoder = new TextEncoder();

export function encodeFrame(value: Record<string, unknown>): Uint8Array {
  let json: string;
  try {
    json = JSON.stringify(value);
  } catch (error) {
    throw new NdjsonError("NDJSON value cannot be serialized", {
      cause: error,
    });
  }
  const content = encoder.encode(json);
  if (content.byteLength > MAX_FRAME_BYTES) {
    throw new NdjsonError(`NDJSON frame exceeds ${MAX_FRAME_BYTES} bytes`);
  }
  const frame = new Uint8Array(content.byteLength + 1);
  frame.set(content);
  frame[content.byteLength] = 0x0a;
  return frame;
}
