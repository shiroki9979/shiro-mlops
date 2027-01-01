import { z } from 'zod'

export const TaskModelHealthSchema = z.object({
  task_type: z.string().nullable(),
  model_loaded: z.boolean(),
  model_sha256: z.string().nullable(),
  reason: z.string().nullable(),
})

export const HealthResponseSchema = z.object({
  status: z.string(),
  version: z.string(),
  environment: z.string(),
  tasks: z.record(z.string(), TaskModelHealthSchema),
  data_explorer_enabled: z.boolean().optional().default(false),
})

export type HealthResponse = z.infer<typeof HealthResponseSchema>

// One reference point's value of one weather field and its source; every key is always present
// (docs/reference/rest-api.md §3).
export const InputValueSchema = z.object({
  value: z.number().nullable(),
  source: z.string(),
  dataset_id: z.string().nullable(),
  issued_at: z.string().nullable(),
  source_updated_at: z.string().nullable(),
  observed_at: z.string().nullable(),
})

export type InputValue = z.infer<typeof InputValueSchema>

export const PredictionItemSchema = z.object({
  datetime: z.string(),
  predicted_load_mw: z.number(),
  // weather field → weather reference point alias → value and source
  inputs: z.record(z.string(), z.record(z.string(), InputValueSchema)),
})

export type PredictionItem = z.infer<typeof PredictionItemSchema>

export const PredictionRequestSchema = z.object({
  horizon_hours: z.number().int().min(1).max(168).default(24),
})

export type PredictionRequest = z.infer<typeof PredictionRequestSchema>

export const PredictionResponseSchema = z.object({
  status: z.string(),
  task_id: z.string(),
  task_type: z.string(),
  output_contract: z.string(),
  subject: z.string(),
  mode: z.string(),
  model_sha256: z.string(),
  predictions: z.array(PredictionItemSchema),
})

export type PredictionResponse = z.infer<typeof PredictionResponseSchema>

// GET /monitoring (docs/reference/rest-api.md §6): the latest monitoring report of each task.
export const MonitoringWarningSchema = z.object({
  source: z.enum(['health', 'no_platform_win', 'desired_not_in_effect', 'not_loaded']),
  detail: z.string(),
})

export const ServingModelSchema = z.object({
  sha256: z.string(),
  provenance: z.enum(['platform', 'handoff']),
  activation_id: z.number().int(),
  activated_at: z.string(),
  training_cutoff: z.string(),
  training_cutoff_age_hours: z.number(),
  pinned: z.boolean(),
  pinned_platform: z.boolean(),
  standby_platform_sha256: z.string().nullable(),
  standby_platform_changed: z.boolean().nullable(),
})

export const ModelEvaluationSchema = z.object({
  target: z.enum(['serving', 'platform']),
  sha256: z.string(),
  provenance: z.enum(['platform', 'handoff']),
  training_cutoff: z.string(),
  core_metric: z.string(),
  core_metric_value: z.number().nullable(),
  health_status: z.enum(['HEALTHY', 'WARNING']).nullable(),
  health_reason: z.string(),
  window_start: z.string().nullable(),
  window_end: z.string().nullable(),
  origins: z.number().int(),
  beats_serving: z.boolean().nullable(),
})

export const MonitoringReportSchema = z.object({
  task_id: z.string(),
  as_of: z.string(),
  status: z.enum(['HEALTHY', 'WARNING']),
  warnings: z.array(MonitoringWarningSchema),
  serving: ServingModelSchema.nullable(),
  evaluations: z.array(ModelEvaluationSchema),
  unevaluated: z
    .array(z.object({ target: z.enum(['serving', 'platform']), sha256: z.string(), reason: z.string() }))
    .optional()
    .default([]),
  desired: z.object({
    pinned_model: z.string().nullable(),
    outcome: z.string(),
    desired_sha256: z.string().nullable(),
    rejection: z.string().nullable(),
    detail: z.string(),
  }),
  load: z
    .object({
      activation_id: z.number().int(),
      loaded: z.boolean(),
      deadline: z.string(),
      latest_failure: z.string().nullable(),
    })
    .nullable(),
  platform_days_without_win: z.number().int(),
  track_record: z
    .object({
      sha256: z.string(),
      core_metric: z.string(),
      core_metric_value: z.number().nullable(),
      pairs: z.number().int(),
      window_start: z.string(),
      window_end: z.string(),
    })
    .nullable(),
})

export const MonitoringResponseSchema = z.object({
  tasks: z.array(
    z.object({
      task_id: z.string(),
      report: MonitoringReportSchema.nullable(),
      error: z.string().nullable(),
    }),
  ),
})

export type MonitoringReport = z.infer<typeof MonitoringReportSchema>
export type ModelEvaluation = z.infer<typeof ModelEvaluationSchema>
export type MonitoringResponse = z.infer<typeof MonitoringResponseSchema>
