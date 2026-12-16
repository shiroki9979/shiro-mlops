import { readdirSync, readFileSync } from 'node:fs'
import { join, resolve } from 'node:path'
import { describe, expect, it } from 'vitest'
import { z } from 'zod'
import { incompatiblePublishedFiles, PUBLISHED_SCHEMAS } from '@/schemas/published-compat'
import { ForecastTrackRecordSchema, LatestIssuedForecastSchema } from '@/schemas/published'

// The site and the exported JSON go live at different times (ADR-0020 §2.8), so this site must read
// what the previous exporter wrote. A release PR's CI points PREVIOUS_PUBLISHED_DIR at main's
// tests/fixtures/published/; elsewhere it checks this branch's own fixtures.
const PREVIOUS_PUBLISHED_DIR =
  process.env.PREVIOUS_PUBLISHED_DIR ?? resolve(__dirname, '../../../../../tests/fixtures/published')

function readDocuments(dir: string): Record<string, unknown> {
  return Object.fromEntries(
    readdirSync(dir)
      .filter((name) => name.endsWith('.json'))
      .map((name) => [name, JSON.parse(readFileSync(join(dir, name), 'utf8'))]),
  )
}

const previous = readDocuments(PREVIOUS_PUBLISHED_DIR)

describe('cross-release compatibility of the published JSON', () => {
  it('reads every file the previous exporter published', () => {
    expect(Object.keys(previous)).not.toHaveLength(0)
    expect(incompatiblePublishedFiles(previous)).toEqual([])
  })

  it('fails when a schema makes a field the previous export lacks required', () => {
    const stricter = {
      ...PUBLISHED_SCHEMAS,
      'forecast_track_record.json': ForecastTrackRecordSchema.and(
        z.object({ model_sha256: z.string() }),
      ),
    }
    const documents = readDocuments(resolve(__dirname, '../../../../../tests/fixtures/published'))

    expect(incompatiblePublishedFiles(documents, stricter)).toEqual(['forecast_track_record.json'])
  })

  it('passes when the new field is optional', () => {
    const tolerant = {
      ...PUBLISHED_SCHEMAS,
      'latest_issued_forecast.json': LatestIssuedForecastSchema.and(
        z.object({ model_sha256: z.string().optional() }),
      ),
    }
    const documents = readDocuments(resolve(__dirname, '../../../../../tests/fixtures/published'))

    expect(incompatiblePublishedFiles(documents, tolerant)).toEqual([])
  })

  it('ignores a previously published file this site no longer reads', () => {
    expect(incompatiblePublishedFiles({ 'retired.json': { anything: true } })).toEqual([])
  })
})
