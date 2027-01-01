import { apiClient } from '@/lib/api-client'
import { useQuery } from '@tanstack/react-query'

// Monitoring publishes at most one report an hour per task, so polling each minute keeps the page current.
export function useMonitoringReports(refetchInterval = 60000) {
  return useQuery({
    queryKey: ['monitoring'],
    queryFn: () => apiClient.getMonitoring(),
    refetchInterval,
    retry: 1,
  })
}
