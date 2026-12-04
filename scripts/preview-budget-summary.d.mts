interface PreviewMeasurement {
  arm?: string;
  attempted?: boolean;
  value?: number | null;
}

export function firstPlayableMs(
  results: readonly (PreviewMeasurement | null)[] | null | undefined,
): number | null;

export function isWithinPreviewBudget(
  value: number | null,
  limitMs: number,
  inclusive?: boolean,
): boolean;
