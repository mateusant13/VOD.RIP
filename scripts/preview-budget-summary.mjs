const PRIMARY_FRAME_ARM = /^(?:live(?:#\d+)?|vod|url:card(?::[1-9]\d*)?)$/;

/**
 * Return the slowest measured first frame across top-level preview arms.
 *
 * URL-card arms are numbered when more than one pinned URL is measured. Other
 * colon-delimited arm names describe subphases (buffer, hover, hold, etc.) and
 * must not be counted as another first-playable result.
 *
 * @param {Array<{arm?: string, attempted?: boolean, value?: number|null}>} results
 */
export function firstPlayableMs(results) {
  let worst = null;
  for (const result of results ?? []) {
    if (
      !result || result.attempted !== true ||
      typeof result.arm !== 'string' || !PRIMARY_FRAME_ARM.test(result.arm) ||
      typeof result.value !== 'number' || !Number.isFinite(result.value)
    ) {
      continue;
    }
    worst = worst === null ? result.value : Math.max(worst, result.value);
  }
  return worst;
}

/** Apply the declared boundary without rounding compositor timestamps. */
export function isWithinPreviewBudget(value, limitMs, inclusive = false) {
  if (
    typeof value !== 'number' || !Number.isFinite(value) ||
    typeof limitMs !== 'number' || !Number.isFinite(limitMs) || limitMs <= 0
  ) {
    return false;
  }
  return inclusive ? value <= limitMs : value < limitMs;
}
