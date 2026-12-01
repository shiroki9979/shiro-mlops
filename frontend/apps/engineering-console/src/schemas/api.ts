import { z } from 'zod'

export const HealthResponseSchema = z.object({
  status: z.string(),
  version: z.string(),
  environment: z.string(),
  model_loaded: z.boolean(),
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
  horizon_hours: z.number().int(),
  subject: z.string(),
  predictions: z.array(PredictionItemSchema),
})

export type PredictionResponse = z.infer<typeof PredictionResponseSchema>
