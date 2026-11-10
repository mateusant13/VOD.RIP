/**
 * Warm scope, measured on REAL rows.
 *
 * The 27 rows below are the newest 9 per platform of the saved channel
 * `ch_mrafykd6` ("titiltei"), copied verbatim from the captured page payload
 * (`tmp/_gateprobe/saved_channels.json`, 446 rows). Nine per platform, not
 * eight, so the slice is proven to cut the OLD end.
 *
 * Why this test exists: the planner's numbers are the owner's order —
 * the LAST 8 videos of EACH PLATFORM of EACH CHANNEL, with the same stream
 * re-published on Kick/Twitch/YouTube warmed once. A regression to
 * newest-first-of-the-merged-list silently warms one platform and starves the
 * others, which is invisible without a real multi-platform fixture.
 */
import { describe, expect, it } from 'vitest';
import { planChannelWarmUrls, type WarmPlanRow } from './previewPlayerUtils';

const ROWS: WarmPlanRow[] = [
  { platform: 'YouTube', id: 'TmI2QvpocDE', title: 'SHACO SHACO SHACO FOCADINHO !PIX', duration: 22932, created_at: '2026-10-09T19:21:45+00:00', url: 'https://www.youtube.com/watch?v=TmI2QvpocDE', content_kind: 'stream' },
  { platform: 'YouTube', id: '3q6XLP2nXJc', title: 'A MELHOR ESTRATÉGIA PRA CARREGAR O AYEL É ESSA!!', duration: 757, created_at: '2026-10-09T19:00:33+00:00', url: 'https://www.youtube.com/watch?v=3q6XLP2nXJc', content_kind: 'video' },
  { platform: 'YouTube', id: 'UK5KneqKgBE', title: 'HOJE É JOGO NOVO PRA GALERA   !PIX', duration: 30418, created_at: '2026-10-08T19:15:39+00:00', url: 'https://www.youtube.com/watch?v=UK5KneqKgBE', content_kind: 'stream' },
  { platform: 'YouTube', id: '0xbKZgz-JcI', title: 'HOJE É JOGO NOVO PRA GALERA   !PIX', duration: 29014, created_at: '2026-10-07T20:10:11+00:00', url: 'https://www.youtube.com/watch?v=0xbKZgz-JcI', content_kind: 'stream' },
  { platform: 'YouTube', id: 'N9mn7MF4isg', title: 'HOJE É VITÓRIA OU MORT3   !PIX', duration: 24969, created_at: '2026-10-06T20:05:08+00:00', url: 'https://www.youtube.com/watch?v=N9mn7MF4isg', content_kind: 'stream' },
  { platform: 'YouTube', id: '3M7P2tJTZjs', title: 'FOCADO EM SUBIR DE ELO, JOGANDO NIVEL CHALLENGER   !PIX', duration: 23671, created_at: '2026-10-02T19:12:19+00:00', url: 'https://www.youtube.com/watch?v=3M7P2tJTZjs', content_kind: 'stream' },
  { platform: 'YouTube', id: 'gufcU6_7x7Q', title: 'FOCADO EM SUBIR DE ELO, JOGANDO NIVEL CHALLENGER   !PIX', duration: 11334, created_at: '2026-10-02T08:06:18+00:00', url: 'https://www.youtube.com/watch?v=gufcU6_7x7Q', content_kind: 'stream' },
  { platform: 'YouTube', id: 'XdfQTO0SEU4', title: 'FOCADO EM SUBIR DE ELO, JOGANDO NIVEL CHALLENGER   !PIX', duration: 17867, created_at: '2026-10-01T01:00:33+00:00', url: 'https://www.youtube.com/watch?v=XdfQTO0SEU4', content_kind: 'stream' },
  { platform: 'YouTube', id: 'X4hWcnf8wfo', title: 'BOTEI O MELHOR RAMMUS DO MUNDO NO BOLSO - LORD SEMI', duration: 710, created_at: '2026-09-30T18:00:18+00:00', url: 'https://www.youtube.com/watch?v=X4hWcnf8wfo', content_kind: 'video' },
  { platform: 'Twitch', id: '2870808487', title: 'EDITA LEGAL VIRA', duration: 2061, created_at: '2026-09-10T23:40:20Z', url: 'https://www.twitch.tv/videos/2870808487', content_kind: 'vod' },
  { platform: 'Twitch', id: '2870803412', title: 'ATUALMENTE A BUILD MAIS FORTE PARA SHACO', duration: 1743, created_at: '2026-09-10T23:33:38Z', url: 'https://www.twitch.tv/videos/2870803412', content_kind: 'vod' },
  { platform: 'Twitch', id: '2870799841', title: 'GANHANDO DO JAYCE QUE DEU GHOST', duration: 2618, created_at: '2026-09-10T23:29:33Z', url: 'https://www.twitch.tv/videos/2870799841', content_kind: 'vod' },
  { platform: 'Twitch', id: '2870784262', title: 'aplicando no lord semi', duration: 1981, created_at: '2026-09-10T23:08:39Z', url: 'https://www.twitch.tv/videos/2870784262', content_kind: 'vod' },
  { platform: 'Twitch', id: '2870313229', title: 'TA NA HORA DE RECUPERAR A DIGNIDADE E PEGAR CHALLENGER !PIX', duration: 27933, created_at: '2026-09-10T11:57:23Z', url: 'https://www.twitch.tv/videos/2870313229', content_kind: 'vod' },
  { platform: 'Twitch', id: '2869572073', title: 'TA NA HORA DE RECUPERAR A DIGNIDADE E PEGAR CHALLENGER !PIX', duration: 18585, created_at: '2026-09-09T14:58:15Z', url: 'https://www.twitch.tv/videos/2869572073', content_kind: 'vod' },
  { platform: 'Twitch', id: '2869569150', title: 'TITI VS GRAGOLANDIA', duration: 1345, created_at: '2026-09-09T14:53:50Z', url: 'https://www.twitch.tv/videos/2869569150', content_kind: 'vod' },
  { platform: 'Twitch', id: '2869562646', title: 'Destaque: TA NA HORA DE RECUPERAR A DIGNIDADE E PEGAR CHALLENGER !PIX', duration: 1388, created_at: '2026-09-09T14:42:34Z', url: 'https://www.twitch.tv/videos/2869562646', content_kind: 'vod' },
  { platform: 'Twitch', id: '2869560388', title: 'Destaque: TA NA HORA DE RECUPERAR A DIGNIDADE E PEGAR CHALLENGER !PIX', duration: 1242, created_at: '2026-09-09T14:38:15Z', url: 'https://www.twitch.tv/videos/2869560388', content_kind: 'vod' },
  { platform: 'Kick', id: 'a2ff047a-ec53-454c-8ae3-f4f57000dfca', title: 'SHACO SHACO SHACO FOCADINHO !PIX', duration: 22929, created_at: '2026-10-09T12:43:23Z', url: 'https://kick.com/titiltei/videos/a2ff047a-ec53-454c-8ae3-f4f57000dfca', content_kind: 'vod' },
  { platform: 'Kick', id: '80d0d89f-ab8b-46ad-b236-e1fd6573cdfb', title: 'HOJE É JOGO NOVO PRA GALERA  !PIX', duration: 30415, created_at: '2026-10-08T10:22:25Z', url: 'https://kick.com/titiltei/videos/80d0d89f-ab8b-46ad-b236-e1fd6573cdfb', content_kind: 'vod' },
  { platform: 'Kick', id: 'a3051d3e-ed3d-4fdb-b816-cf82960b717f', title: 'HOJE É JOGO NOVO PRA GALERA  !PIX', duration: 29042, created_at: '2026-10-07T11:44:28Z', url: 'https://kick.com/titiltei/videos/a3051d3e-ed3d-4fdb-b816-cf82960b717f', content_kind: 'vod' },
  { platform: 'Kick', id: '5fc14a55-1efd-473b-a423-4ecef500f8ab', title: 'HOJE É VITÓRIA OU MORT3  !PIX', duration: 24969, created_at: '2026-10-06T12:51:25Z', url: 'https://kick.com/titiltei/videos/5fc14a55-1efd-473b-a423-4ecef500f8ab', content_kind: 'vod' },
  { platform: 'Kick', id: 'e888b9fb-1e7c-4c1e-86bd-def269ca0ae1', title: 'FOCADO EM SUBIR DE ELO, JOGANDO NIVEL CHALLENGER  !PIX', duration: 23676, created_at: '2026-10-02T12:16:28Z', url: 'https://kick.com/titiltei/videos/e888b9fb-1e7c-4c1e-86bd-def269ca0ae1', content_kind: 'vod' },
  { platform: 'Kick', id: '4e037654-5cab-4abf-b264-43c6acfe2c9f', title: 'FOCADO EM SUBIR DE ELO, JOGANDO NIVEL CHALLENGER  !PIX', duration: 11335, created_at: '2026-10-01T16:48:03Z', url: 'https://kick.com/titiltei/videos/4e037654-5cab-4abf-b264-43c6acfe2c9f', content_kind: 'vod' },
  { platform: 'Kick', id: '2a837151-fd71-4234-a4c4-828c07561dfd', title: 'FOCADO EM SUBIR DE ELO, JOGANDO NIVEL CHALLENGER  !PIX', duration: 17868, created_at: '2026-09-30T19:38:53Z', url: 'https://kick.com/titiltei/videos/2a837151-fd71-4234-a4c4-828c07561dfd', content_kind: 'vod' },
  { platform: 'Kick', id: 'd2f9aacc-cc1d-45ec-938b-d09f70d1c30b', title: 'FOCADO EM SUBIR DE ELO, JOGANDO NIVEL CHALLENGER  !PIX', duration: 49, created_at: '2026-09-30T12:41:45Z', url: 'https://kick.com/titiltei/videos/d2f9aacc-cc1d-45ec-938b-d09f70d1c30b', content_kind: 'vod' },
  { platform: 'Kick', id: '5c0cec26-5846-4601-9230-d7e844844196', title: 'FOCADO EM SUBIR DE ELO, JOGANDO NIVEL CHALLENGER  !PIX', duration: 882, created_at: '2026-09-30T12:26:05Z', url: 'https://kick.com/titiltei/videos/5c0cec26-5846-4601-9230-d7e844844196', content_kind: 'vod' },
];

describe('warm scope — per-platform last 8', () => {
  const plan = planChannelWarmUrls({ id: 'ch_mrafykd6', vodVideos: ROWS });

  it('takes the newest 8 of every platform (9th row is dropped)', () => {
    const counts = plan.perPlatform.map((p) => [p.platform, p.rows.length]);
    expect(counts).toEqual([
      ['youtube', 8],
      ['twitch', 8],
      ['kick', 8],
    ]);
    expect(plan.perPlatform[0]?.rows[0]?.id).toBe('TmI2QvpocDE');
    expect(plan.perPlatform[0]?.rows[7]?.id).toBe('XdfQTO0SEU4');
  });

  it('warms 17 URLs: 8 YouTube + 8 Twitch + 1 Kick-only', () => {
    expect(plan.urls.length).toBe(17);
    expect(plan.urls.filter((u) => u.includes('youtube.com'))).toHaveLength(8);
    expect(plan.urls.filter((u) => u.includes('twitch.tv'))).toHaveLength(8);
    expect(plan.urls.filter((u) => u.includes('kick.com'))).toHaveLength(1);
    expect(plan.urls).toContain(
      'https://kick.com/titiltei/videos/d2f9aacc-cc1d-45ec-938b-d09f70d1c30b',
    );
  });

  it('collapses the 7 Kick copies of YouTube streams onto the YouTube URL', () => {
    expect(plan.deduped).toBe(7);
    // The 49 s Kick-only row is the one that survives.
    expect(plan.urls.some((u) => u.includes('a2ff047a-ec53-454c-8ae3-f4f57000dfca'))).toBe(false);
    expect(plan.unsupported).toBe(0);
  });

  it('keeps the build-time invariant: deduped + unsupported + urls === planned', () => {
    const planned = plan.perPlatform.reduce((n, p) => n + p.rows.length, 0);
    expect(planned).toBe(24);
    expect(plan.deduped + plan.unsupported + plan.urls.length).toBe(planned);
  });
});

/**
 * MIRROR of `bend_core/LAWS.bend` LAW FAMILY 6 -- the plan classifies EVERY
 * planned row into exactly one class.
 *
 * The laws (`bend tools/bend_verify.sh` -> `ALL PROOFS CHECK`) quantify over
 * every row; these arms bind them to the production function that actually
 * runs, because a law with no production input proves nothing about this app
 * (BEND_LAWS "F-6"). Each arm is named after the law it discharges.
 */
describe('warm scope — law family 6 mirror (partition of every planned row)', () => {
  const plan = planChannelWarmUrls({ id: 'ch_mrafykd6', vodVideos: ROWS });
  const plannedRows = plan.perPlatform.flatMap((p) => p.rows);

  // The 7 Kick re-uploads of YouTube streams in the planned slice: same title,
  // length within the dedupe tolerance. Derived by hand from the fixture above
  // (2026-11-09) so the expectation does not come from the planner's counter.
  const KICK_DUPLICATE_IDS = [
    'a2ff047a-ec53-454c-8ae3-f4f57000dfca',
    '80d0d89f-ab8b-46ad-b236-e1fd6573cdfb',
    'a3051d3e-ed3d-4fdb-b816-cf82960b717f',
    '5fc14a55-1efd-473b-a423-4ecef500f8ab',
    'e888b9fb-1e7c-4c1e-86bd-def269ca0ae1',
    '4e037654-5cab-4abf-b264-43c6acfe2c9f',
    '2a837151-fd71-4234-a4c4-828c07561dfd',
  ];

  it('warm_plan_dedupes_exactly_the_duplicate: the 7 cross-platform copies, and only those', () => {
    // EXACT, not "at most": the law is `classify_row(dup, url).deduped == dup`,
    // so a classifier that never dedupes (deduped = 0) or one that dedupes an
    // extra row must break this arm. Watched red 2026-11-09: neutralising the
    // `sameWarmVod` check in `planChannelWarmUrls` made `plan.deduped` 0 and
    // this arm failed, while the previous `toBeLessThanOrEqual` form stayed
    // green -- a law-named arm that cannot fail on the defect it names is not
    // a mirror.
    expect(plannedRows).toHaveLength(24);
    expect(KICK_DUPLICATE_IDS).toHaveLength(7);
    expect(plan.deduped).toBe(KICK_DUPLICATE_IDS.length);
    const keptIds = plan.urls.map((u) => u.split('/').pop());
    expect(new Set(keptIds).size).toBe(keptIds.length);
  });

  it('warm_plan_never_keeps_a_duplicate: a deduped media is absent from the URLs', () => {
    // The 7 Kick copies of YouTube streams are deduped, so none of their IDs
    // may appear in the warm URL list while the YouTube original does.
    for (const id of KICK_DUPLICATE_IDS) {
      expect(plan.urls.some((u) => u.includes(id))).toBe(false);
    }
  });

  it('warm_plan_keeps_exactly_the_url_that_is_not_a_duplicate: kept === !dup && isUrl', () => {
    // 24 planned - 7 deduped - 0 unsupported = 17 kept, and the kept list is
    // EXACTLY the newest 8 of YouTube, the newest 8 of Twitch, and the one
    // Kick-only row -- in platform preference order.
    expect(plan.unsupported).toBe(0);
    const expectedUrls = [
      ...ROWS.slice(0, 8).map((r) => r.url),
      ...ROWS.slice(9, 17).map((r) => r.url),
      'https://kick.com/titiltei/videos/d2f9aacc-cc1d-45ec-938b-d09f70d1c30b',
    ];
    expect(plan.urls).toEqual(expectedUrls);
  });
});

/**
 * MEASURED 2026-11-10 (`gaules`, the owner's own settings): six Twitch rows carry
 * the identical title "RERUN: Lobby do Alastro! - !socio - Siga" and three read
 * 172799 / 172798 / 172796 s — inside the 5 s duration fingerprint — so the
 * planner collapsed three DIFFERENT re-runs into one warmed URL and left two
 * clickable rows cold (`runs/warm-coverage-now.json`: ready=false while their
 * twins answered ready=true). Two rows of ONE platform are two different videos
 * by construction; only a copy on a DIFFERENT platform is the same stream.
 */
describe('warm scope — same-platform rows are never duplicates', () => {
  const GAULES = 'RERUN: Lobby do Alastro! - !socio - Siga';
  const rows: WarmPlanRow[] = [
    { platform: 'Twitch', id: '2921302210', title: GAULES, duration: 172799, created_at: '2026-11-06T18:00:22Z', url: 'https://www.twitch.tv/videos/2921302210', content_kind: 'vod' },
    { platform: 'Twitch', id: '2917403174', title: GAULES, duration: 172798, created_at: '2026-11-02T07:34:27Z', url: 'https://www.twitch.tv/videos/2917403174', content_kind: 'vod' },
    { platform: 'Twitch', id: '2915577131', title: GAULES, duration: 172796, created_at: '2026-10-31T07:34:27Z', url: 'https://www.twitch.tv/videos/2915577131', content_kind: 'vod' },
    // The SAME broadcast on Kick: this one may be collapsed onto the Twitch URL.
    { platform: 'Kick', id: 'a2ff047a-ec53-454c-8ae3-f4f57000dfca', title: GAULES, duration: 172802, created_at: '2026-11-06T10:00:00Z', url: 'https://kick.com/gaules/videos/a2ff047a-ec53-454c-8ae3-f4f57000dfca', content_kind: 'vod' },
  ];

  it('keeps all three Twitch re-runs and collapses only the Kick copy', () => {
    const plan = planChannelWarmUrls({ id: 'ch_gaules', vodVideos: rows });
    expect(plan.deduped).toBe(1);
    expect(plan.urls.filter((u) => u.includes('twitch.tv'))).toHaveLength(3);
    expect(plan.urls.some((u) => u.includes('a2ff047a'))).toBe(false);
  });
});
