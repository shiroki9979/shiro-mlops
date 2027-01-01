import { useEffect, useId, useRef, useState } from 'react'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@shiro-mlops/shared/ui/select'
import { Switch } from '@shiro-mlops/shared/ui/switch'
import { useMessages } from '@/i18n/messages'
import type { ExplorerFilterField as FilterField } from './catalog'
import type { ExplorerFilterValue } from './explorer-query-state'
import { explorerFieldLabel } from './field-format'
import { EXPLORER_VALUE_LABELS } from './status-text'

// Radix forbids an empty item value, so "no filter" needs a sentinel that never reaches the URL.
const NO_FILTER = '__no_filter__'

// A text filter reaches the URL only after typing pauses this long, so one pause is one history entry and one query.
const TEXT_FILTER_DELAY_MS = 300

interface ExplorerFilterFieldProps {
  field: FilterField
  value: ExplorerFilterValue | undefined
  // `undefined` clears the filter, whichever control it comes from.
  onChange: (value: ExplorerFilterValue | undefined) => void
}

export function ExplorerFilterField({ field, value, onChange }: ExplorerFilterFieldProps) {
  const m = useMessages()
  const labelId = useId()
  const label = explorerFieldLabel(field.key, m)
  const control = field.control
  const text = typeof value === 'string' ? value : ''

  if (control?.kind === 'switch') {
    return (
      <div className="text-xs text-slate-400 space-y-1">
        <span id={labelId}>{label}</span>
        <div className="flex h-[34px] items-center">
          <Switch
            aria-labelledby={labelId}
            checked={value === true}
            onCheckedChange={(checked) => onChange(checked || undefined)}
          />
        </div>
      </div>
    )
  }

  if (control?.kind === 'select') {
    const optionLabel = control.optionLabels ? EXPLORER_VALUE_LABELS[control.optionLabels] : undefined
    return (
      <div className="text-xs text-slate-400 space-y-1">
        <span id={labelId}>{label}</span>
        <Select value={text || NO_FILTER} onValueChange={(next) => onChange(next === NO_FILTER ? undefined : next)}>
          <SelectTrigger aria-labelledby={labelId} className="h-auto py-2 text-xs">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={NO_FILTER}>{m.explorer.filters.noFilter}</SelectItem>
            {control.options.map((option) => (
              <SelectItem key={option} value={option}>
                {optionLabel ? optionLabel(option, m) : option}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
    )
  }

  return (
    <label className="text-xs text-slate-400 space-y-1">
      <span>{label}</span>
      <DelayedTextInput placeholder={field.placeholder} value={text} onChange={onChange} />
    </label>
  )
}

interface DelayedTextInputProps {
  placeholder?: string
  value: string
  onChange: (value: string | undefined) => void
}

// The input shows each keystroke at once and writes the URL once typing pauses. A URL change made elsewhere
// (back, a link, another control) replaces the shown text unless unsent typing is waiting to be written.
function DelayedTextInput({ placeholder, value, onChange }: DelayedTextInputProps) {
  const [draft, setDraft] = useState(value)
  const [unsent, setUnsent] = useState(false)
  const [seenValue, setSeenValue] = useState(value)
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  // The write lands after later renders, so it reads the URL value and handler current at that moment.
  const latest = useRef({ value, onChange })
  useEffect(() => {
    latest.current = { value, onChange }
  })

  if (value !== seenValue) {
    setSeenValue(value)
    if (!unsent) setDraft(value)
  }

  // Unsent typing is dropped on unmount: writing it then would navigate away from the page the user just opened.
  useEffect(() => () => clearTimeout(timer.current), [])

  const editAndScheduleWrite = (next: string) => {
    setDraft(next)
    setUnsent(true)
    clearTimeout(timer.current)
    timer.current = setTimeout(() => {
      setUnsent(false)
      if (next !== latest.current.value) latest.current.onChange(next || undefined)
    }, TEXT_FILTER_DELAY_MS)
  }

  return (
    <input
      className="w-full rounded-lg border border-slate-800 bg-slate-900 px-3 py-2 text-slate-200"
      placeholder={placeholder}
      value={draft}
      onChange={(event) => editAndScheduleWrite(event.target.value)}
    />
  )
}
