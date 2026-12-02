import type { z } from 'zod'
import {
  FORECAST_TRACK_RECORD_FILE,
  ForecastTrackRecordSchema,
  LATEST_ISSUED_FORECAST_FILE,
  LatestIssuedForecastSchema,
} from './published'

// Every `/published/` file the site reads, by file name (data-contracts §6).
export const PUBLISHED_SCHEMAS: Record<string, z.ZodTypeAny> = {
  [LATEST_ISSUED_FORECAST_FILE]: LatestIssuedForecastSchema,
  [FORECAST_TRACK_RECORD_FILE]: ForecastTrackRecordSchema,
}

// Names the published documents this site's schemas reject (data-contracts §6.3). A file the site
// no longer reads is not checked.
export function incompatiblePublishedFiles(
  documents: Record<string, unknown>,
  schemas: Record<string, z.ZodTypeAny> = PUBLISHED_SCHEMAS,
): string[] {
  return Object.entries(documents)
    .filter(([fileName, document]) => {
      const schema = schemas[fileName]
      return schema !== undefined && !schema.safeParse(document).success
    })
    .map(([fileName]) => fileName)
    .sort()
}
