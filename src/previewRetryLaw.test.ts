/**
 * MIRROR of the Bend laws of the preview deadline/retry machine
 * (families 2, 3 and 5 of `bend_core/LAWS.bend`).
 *
 * WHY A MIRROR EXISTS. `bend_core/LAWS.bend` proves statements over a MODEL of
 * the deadline/retry machine. A proof over a model says nothing about the
 * production code unless the model is BOUND to it -- and the only binding that
 * counts is one that FAILS when the production code drifts. This file is that
 * binding: it runs the REAL production functions over the grid the laws
 * quantify and asserts the laws' statements.
 *
 * THE LAWS (verbatim from `bend_core/LAWS.bend`):
 *
 *   judge_deadline_never_fires_both:
 *       the judgement reports AT MOST ONE ceiling
 *   judge_deadline_judges_silence_by_the_first_output_time:
 *       the first-output ceiling is judged on the ARRIVAL TIME of the first
 *       byte, not on the total elapsed time
 *   judge_deadline_reports_silence_when_nothing_arrived:
 *       a stage with no output at all is reported as SILENCE, never as a
 *       wall-clock overrun (the name this law carried in its first draft --
 *       judge_deadline_reports_no_first_output_while_silent -- is gone; the
 *       model was corrected to match previewDeadlineFire, see the law's own
 *       header)
 *   retry_decides_is_the_session_silence:
 *       retry_decides(session, stalled) == session AND stalled
 *   retry_escalates_on_the_session_silence
 *   retry_does_not_escalate_on_the_session_timeout
 *   retry_does_not_escalate_on_the_playback_silence
 *   retry_attempts_reset_on_a_different_media
 *   retry_attempts_reset_on_a_fresh_failure
 *   retry_attempts_advance_on_the_same_media
 *
 * THE MODEL IN THIS FILE. `judge_deadline` and `retry_decides` are direct
 * transcriptions of the Bend models: they take the MEASUREMENTS the
 * production code computes (did output arrive, was it too late, did the
 * elapsed time reach a ceiling), never the raw clocks. The arithmetic that
 * turns milliseconds into those measurements stays in the production code, so
 * the two halves can be compared separately -- which is how the Bend model is
 * written too.
 *
 * THE WITNESSED RED (rung 5 of the ladder): each mutation named in a comment
 * below was applied to the production file and this file was watched FAILING
 * before it was accepted. The mutations are the real defects the owner
 * reported -- "the retry made it worse", "the button does nothing" -- and a
 * mirror that cannot fail is decoration.
 */
import { describe, expect, it } from 'vitest';
import {
  PREVIEW_FIRST_OUTPUT_CEILING_MS,
  PREVIEW_STAGE_TOTAL_CEILING_MS,
  classifyPreviewDeadline,
  previewDeadlineFire,
  previewDeadlineRetry,
  previewRetryAfterError,
  type PreviewRetryStage,
} from './previewRetry';

const STAGES: readonly PreviewRetryStage[] = ['session', 'playback'];

// --------------------------------------------------------------------------
// THE MODELS (transcriptions of bend_core/LAWS.bend).
// --------------------------------------------------------------------------

/** Mirrors `Fire`/`judge_deadline` in LAWS.bend. */
interface Fire {
  first: boolean;
  total: boolean;
}

/** Mirrors `judge_deadline(no_output, late, silent, total_hit)` in LAWS.bend. */
function judge_deadline(
  no_output: boolean,
  late: boolean,
  silent: boolean,
  total_hit: boolean,
): Fire {
  if (no_output) return { first: silent, total: false };
  if (late) return { first: true, total: false };
  return { first: false, total: total_hit };
}

/** Mirrors `retry_decides(session, stalled)` in LAWS.bend. */
function retry_decides(session: boolean, stalled: boolean): boolean {
  if (session) return stalled;
  return false;
}

/** Mirrors `next_attempts(same_media, was_retry, prev)` in LAWS.bend. */
function next_attempts(same_media: boolean, was_retry: boolean, prev: number): number {
  if (same_media) {
    if (was_retry) return prev + 1;
    return 0;
  }
  return 0;
}

// --------------------------------------------------------------------------
// THE PRODUCTION MEASUREMENTS -- the flags the laws quantify over, computed
// by the REAL production functions from real timestamps.
// --------------------------------------------------------------------------

/**
 * The four flags the Bend model takes, derived from the production inputs.
 * `no_output`  -- nothing arrived at all
 * `late`       -- the first output arrived at or after the silence ceiling
 * `silent`     -- the elapsed time reached the silence ceiling
 * `total_hit`  -- the elapsed time reached the total ceiling
 */
function productionFlags(
  stage: PreviewRetryStage,
  firstOutputAtMs: number | null,
  elapsedMs: number,
) {
  const firstCeiling = PREVIEW_FIRST_OUTPUT_CEILING_MS[stage];
  const totalCeiling = PREVIEW_STAGE_TOTAL_CEILING_MS[stage];
  return {
    no_output: firstOutputAtMs === null,
    late: firstOutputAtMs !== null && firstOutputAtMs >= firstCeiling,
    silent: elapsedMs >= firstCeiling,
    total_hit: elapsedMs >= totalCeiling,
  };
}

/**
 * Every REACHABLE production input, and the flags derived from it.
 *
 * The grid is built from the production INPUTS (the first-output timestamp and
 * the elapsed time), not from the flags -- a grid of flags would contain
 * combinations production can never produce (a stage with no output AND a
 * "late" first output), and a law checked against an unreachable row proves
 * nothing. Reachability is the F-6 requirement of the Bend contract: a law
 * whose premise production cannot satisfy certifies nothing.
 */
function flagGrid(stage: PreviewRetryStage) {
  const firstCeiling = PREVIEW_FIRST_OUTPUT_CEILING_MS[stage];
  const totalCeiling = PREVIEW_STAGE_TOTAL_CEILING_MS[stage];
  const inputs: Array<{ firstOutputAtMs: number | null; elapsedMs: number }> = [
    // Nothing arrived yet, at every interesting elapsed time.
    { firstOutputAtMs: null, elapsedMs: firstCeiling - 1 },
    { firstOutputAtMs: null, elapsedMs: firstCeiling },
    { firstOutputAtMs: null, elapsedMs: totalCeiling },
    { firstOutputAtMs: null, elapsedMs: totalCeiling + 1 },
    // Output arrived ON TIME.
    { firstOutputAtMs: firstCeiling - 1, elapsedMs: firstCeiling - 1 },
    { firstOutputAtMs: firstCeiling - 1, elapsedMs: firstCeiling },
    { firstOutputAtMs: firstCeiling - 1, elapsedMs: totalCeiling },
    { firstOutputAtMs: firstCeiling - 1, elapsedMs: totalCeiling + 1 },
    // Output arrived LATE (at or after the silence ceiling).
    { firstOutputAtMs: firstCeiling, elapsedMs: firstCeiling },
    { firstOutputAtMs: firstCeiling, elapsedMs: totalCeiling },
    { firstOutputAtMs: firstCeiling, elapsedMs: totalCeiling + 1 },
    { firstOutputAtMs: firstCeiling + 1, elapsedMs: totalCeiling + 1 },
  ];
  return inputs.map((i) => ({ ...i, ...productionFlags(stage, i.firstOutputAtMs, i.elapsedMs) }));
}

describe('the Bend law judge_deadline_never_fires_both', () => {
  it('the production deadline never reports two ceilings', () => {
    for (const stage of STAGES) {
      for (const g of flagGrid(stage)) {
        const fire = previewDeadlineFire(stage, g.firstOutputAtMs, g.elapsedMs);
        const isFirst = fire === 'first-output';
        const isTotal = fire === 'total';
        // The law, over the model's table.
        const modelled = judge_deadline(g.no_output, g.late, g.silent, g.total_hit);
        expect(isFirst && isTotal).toBe(false);
        expect(isFirst).toBe(modelled.first);
        expect(isTotal).toBe(modelled.total);
      }
    }
  });
});

describe('the Bend law judge_deadline_judges_silence_by_the_first_output_time', () => {
  it('a late first output is judged as silence, whatever the elapsed time', () => {
    for (const stage of STAGES) {
      const firstCeiling = PREVIEW_FIRST_OUTPUT_CEILING_MS[stage];
      const totalCeiling = PREVIEW_STAGE_TOTAL_CEILING_MS[stage];
      // MUTATION that turns this RED: make previewDeadlineFire consult the
      // elapsed time before answering (a late arrival reported as silence
      // only once the TOTAL ceiling is reached). The output arrived after the
      // silence ceiling, so the stage was silent for the whole window and the
      // caller must escalate -- whatever the wall clock says. The loop below
      // covers elapsed times on BOTH sides of the total ceiling, because
      // "whatever the elapsed time" is the law's own quantifier.
      const firstOutputAtMs = firstCeiling + 1;
      for (const elapsedMs of [
        firstCeiling + 1,
        totalCeiling - 1,
        totalCeiling,
        totalCeiling + 1,
      ]) {
        const fire = previewDeadlineFire(stage, firstOutputAtMs, elapsedMs);
        expect(fire).toBe('first-output');

        const g = productionFlags(stage, firstOutputAtMs, elapsedMs);
        const modelled = judge_deadline(g.no_output, g.late, g.silent, g.total_hit);
        expect(modelled.first).toBe(true);
      }
    }
  });

  it('a fully silent stage reports the SILENCE ceiling, and only it', () => {
    for (const stage of STAGES) {
      const firstCeiling = PREVIEW_FIRST_OUTPUT_CEILING_MS[stage];
      const totalCeiling = PREVIEW_STAGE_TOTAL_CEILING_MS[stage];
      // MUTATION that turns this RED: report 'total' for a stage that
      // produced nothing. The production contract is fail-fast on silence
      // ("fail fast or success"), and the SILENCE ceiling is the one that
      // fires -- never the wall-clock overrun, which would blame the wrong
      // thing and send the caller down the wrong retry path.
      const fire = previewDeadlineFire(stage, null, totalCeiling + 1);
      expect(fire).toBe('first-output');

      const g = productionFlags(stage, null, totalCeiling + 1);
      const modelled = judge_deadline(g.no_output, g.late, g.silent, g.total_hit);
      expect(modelled.first).toBe(true);
      expect(modelled.total).toBe(false);

      // And a silent stage that has NOT reached the silence ceiling reports
      // nothing at all -- a healthy stage trips neither ceiling.
      const healthy = previewDeadlineFire(stage, null, firstCeiling - 1);
      expect(healthy).toBeNull();
    }
  });
});

describe('the NUMERIC boundaries the model abstracts away', () => {
  // The Bend model takes the MEASUREMENTS (the flags) as arguments, so it
  // cannot prove that production computes those flags correctly. That is the
  // gap this block closes: every boundary -- one millisecond BELOW the
  // ceiling, EXACTLY on it, one above -- is exercised against the real
  // `previewDeadlineFire`, for both stages, for output arriving and for
  // output never arriving.
  it('behaves correctly immediately below, on, and above every ceiling', () => {
    for (const stage of STAGES) {
      const firstCeiling = PREVIEW_FIRST_OUTPUT_CEILING_MS[stage];
      const totalCeiling = PREVIEW_STAGE_TOTAL_CEILING_MS[stage];

      // Output NEVER arrives: the silence ceiling is the only one that can
      // fire, and it fires at the boundary, not before.
      expect(previewDeadlineFire(stage, null, firstCeiling - 1)).toBeNull();
      expect(previewDeadlineFire(stage, null, firstCeiling)).toBe('first-output');
      expect(previewDeadlineFire(stage, null, firstCeiling + 1)).toBe('first-output');

      // Output arrives EXACTLY ON the silence ceiling: that is late (the
      // ceiling is not inclusive of on-time output), so it is silence.
      expect(previewDeadlineFire(stage, firstCeiling - 1, firstCeiling)).toBeNull();
      expect(previewDeadlineFire(stage, firstCeiling, firstCeiling)).toBe('first-output');
      expect(previewDeadlineFire(stage, firstCeiling + 1, firstCeiling)).toBe('first-output');

      // Output arrives on time, and the total ceiling is reached: that is a
      // wall-clock overrun, not a silence.
      expect(previewDeadlineFire(stage, firstCeiling - 1, totalCeiling - 1)).toBeNull();
      expect(previewDeadlineFire(stage, firstCeiling - 1, totalCeiling)).toBe('total');
      expect(previewDeadlineFire(stage, firstCeiling - 1, totalCeiling + 1)).toBe('total');

      // The PREMISE the model takes as given: the silence ceiling never
      // exceeds the total ceiling, so the two deadlines stay distinguishable.
      expect(firstCeiling).toBeLessThanOrEqual(totalCeiling);
    }
  });

  it('a boundary judgement never reports two ceilings', () => {
    for (const stage of STAGES) {
      const firstCeiling = PREVIEW_FIRST_OUTPUT_CEILING_MS[stage];
      const totalCeiling = PREVIEW_STAGE_TOTAL_CEILING_MS[stage];
      const outputs: Array<number | null> = [
        null,
        firstCeiling - 1,
        firstCeiling,
        firstCeiling + 1,
        totalCeiling - 1,
        totalCeiling,
        totalCeiling + 1,
      ];
      const elapsed: number[] = [
        firstCeiling - 1,
        firstCeiling,
        firstCeiling + 1,
        totalCeiling - 1,
        totalCeiling,
        totalCeiling + 1,
      ];
      for (const firstOutputAtMs of outputs) {
        for (const elapsedMs of elapsed) {
          const fire = previewDeadlineFire(stage, firstOutputAtMs, elapsedMs);
          const modelled = judge_deadline(
            ...(({ no_output, late, silent, total_hit }) =>
              [no_output, late, silent, total_hit] as const)(
                productionFlags(stage, firstOutputAtMs, elapsedMs),
              ),
          );
          // The production result is ONE value, so it cannot report both
          // ceilings at once -- the single shape
          // `judge_deadline_never_fires_both` forbids. Asserting membership
          // (rather than "not both") states exactly that.
          expect(['first-output', 'total', null]).toContain(fire);
          // And the model agrees with production on EVERY boundary row.
          expect(fire === 'first-output').toBe(modelled.first);
          expect(fire === 'total').toBe(modelled.total);
        }
      }
    }
  });
});

describe('the Bend laws of the retry escalation', () => {
  it('retry_decides is exactly "session AND silence"', () => {
    for (const session of [true, false]) {
      for (const stalled of [true, false]) {
        const stage: PreviewRetryStage = session ? 'session' : 'playback';
        const outcome = classifyPreviewDeadline(!stalled);
        const production = previewDeadlineRetry(stage, outcome) === 'escalate-full';
        expect(production).toBe(retry_decides(session, stalled));
        expect(production).toBe(session && stalled);
      }
    }
  });

  it('a session silence escalates to a full re-run', () => {
    // MUTATION that turns this RED: escalate on every silence, or never
    // escalate. The session silence is the one case where a stage retry
    // would re-issue the request that never landed.
    expect(previewDeadlineRetry('session', 'stalled')).toBe('escalate-full');
    expect(retry_decides(true, true)).toBe(true);
  });

  it('a session timeout does NOT escalate', () => {
    // MUTATION that turns this RED: escalate on every session failure. The
    // create DID answer, so the stage can be re-run.
    expect(previewDeadlineRetry('session', 'timeout')).toBe('retry-stage');
    expect(retry_decides(true, false)).toBe(false);
  });

  it('a playback silence does NOT escalate', () => {
    // MUTATION that turns this RED: escalate on any silence. The session
    // exists, so a full re-mux makes the retry WORSE.
    expect(previewDeadlineRetry('playback', 'stalled')).toBe('retry-stage');
    expect(retry_decides(false, true)).toBe(false);
  });
});

describe('the Bend laws of the retry counter', () => {
  const URL_A = 'https://kick.com/video/123';
  const URL_B = 'https://twitch.tv/videos/987654321';

  it('a failure on a DIFFERENT media resets the counter', () => {
    // MUTATION that turns this RED: increment the counter unconditionally.
    const prev = previewRetryAfterError(null, URL_A, 'session', true);
    const next = previewRetryAfterError(prev, URL_B, 'session', true);
    expect(next.attempts).toBe(0);
    expect(next_attempts(false, true, prev.attempts)).toBe(0);
  });

  it('a FRESH failure on the same media resets the counter', () => {
    // MUTATION that turns this RED: count a manual open as a failed retry.
    const prev = previewRetryAfterError(null, URL_A, 'session', true);
    const next = previewRetryAfterError(prev, URL_A, 'session', false);
    expect(next.attempts).toBe(0);
    expect(next_attempts(true, false, prev.attempts)).toBe(0);
  });

  it('a retry of the SAME media advances the counter', () => {
    // MUTATION that turns this RED: never advance the counter. The RETRY
    // button would then repeat the same stage forever.
    const prev = previewRetryAfterError(null, URL_A, 'session', true);
    const next = previewRetryAfterError(prev, URL_A, 'session', true);
    expect(next.attempts).toBe(prev.attempts + 1);
    expect(next_attempts(true, true, prev.attempts)).toBe(prev.attempts + 1);
  });
});
