const segmenter = new Intl.Segmenter(undefined, { granularity: "grapheme" });

export function graphemes(value: string): string[] {
  return Array.from(segmenter.segment(value), (part) => part.segment);
}

export function graphemeCount(value: string): number {
  let count = 0;
  for (const _part of segmenter.segment(value)) count += 1;
  return count;
}

export function codePointCount(value: string): number {
  return Array.from(value).length;
}

export function codeUnitOffset(value: string, grapheme: number): number {
  if (grapheme <= 0) return 0;
  let index = 0;
  for (const part of segmenter.segment(value)) {
    if (index === grapheme) return part.index;
    index += 1;
  }
  return value.length;
}
