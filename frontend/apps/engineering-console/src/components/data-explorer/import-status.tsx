import { useId } from 'react'
import { EMPTY_VALUE, formatNumber, formatTimestamp } from '@shiro-mlops/shared/i18n/format'
import { useLocale } from '@shiro-mlops/shared/i18n/locale-store'
import { Badge } from '@shiro-mlops/shared/ui/badge'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@shiro-mlops/shared/ui/table'
import { useMessages } from '@/i18n/messages'
import type { ImportSourceStatus, LastImport } from '@/schemas/data-explorer'
import { importErrorKindLabel, importSourceLabel } from './status-text'

const stateVariant = {
  verified: 'success',
  unreachable: 'warning',
  inconsistent: 'warning',
  never_imported: 'warning',
} as const

const HEAD_CLASS = 'h-8 px-3'
const CELL_CLASS = 'px-3 py-2 text-xs'

// Shared by the Data Explorer home page and Monitoring. `null` means the stack does not import, which is
// a configuration rather than a problem, so it gets one plain line.
export function ImportStatus({
  imports,
  lastImport,
}: {
  imports: ImportSourceStatus[] | null
  lastImport: LastImport | null
}) {
  const m = useMessages()
  const titleId = useId()
  const text = m.importStatus

  return (
    <section className="space-y-2 rounded-lg border border-slate-800 p-3">
      <h3 id={titleId} className="text-sm text-slate-200">
        {text.title}
      </h3>
      {imports === null ? (
        <p className="text-xs text-slate-500">{text.notEnabled}</p>
      ) : (
        <>
          <LastImportSummary lastImport={lastImport} />
          <Table aria-labelledby={titleId}>
            <TableHeader>
              <TableRow>
                <TableHead className={HEAD_CLASS}>{text.columns.source}</TableHead>
                <TableHead className={HEAD_CLASS}>{text.columns.state}</TableHead>
                <TableHead className={HEAD_CLASS}>{text.columns.lastVerified}</TableHead>
                <TableHead className={HEAD_CLASS}>{text.columns.lastError}</TableHead>
                <TableHead className={`${HEAD_CLASS} text-right`}>{text.columns.unparseable}</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {imports.map((source) => (
                <ImportSourceRow key={source.source_id} source={source} />
              ))}
            </TableBody>
          </Table>
          <p className="text-xs text-slate-500">{text.description}</p>
        </>
      )}
    </section>
  )
}

function LastImportSummary({ lastImport }: { lastImport: LastImport | null }) {
  const text = useMessages().importStatus.lastImport
  const locale = useLocale()

  if (lastImport === null) return <p className="text-xs text-slate-400">{text.none}</p>
  const endedAt = formatTimestamp(lastImport.ended_at, locale)
  if (lastImport.outcome === 'completed') return <p className="text-xs text-slate-400">{text.completed(endedAt)}</p>
  return (
    <div className="space-y-1 text-xs text-amber-300">
      <p>{text.failed(endedAt)}</p>
      <p className="break-words">{text.reason(lastImport.error)}</p>
      <p>{text.statesMayBeOlder}</p>
    </div>
  )
}

function ImportSourceRow({ source }: { source: ImportSourceStatus }) {
  const m = useMessages()
  const locale = useLocale()
  const time = (value: string | null) => (value === null ? EMPTY_VALUE : formatTimestamp(value, locale))

  return (
    <TableRow>
      <TableHead scope="row" className={`${CELL_CLASS} font-normal text-slate-200`}>
        {importSourceLabel(source.source_id, m)}
      </TableHead>
      <TableCell className={CELL_CLASS}>
        <Badge variant={stateVariant[source.state]} className="whitespace-nowrap">
          {m.importStatus.states[source.state]}
        </Badge>
      </TableCell>
      <TableCell className={`${CELL_CLASS} whitespace-nowrap`}>{time(source.last_verified_at)}</TableCell>
      <TableCell className={CELL_CLASS}>
        {source.last_error_kind === null ? (
          EMPTY_VALUE
        ) : (
          <>
            <p>{importErrorKindLabel(source.last_error_kind, m)}</p>
            {source.last_error_at !== null && (
              <p className="whitespace-nowrap text-slate-500">{time(source.last_error_at)}</p>
            )}
          </>
        )}
      </TableCell>
      <TableCell className={`${CELL_CLASS} text-right tabular-nums`}>
        {formatNumber(source.unparseable_count, locale)}
      </TableCell>
    </TableRow>
  )
}
