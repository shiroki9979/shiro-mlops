import { http, HttpResponse } from 'msw'

function mockForecastInput(value: number) {
  return {
    value,
    source: 'three_day',
    dataset_id: 'F-D0047-089',
    issued_at: '2026-08-21T23:00:00',
    source_updated_at: '2026-08-21T23:20:00',
    observed_at: null,
  }
}

export function generateMockPredictions(horizon = 24) {
  const baseTime = new Date()
  baseTime.setMinutes(0, 0, 0)
  const predictions = []

  for (let i = 1; i <= horizon; i++) {
    const dt = new Date(baseTime.getTime() + i * 3600000)
    const hour = dt.getHours()
    const cycle = Math.sin(((hour - 6) / 24) * 2 * Math.PI)
    const load = 28500 + cycle * 7200 + (i * 20)
    const temp = 26 + cycle * 6 + (Math.random() * 0.5)
    const humidity = 70 - cycle * 15

    predictions.push({
      datetime: dt.toISOString(),
      predicted_load_mw: parseFloat(load.toFixed(1)),
      inputs: {
        temperature: { Taipei: mockForecastInput(parseFloat(temp.toFixed(1))) },
        relative_humidity: { Taipei: mockForecastInput(parseFloat(humidity.toFixed(1))) },
      },
    })
  }

  return {
    status: 'success',
    task_id: 'dynamic_horizon_forecast',
    task_type: 'recursive_regression',
    output_contract: 'load_curve',
    subject: 'nationwide',
    mode: 'normal',
    model_sha256: 'a'.repeat(64),
    predictions,
  }
}

const statusPayload = {
  timezone: 'Asia/Taipei',
  imports: null,
  last_import: null,
  datasets: [
    {
      id: 'hourly_load',
      label: '逐時用電負載',
      kind: 'populated',
      freshness: 'fresh',
      completeness: 'incomplete',
      overall: 'warning',
      latest_source_at: '2026-09-09T20:00:00+08:00',
      latest_ingested_at: '2026-09-09T20:01:00+08:00',
      ingestion_age_seconds: 120,
      source_age_seconds: 180,
      latest_release_stale: null,
      missing_identifiers: ['2026-09-09T19:00:00+08:00'],
      href: '/data/power/load',
    },
    {
      id: 'national_supply_demand',
      label: '全台供需',
      kind: 'populated',
      freshness: 'fresh',
      completeness: 'complete',
      overall: 'healthy',
      latest_source_at: '2026-09-09T20:00:00+08:00',
      latest_ingested_at: '2026-09-09T20:00:30+08:00',
      ingestion_age_seconds: 90,
      source_age_seconds: 120,
      latest_release_stale: null,
      missing_identifiers: [],
      href: '/data/power/supply-demand',
    },
    {
      id: 'cwa_forecasts',
      label: 'CWA 鄉鎮預報',
      kind: 'populated',
      freshness: 'fresh',
      completeness: 'complete',
      overall: 'healthy',
      latest_source_at: '2026-09-09T19:40:00+08:00',
      latest_ingested_at: '2026-09-09T19:41:00+08:00',
      ingestion_age_seconds: 300,
      source_age_seconds: 360,
      latest_release_stale: false,
      missing_identifiers: [],
      href: '/data/weather/forecasts',
    },
    {
      id: 'regional_supply_demand',
      label: '區域供需',
      kind: 'populated',
      freshness: 'warning',
      completeness: 'incomplete',
      overall: 'warning',
      latest_source_at: '2026-09-09T20:00:00+08:00',
      latest_ingested_at: '2026-09-09T20:00:20+08:00',
      ingestion_age_seconds: 110,
      source_age_seconds: 150,
      latest_release_stale: null,
      missing_identifiers: ['東部'],
      href: '/data/power/regional?completeness=incomplete',
    },
    {
      id: 'cwa_observations',
      label: 'CWA 測站觀測',
      kind: 'populated',
      freshness: 'fresh',
      completeness: 'incomplete',
      overall: 'warning',
      latest_source_at: '2026-09-09T20:00:00+08:00',
      latest_ingested_at: '2026-09-09T20:02:00+08:00',
      ingestion_age_seconds: 80,
      source_age_seconds: 140,
      latest_release_stale: null,
      missing_identifiers: ['466920'],
      href: '/data/weather/observations',
    },
    {
      id: 'cwa_observation_audits',
      label: 'CWA 觀測批次審計',
      kind: 'populated',
      freshness: 'fresh',
      completeness: 'incomplete',
      overall: 'warning',
      latest_source_at: '2026-09-09T20:02:00+08:00',
      latest_ingested_at: '2026-09-09T20:02:00+08:00',
      ingestion_age_seconds: 80,
      source_age_seconds: 80,
      latest_release_stale: null,
      missing_identifiers: ['466920'],
      href: '/data/audits?type=observations',
    },
  ],
}

const loadEnvelope = {
  timezone: 'Asia/Taipei',
  items: [
    {
      datetime: '2026-09-09T20:00:00+08:00',
      subject: 'nationwide',
      load_mw: 32100.5,
      ingested_at: '2026-09-09T20:01:00+08:00',
    },
  ],
  next_cursor: 'cursor-page-2',
  has_more: true,
  missing_slots: ['2026-09-09T19:00:00+08:00'],
}

export const handlers = [
  http.get('*/health', () => {
    return HttpResponse.json({
      status: 'ok',
      version: '0.1.0',
      environment: 'local',
      tasks: {
        dynamic_horizon_forecast: {
          task_type: 'recursive_regression',
          model_loaded: true,
          model_sha256: 'a'.repeat(64),
          reason: null,
        },
      },
      data_explorer_enabled: true,
    })
  }),

  http.post('*/tasks/dynamic_horizon_forecast/predict', async ({ request }) => {
    const body = (await request.json()) as {
      horizon_hours?: number
    }
    const horizon = body?.horizon_hours || 24
    return HttpResponse.json(generateMockPredictions(horizon))
  }),

  http.get('*/monitoring', () => HttpResponse.json({ tasks: [] })),

  http.get('*/data/status', () => HttpResponse.json(statusPayload)),

  http.get('*/data/power/load', ({ request }) => {
    const url = new URL(request.url)
    if (url.searchParams.get('cursor') === 'cursor-page-2') {
      return HttpResponse.json({
        ...loadEnvelope,
        items: [
          {
            datetime: '2026-09-09T18:00:00+08:00',
            subject: 'nationwide',
            load_mw: 30100.0,
            ingested_at: '2026-09-09T18:01:00+08:00',
          },
        ],
        next_cursor: null,
        has_more: false,
      })
    }
    return HttpResponse.json(loadEnvelope)
  }),

  http.get('*/data/power/load/series', () =>
    HttpResponse.json({
      timezone: 'Asia/Taipei',
      bucket: 'raw',
      agg: null,
      series: [
        {
          field: 'load_mw',
          unit: 'MW',
          group: { subject: 'nationwide' },
          points: [
            { t: '2026-09-09T18:00:00+08:00', v: 30100.0 },
            { t: '2026-09-09T19:00:00+08:00', v: null },
            { t: '2026-09-09T20:00:00+08:00', v: 32100.5 },
          ],
        },
      ],
    }),
  ),

  http.get('*/data/power/units/series', () =>
    HttpResponse.json({
      timezone: 'Asia/Taipei',
      bucket: 'raw',
      agg: null,
      series: [
        {
          field: 'net_generation_mw',
          unit: 'MW',
          group: { unit_type: '燃氣' },
          points: [
            { t: '2026-09-09T12:00:00+08:00', v: 9000.0 },
            { t: '2026-09-09T12:10:00+08:00', v: 9100.0 },
          ],
        },
        {
          field: 'net_generation_mw',
          unit: 'MW',
          group: { unit_type: '儲能負載(Energy Storage System Load)' },
          points: [
            { t: '2026-09-09T12:00:00+08:00', v: -2000.0 },
            { t: '2026-09-09T12:10:00+08:00', v: -2100.0 },
          ],
        },
      ],
    }),
  ),

  http.get('*/data/power/supply-demand', () =>
    HttpResponse.json({
      timezone: 'Asia/Taipei',
      items: [
        {
          observed_at: '2026-09-09T20:00:00+08:00',
          curr_load_mw: 32421,
          curr_load_wan_kw: 3242.1,
          curr_util_rate_pct: 78,
        },
      ],
      next_cursor: null,
      has_more: false,
      missing_slots: [],
    }),
  ),

  http.get('*/data/power/supply-demand/series', () =>
    HttpResponse.json({
      timezone: 'Asia/Taipei',
      bucket: 'raw',
      agg: null,
      series: ['curr_load_mw', 'real_hr_maxi_sply_capacity_mw'].map((field, index) => ({
        field,
        unit: 'MW',
        group: {},
        points: [
          { t: '2026-09-09T19:50:00+08:00', v: 32000 + index * 4000 },
          { t: '2026-09-09T20:00:00+08:00', v: 32421 + index * 4000 },
        ],
      })),
    }),
  ),

  http.get('*/data/power/regional/series', () =>
    HttpResponse.json({ timezone: 'Asia/Taipei', bucket: 'raw', agg: null, series: [] }),
  ),

  http.get('*/data/power/regional', () =>
    HttpResponse.json({ timezone: 'Asia/Taipei', items: [], next_cursor: null, has_more: false, missing_slots: [] }),
  ),
  http.get('*/data/power/units', () =>
    HttpResponse.json({ timezone: 'Asia/Taipei', items: [], next_cursor: null, has_more: false, missing_slots: [] }),
  ),
  http.get('*/data/weather/observations', () =>
    HttpResponse.json({ timezone: 'Asia/Taipei', items: [], next_cursor: null, has_more: false, missing_slots: [] }),
  ),
  http.get('*/data/weather/forecasts', () =>
    HttpResponse.json({ timezone: 'Asia/Taipei', items: [], next_cursor: null, has_more: false, missing_slots: [] }),
  ),
  http.get('*/data/audits/cwa-observations/series', () =>
    HttpResponse.json({ timezone: 'Asia/Taipei', bucket: '1h', agg: null, series: [] }),
  ),
  http.get('*/data/audits/cwa-forecasts/series', () =>
    HttpResponse.json({ timezone: 'Asia/Taipei', bucket: '1h', agg: null, series: [] }),
  ),
  http.get('*/data/weather/observations/series', () =>
    HttpResponse.json({ timezone: 'Asia/Taipei', bucket: 'raw', agg: null, series: [] }),
  ),
  http.get('*/data/weather/forecasts/series', () =>
    HttpResponse.json({ timezone: 'Asia/Taipei', bucket: 'raw', agg: null, series: [] }),
  ),
  http.get('*/data/audits/cwa-observations', () =>
    HttpResponse.json({ timezone: 'Asia/Taipei', items: [], next_cursor: null, has_more: false, missing_slots: [] }),
  ),
  http.get('*/data/audits/cwa-forecasts', () =>
    HttpResponse.json({ timezone: 'Asia/Taipei', items: [], next_cursor: null, has_more: false, missing_slots: [] }),
  ),
]
