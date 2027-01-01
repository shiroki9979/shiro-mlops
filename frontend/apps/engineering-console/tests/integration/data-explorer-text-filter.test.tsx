import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { createMemoryHistory, RouterProvider } from '@tanstack/react-router'
import { http, HttpResponse } from 'msw'
import { createAppRouter } from '@/router'
import { server } from '@/mocks/server'
import { zhTW } from '@/i18n/zh-TW'
import { ExplorerFilterField } from '@/components/data-explorer/explorer-filter-field'

const m = zhTW
const START = '2026-09-09T00:00:00+08:00'
const END = '2026-09-09T20:00:00+08:00'
const WINDOW = `start=${encodeURIComponent(START)}&end=${encodeURIComponent(END)}`

function renderPath(path: string) {
  const history = createMemoryHistory({ initialEntries: [`/console${path}`] })
  const router = createAppRouter(history)
  render(<RouterProvider router={router} />)
  return { router, history }
}

function captureRequests() {
  const series: URL[] = []
  const lists: URL[] = []
  server.use(
    http.get('*/data/power/load/series', ({ request }) => {
      series.push(new URL(request.url))
      return HttpResponse.json({ timezone: 'Asia/Taipei', bucket: 'raw', agg: null, series: [] })
    }),
    http.get('*/data/power/load', ({ request }) => {
      lists.push(new URL(request.url))
      return HttpResponse.json({
        timezone: 'Asia/Taipei',
        items: [],
        has_more: false,
        next_cursor: null,
        missing_slots: [],
      })
    }),
  )
  return { series, lists }
}

// Typing goes through `fireEvent.change` so only the filter's own delay runs on the fake clock.
function typeKeys(input: HTMLElement, text: string) {
  for (let length = 1; length <= text.length; length += 1) {
    fireEvent.change(input, { target: { value: text.slice(0, length) } })
  }
}

// Only the timer functions are faked, and only while typing, so the router and MSW keep real time.
async function withFakeTimers(run: () => Promise<void> | void) {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  try {
    await run()
  } finally {
    vi.useRealTimers()
  }
}

async function advance(ms: number) {
  await act(() => vi.advanceTimersByTimeAsync(ms))
}

const subjectInput = () => screen.getByPlaceholderText('nationwide')
const searchOf = (router: ReturnType<typeof createAppRouter>) => router.state.location.search as Record<string, string>

describe('Data Explorer text filter', () => {
  afterEach(() => {
    vi.useRealTimers()
  })

  it('writes one burst of keystrokes to the URL once, as one history entry and one list and series request', async () => {
    const requests = captureRequests()
    const { router, history } = renderPath(`/data/power/load?${WINDOW}`)
    await screen.findByText(m.explorer.results.empty)
    await waitFor(() => expect(requests.series.length).toBe(1))
    expect(requests.lists).toHaveLength(1)
    const entriesBefore = history.length

    await withFakeTimers(async () => {
      typeKeys(subjectInput(), 'north')
      expect(subjectInput()).toHaveValue('north')

      await advance(299)
      expect(searchOf(router).subject).toBeUndefined()
      expect(history.length).toBe(entriesBefore)

      await advance(1)
      expect(searchOf(router).subject).toBe('north')
    })

    await waitFor(() => expect(requests.lists).toHaveLength(2))
    await waitFor(() => expect(requests.series).toHaveLength(2))
    expect(requests.lists[1].searchParams.get('subject')).toBe('north')
    expect(requests.series[1].searchParams.get('subject')).toBe('north')
    expect(history.length).toBe(entriesBefore + 1)
  })

  it('goes back to the URL before the filter and shows its value in the input', async () => {
    captureRequests()
    const { router, history } = renderPath(`/data/power/load?${WINDOW}&subject=nationwide`)
    await screen.findByText(m.explorer.results.empty)
    expect(subjectInput()).toHaveValue('nationwide')

    await withFakeTimers(async () => {
      typeKeys(subjectInput(), 'north')
      await advance(300)
    })
    await waitFor(() => expect(searchOf(router).subject).toBe('north'))

    act(() => history.back())

    await waitFor(() => expect(searchOf(router).subject).toBe('nationwide'))
    expect(subjectInput()).toHaveValue('nationwide')
  })

  it('keeps unsent typing when the URL changes elsewhere, then writes it onto the new URL', async () => {
    captureRequests()
    const { router } = renderPath(`/data/power/load?${WINDOW}&subject=nationwide`)
    await screen.findByText(m.explorer.results.empty)

    await withFakeTimers(async () => {
      typeKeys(subjectInput(), 'nor')
      await act(() => router.navigate({ to: '/data/power/load', search: { start: START, end: '2026-09-09T21:00:00+08:00' } as never }))
      expect(searchOf(router).subject).toBeUndefined()
      expect(subjectInput()).toHaveValue('nor')

      await advance(300)
    })

    await waitFor(() => expect(searchOf(router)).toEqual({ start: START, end: '2026-09-09T21:00:00+08:00', subject: 'nor' }))
    expect(subjectInput()).toHaveValue('nor')
  })

  it('follows a URL change made elsewhere when nothing is being typed', async () => {
    captureRequests()
    const { router } = renderPath(`/data/power/load?${WINDOW}&subject=nationwide`)
    await screen.findByText(m.explorer.results.empty)

    await act(() => router.navigate({ to: '/data/power/load', search: { start: START, end: END, subject: 'south' } as never }))

    await waitFor(() => expect(subjectInput()).toHaveValue('south'))
  })

  it('removes the filter after the same delay when the input is cleared', async () => {
    const requests = captureRequests()
    const { router } = renderPath(`/data/power/load?${WINDOW}&subject=nationwide`)
    await screen.findByText(m.explorer.results.empty)

    await withFakeTimers(async () => {
      fireEvent.change(subjectInput(), { target: { value: '' } })
      expect(subjectInput()).toHaveValue('')

      await advance(299)
      expect(searchOf(router).subject).toBe('nationwide')

      await advance(1)
      expect(searchOf(router)).toEqual({ start: START, end: END })
    })

    await waitFor(() => expect(requests.lists.at(-1)!.searchParams.has('subject')).toBe(false))
  })

  it('does not write unsent typing into the dataset opened next', async () => {
    captureRequests()
    const { router } = renderPath(`/data/power/load?${WINDOW}`)
    await screen.findByText(m.explorer.results.empty)

    await withFakeTimers(async () => {
      typeKeys(subjectInput(), 'north')
      fireEvent.click(screen.getByRole('link', { name: m.explorer.datasets.national_supply_demand.label }))
      // `waitFor` polls on the faked clock, so step it in zero-length ticks until the route settles.
      for (let tick = 0; tick < 20 && router.state.location.pathname !== '/data/power/supply-demand'; tick += 1) {
        await advance(0)
      }
      expect(router.state.location.pathname).toBe('/data/power/supply-demand')

      await advance(1000)
    })

    expect(router.state.location.pathname).toBe('/data/power/supply-demand')
    expect(searchOf(router)).toEqual({})
  })
})

describe('ExplorerFilterField text input', () => {
  afterEach(() => {
    vi.useRealTimers()
  })

  it('calls onChange once per pause with the latest value', () => {
    vi.useFakeTimers()
    const onChange = vi.fn()
    render(<ExplorerFilterField field={{ key: 'subject', placeholder: 'nationwide' }} value={undefined} onChange={onChange} />)

    typeKeys(subjectInput(), 'north')
    act(() => vi.advanceTimersByTime(299))
    expect(onChange).not.toHaveBeenCalled()

    act(() => vi.advanceTimersByTime(1))
    expect(onChange).toHaveBeenCalledTimes(1)
    expect(onChange).toHaveBeenCalledWith('north')
  })

  it('drops unsent typing when it unmounts', () => {
    vi.useFakeTimers()
    const onChange = vi.fn()
    const { unmount } = render(
      <ExplorerFilterField field={{ key: 'subject', placeholder: 'nationwide' }} value={undefined} onChange={onChange} />,
    )

    typeKeys(subjectInput(), 'north')
    unmount()
    act(() => vi.advanceTimersByTime(1000))

    expect(onChange).not.toHaveBeenCalled()
  })

  it('writes a select choice at once', async () => {
    const user = userEvent.setup()
    const onChange = vi.fn()
    render(
      <ExplorerFilterField
        field={{ key: 'region', control: { kind: 'select', options: ['北部', '中部'] } }}
        value={undefined}
        onChange={onChange}
      />,
    )

    await user.click(screen.getByRole('combobox', { name: m.explorer.fields.region }))
    await user.click(await screen.findByRole('option', { name: '北部' }))

    expect(onChange).toHaveBeenCalledWith('北部')
  })

  it('writes a switch toggle at once', async () => {
    const user = userEvent.setup()
    const onChange = vi.fn()
    render(<ExplorerFilterField field={{ key: 'all_vintages', control: { kind: 'switch' } }} value={undefined} onChange={onChange} />)

    await user.click(screen.getByRole('switch', { name: m.explorer.fields.all_vintages }))

    expect(onChange).toHaveBeenCalledWith(true)
  })
})
