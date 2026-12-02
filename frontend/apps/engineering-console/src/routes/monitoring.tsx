import { createRoute } from '@tanstack/react-router'
import { rootRoute } from './__root'
import { DataSourceStatus } from '@/components/monitoring/data-source-status'
import { ServingModelReports } from '@/components/monitoring/serving-model-reports'
import { Activity } from 'lucide-react'
import { useMessages } from '@/i18n/messages'

export const monitoringRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/monitoring',
  component: MonitoringPage,
})

function MonitoringPage() {
  const m = useMessages()
  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-xl font-bold text-slate-100 flex items-center gap-2">
            <Activity className="h-5 w-5 text-cyan-400" />
            {m.monitoring.title}
          </h1>
          <p className="text-xs text-slate-400 mt-1">
            {m.monitoring.description}
          </p>
        </div>
      </div>

      <ServingModelReports />
      <DataSourceStatus />
    </div>
  )
}
