import { afterEach, describe, expect, it } from 'vitest'
import { act, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { onlineManager } from '@tanstack/react-query'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { http, HttpResponse } from 'msw'
import { createAppRouter } from '@/router'
import { server } from '@/mocks/server'
import { en } from '@/i18n/en'
import { zhTW } from '@/i18n/zh-TW'

const text = zhTW.importStatus
const sources = text.sources
const WARNING_COLOUR = '[class*="text-amber"], [class*="text-rose"]'

const source = (source_id: string, state: string, rest: object = {}) => ({
  source_id,
  state,
  last_verified_at: null,
  last_error_kind: null,
  last_error_at: null,
  unparseable_count: 0,
  ...rest,
})

const everyState = [
  source('taipower_supply_demand', 'never_imported'),
  source('taipower_regional_supply_demand', 'verified', {
    last_verified_at: '2026-12-20T09:05:00+08:00',
    unparseable_count: 1234,
  }),
  source('taipower_unit_generation', 'verified', {
    last_verified_at: '2026-12-20T09:05:00+08:00',
    last_error_kind: 'read_failed',
    last_error_at: '2026-12-20T08:05:00+08:00',
  }),
  source('cwa_observation', 'unreachable', {
    last_verified_at: '2026-12-20T09:05:00+08:00',
    last_error_kind: 'listing_failed',
    last_error_at: '2026-12-20T10:05:00+08:00',
  }),
  source('cwa_forecast_f_d0047_089', 'inconsistent', {
    last_verified_at: '2026-12-20T09:05:00+08:00',
    last_error_kind: 'object_changed',
    last_error_at: '2026-12-20T10:05:00+08:00',
  }),
  source('cwa_forecast_f_d0047_091', 'inconsistent', {
    last_verified_at: '2026-12-20T09:05:00+08:00',
    last_error_kind: 'write_failed',
    last_error_at: '2026-12-20T10:05:00+08:00',
  }),
]

const completed = { outcome: 'completed', ended_at: '2026-12-20T10:05:00+08:00', error: null }
const failed = { outcome: 'failed', ended_at: '2026-12-20T10:05:00+08:00', error: 'OperationalError' }

function respondWith(imports: unknown, lastImport: unknown) {
  server.use(
    http.get('*/data/status', () =>
      HttpResponse.json({ timezone: 'Asia/Taipei', datasets: [], imports, last_import: lastImport }),
    ),
  )
}

function renderPath(path: string) {
  render(<RouterProvider router={createAppRouter(createMemoryHistory({ initialEntries: [`/console${path}`] }))} />)
}

function readFailureOn(path: string): string {
  return path === '/data' ? zhTW.explorer.statusError : zhTW.monitoring.sources.error
}

// The zh-TW formatter separates the date and the time with a thin space.
async function cellsOf(name: string): Promise<(string | undefined)[]> {
  const row = (await screen.findByRole('rowheader', { name })).closest('tr') as HTMLElement
  return within(row)
    .getAllByRole('cell')
    .map((cell) => cell.textContent?.replace(/\s/g, ' '))
}

afterEach(() => {
  onlineManager.setOnline(true)
})

describe.each(['/data', '/monitoring'])('import status on %s', (path) => {
  it('tells the states apart, with the last verification, last error and unparseable count', async () => {
    respondWith(everyState, completed)

    renderPath(path)

    expect(await cellsOf(sources.taipower_supply_demand)).toEqual([text.states.never_imported, '—', '—', '0'])
    expect(await cellsOf(sources.taipower_regional_supply_demand)).toEqual([
      text.states.verified,
      '2026/12/20 09:05:00',
      '—',
      '1,234',
    ])
    expect(await cellsOf(sources.taipower_unit_generation)).toEqual([
      text.states.verified,
      '2026/12/20 09:05:00',
      `${text.errorKinds.read_failed}2026/12/20 08:05:00`,
      '0',
    ])
    expect(await cellsOf(sources.cwa_observation)).toEqual([
      text.states.unreachable,
      '2026/12/20 09:05:00',
      `${text.errorKinds.listing_failed}2026/12/20 10:05:00`,
      '0',
    ])
    expect(await cellsOf(sources.cwa_forecast_f_d0047_089)).toEqual([
      text.states.inconsistent,
      '2026/12/20 09:05:00',
      `${text.errorKinds.object_changed}2026/12/20 10:05:00`,
      '0',
    ])
    expect(await cellsOf(sources.cwa_forecast_f_d0047_091)).toEqual([
      text.states.inconsistent,
      '2026/12/20 09:05:00',
      `${text.errorKinds.write_failed}2026/12/20 10:05:00`,
      '0',
    ])
    expect(new Set(Object.values(text.states)).size).toBe(4)
    expect(screen.queryByText(text.notEnabled)).not.toBeInTheDocument()
  })

  it('shows an error kind and a source it has no text for as the API sent them', async () => {
    respondWith([source('a_source_added_later', 'unreachable', { last_error_kind: 'a_kind_added_later' })], completed)

    renderPath(path)

    expect(await cellsOf('a_source_added_later')).toEqual([text.states.unreachable, '—', 'a_kind_added_later', '0'])
  })

  it('warns above the table that the last import failed, when and why, and that the states may be older', async () => {
    respondWith(everyState, failed)

    renderPath(path)

    const table = await screen.findByRole('table', { name: text.title })
    for (const line of [
      text.lastImport.failed('2026/12/20 10:05:00'),
      text.lastImport.reason('OperationalError'),
      text.lastImport.statesMayBeOlder,
    ]) {
      const shown = screen.getByText(line)
      expect(shown.closest(WARNING_COLOUR)).not.toBeNull()
      expect(shown.compareDocumentPosition(table)).toBe(Node.DOCUMENT_POSITION_FOLLOWING)
    }
  })

  it('shows when the last import completed, without a warning colour', async () => {
    respondWith(everyState, completed)

    renderPath(path)

    const line = await screen.findByText(text.lastImport.completed('2026/12/20 10:05:00'))
    expect(line.closest(WARNING_COLOUR)).toBeNull()
    expect(screen.queryByText(text.lastImport.statesMayBeOlder)).not.toBeInTheDocument()
  })

  it('says, without a warning colour, that no import was recorded yet', async () => {
    respondWith(everyState, null)

    renderPath(path)

    const line = await screen.findByText(text.lastImport.none)
    expect(line.closest(WARNING_COLOUR)).toBeNull()
    expect(screen.getByRole('table', { name: text.title })).toBeInTheDocument()
  })

  it('says in one line, without a warning colour, that a stack does not import', async () => {
    respondWith(null, null)

    renderPath(path)

    const line = await screen.findByText(text.notEnabled)
    expect(line.className).not.toMatch(/amber|rose/)
    expect(line.closest('section')).toHaveTextContent(new RegExp(`^${text.title}${text.notEnabled}$`))
    expect(screen.queryByRole('table', { name: text.title })).not.toBeInTheDocument()
  })

  it('reports a response without the import field as a failed read, not as "not enabled"', async () => {
    respondWith(undefined, completed)

    renderPath(path)

    // The read and its one retry.
    expect(await screen.findByText(readFailureOn(path), {}, { timeout: 3000 })).toBeInTheDocument()
    expect(screen.queryByText(text.notEnabled)).not.toBeInTheDocument()
  })

  it('reports a response without the last import as a failed read, not as "no record"', async () => {
    respondWith(everyState, undefined)

    renderPath(path)

    // The read and its one retry.
    expect(await screen.findByText(readFailureOn(path), {}, { timeout: 3000 })).toBeInTheDocument()
    expect(screen.queryByText(text.title)).not.toBeInTheDocument()
  })

  it('shows neither states nor "not enabled" while offline, then the states once back online', async () => {
    respondWith(everyState, failed)
    onlineManager.setOnline(false)

    renderPath(path)

    expect(await screen.findByText(readFailureOn(path))).toBeInTheDocument()
    expect(screen.queryByText(text.title)).not.toBeInTheDocument()
    expect(screen.queryByText(text.notEnabled)).not.toBeInTheDocument()
    expect(screen.queryByText(text.lastImport.none)).not.toBeInTheDocument()
    expect(screen.queryByText(text.lastImport.statesMayBeOlder)).not.toBeInTheDocument()

    act(() => onlineManager.setOnline(true))

    expect(await screen.findByRole('table', { name: text.title })).toBeInTheDocument()
  })
})

it('follows the interface language', async () => {
  const user = userEvent.setup()
  respondWith(everyState, failed)
  renderPath('/data')
  await screen.findByRole('table', { name: text.title })

  await user.selectOptions(screen.getByLabelText(zhTW.localeSwitcher.label), 'English')

  expect(await screen.findByRole('table', { name: en.importStatus.title })).toBeInTheDocument()
  expect(screen.getByText(en.importStatus.lastImport.failed('12/20/2026, 10:05:00'))).toBeInTheDocument()
  expect(screen.getByText(en.importStatus.lastImport.reason('OperationalError'))).toBeInTheDocument()
  expect(screen.getByText(en.importStatus.lastImport.statesMayBeOlder)).toBeInTheDocument()
  expect(await cellsOf(en.importStatus.sources.cwa_observation)).toEqual([
    en.importStatus.states.unreachable,
    '12/20/2026, 09:05:00',
    `${en.importStatus.errorKinds.listing_failed}12/20/2026, 10:05:00`,
    '0',
  ])
})
