import { Badge } from '@shiro-mlops/shared/ui/badge'
import { Card, CardContent, CardHeader, CardTitle } from '@shiro-mlops/shared/ui/card'
import { toQueryView } from '@shiro-mlops/shared/query-view'
import { useMonitoringReports } from '@/hooks/use-monitoring'
import { useMessages } from '@/i18n/messages'
import type { ModelEvaluation, MonitoringReport } from '@/schemas/api'
import { ShieldCheck } from 'lucide-react'

// Variants key off the raw API enum; only the visible text is translated.
const statusVariant = { HEALTHY: 'success', WARNING: 'warning' } as const

const shortSha = (sha: string) => sha.slice(0, 12)

export function ServingModelReports() {
  const view = toQueryView(useMonitoringReports(), { policy: 'data-first' })
  const text = useMessages().monitoring.models

  return (
    <Card className="border-slate-800 bg-slate-900/60">
      <CardHeader className="pb-3">
        <CardTitle className="text-base flex items-center gap-2">
          <ShieldCheck className="h-4 w-4 text-cyan-400" />
          {text.title}
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-4">
        {view.kind === 'loading' && <p className="text-xs text-slate-500">{text.loading}</p>}
        {(view.kind === 'error' || view.kind === 'paused' || view.kind === 'disabled') && (
          <p className="text-xs text-rose-300">{text.error}</p>
        )}
        {view.kind === 'content' &&
          view.content.tasks.map((task) => (
            <section
              key={task.task_id}
              aria-label={task.task_id}
              className="space-y-2 rounded-lg border border-slate-800 p-3"
            >
              <div className="flex items-center justify-between">
                <p className="text-sm text-slate-200">{task.task_id}</p>
                {task.report && (
                  <Badge variant={statusVariant[task.report.status]}>{text.status[task.report.status]}</Badge>
                )}
              </div>
              {task.report === null ? (
                <p className="text-xs text-slate-500">{task.error ?? text.noReport}</p>
              ) : (
                <ReportDetails report={task.report} />
              )}
            </section>
          ))}
      </CardContent>
    </Card>
  )
}

function ReportDetails({ report }: { report: MonitoringReport }) {
  const text = useMessages().monitoring.models
  const serving = report.serving
  return (
    <div className="space-y-2 text-xs text-slate-300">
      {report.warnings.length > 0 && (
        <ul className="space-y-1 text-amber-300">
          {report.warnings.map((warning) => (
            <li key={warning.source}>
              {text.warningSource[warning.source]}: {warning.detail}
            </li>
          ))}
        </ul>
      )}
      {serving === null ? (
        <p className="text-slate-500">{text.noServingModel}</p>
      ) : (
        <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
          <dt className="text-slate-500">{text.servingModel}</dt>
          <dd>
            {shortSha(serving.sha256)} ({text.provenance[serving.provenance]})
            {serving.pinned && <Badge variant="outline" className="ml-2">{text.pinned}</Badge>}
          </dd>
          <dt className="text-slate-500">{text.trainingCutoff}</dt>
          <dd>{text.cutoffAge(serving.training_cutoff, serving.training_cutoff_age_hours)}</dd>
          {serving.pinned_platform && (
            <>
              <dt className="text-slate-500">{text.standbyPlatform}</dt>
              <dd>
                {serving.standby_platform_changed
                  ? text.standbyChanged(shortSha(serving.standby_platform_sha256 ?? ''))
                  : text.standbyUnchanged}
              </dd>
            </>
          )}
          <dt className="text-slate-500">{text.apiLoad}</dt>
          <dd>{report.load?.loaded ? text.loaded : text.notLoaded(report.load?.latest_failure ?? null)}</dd>
        </dl>
      )}
      {report.evaluations.map((evaluation) => (
        <EvaluationRow key={evaluation.target} evaluation={evaluation} />
      ))}
      {report.unevaluated.map((missing) => (
        <p key={missing.target} className="text-slate-400">
          {text.target[missing.target]} {shortSha(missing.sha256)} · {text.unevaluated(missing.reason)}
        </p>
      ))}
      <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
        <dt className="text-slate-500">{text.desired}</dt>
        <dd>
          {report.desired.outcome}
          {report.desired.rejection && ` (${report.desired.rejection})`}
        </dd>
        <dt className="text-slate-500">{text.daysWithoutWin}</dt>
        <dd>{report.platform_days_without_win}</dd>
        {report.track_record && (
          <>
            <dt className="text-slate-500">{text.trackRecord}</dt>
            <dd>
              {text.metric(report.track_record.core_metric, report.track_record.core_metric_value)} (
              {text.pairs(report.track_record.pairs)})
            </dd>
          </>
        )}
      </dl>
    </div>
  )
}

function EvaluationRow({ evaluation }: { evaluation: ModelEvaluation }) {
  const text = useMessages().monitoring.models
  return (
    <div className="rounded border border-slate-800 p-2">
      <p>
        <span className="font-medium text-slate-200">{text.target[evaluation.target]}</span>{' '}
        {shortSha(evaluation.sha256)} · {text.metric(evaluation.core_metric, evaluation.core_metric_value)} ·{' '}
        {evaluation.health_status ? text.status[evaluation.health_status] : text.inconclusive}
      </p>
      {evaluation.beats_serving !== null && (
        <p className={evaluation.beats_serving ? 'text-amber-300' : 'text-slate-400'}>
          {evaluation.beats_serving ? text.beatsServing : text.doesNotBeatServing}
        </p>
      )}
    </div>
  )
}
