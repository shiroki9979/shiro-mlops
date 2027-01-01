import { describe, expect, it } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { http, HttpResponse } from 'msw'
import { createAppRouter } from '@/router'
import { server } from '@/mocks/server'
import { zhTW } from '@/i18n/zh-TW'

const text = zhTW.monitoring.models
const HANDOFF = 'b'.repeat(64)
const PLATFORM = 'a'.repeat(64)

function renderMonitoring() {
  render(<RouterProvider router={createAppRouter(createMemoryHistory({ initialEntries: ['/console/monitoring'] }))} />)
}

const evaluation = (target: 'serving' | 'platform', sha256: string, value: number, beats: boolean | null) => ({
  target,
  sha256,
  provenance: target === 'serving' ? 'handoff' : 'platform',
  training_cutoff: '2026-11-15T23:30:00',
  core_metric: 'mape',
  core_metric_value: value,
  health_status: 'HEALTHY',
  health_reason: `mape=${value} < max_mape=10.0`,
  window_start: '2026-11-17T00:15:00',
  window_end: '2026-11-30T22:15:00',
  origins: 311,
  beats_serving: beats,
})

const pinnedReport = {
  task_id: 'dynamic_horizon_forecast',
  as_of: '2026-11-30T23:30:00',
  status: 'WARNING',
  warnings: [{ source: 'not_loaded', detail: 'latest failure: servability-size-exceeded' }],
  serving: {
    sha256: HANDOFF,
    provenance: 'handoff',
    activation_id: 2,
    activated_at: '2026-11-29T23:30:00',
    training_cutoff: '2026-11-15T23:30:00',
    training_cutoff_age_hours: 360,
    pinned: true,
    pinned_platform: false,
    standby_platform_sha256: null,
    standby_platform_changed: null,
  },
  evaluations: [evaluation('serving', HANDOFF, 5, null), evaluation('platform', PLATFORM, 3, true)],
  desired: {
    pinned_model: HANDOFF,
    outcome: 'in_effect',
    desired_sha256: HANDOFF,
    rejection: null,
    detail: 'serves as desired',
  },
  load: { activation_id: 2, loaded: false, deadline: '2026-11-29T23:40:00', latest_failure: 'servability-size-exceeded' },
  platform_days_without_win: 1,
  track_record: null,
}

describe('Monitoring page serving model reports', () => {
  it('names what each evaluation is of, how old the serving model is, and why the report warns', async () => {
    server.use(
      http.get('*/monitoring', () =>
        HttpResponse.json({
          tasks: [
            { task_id: 'dynamic_horizon_forecast', report: pinnedReport, error: null },
            { task_id: 'high_load_alert', report: null, error: null },
          ],
        }),
      ),
    )
    renderMonitoring()

    const task = await screen.findByRole('region', { name: 'dynamic_horizon_forecast' })
    expect(within(task).getByText(text.status.WARNING)).toBeInTheDocument()
    expect(
      within(task).getByText(`${text.warningSource.not_loaded}: latest failure: servability-size-exceeded`),
    ).toBeInTheDocument()
    expect(within(task).getByText(text.pinned)).toBeInTheDocument()
    expect(within(task).getByText(text.cutoffAge('2026-11-15T23:30:00', 360))).toBeInTheDocument()
    expect(within(task).getByText(text.target.serving)).toBeInTheDocument()
    expect(within(task).getByText(text.target.platform)).toBeInTheDocument()
    expect(within(task).getByText(text.beatsServing)).toBeInTheDocument()
    expect(within(task).getByText(text.notLoaded('servability-size-exceeded'))).toBeInTheDocument()
    const untouched = screen.getByRole('region', { name: 'high_load_alert' })
    expect(within(untouched).getByText(text.noReport)).toBeInTheDocument()
  })
})
