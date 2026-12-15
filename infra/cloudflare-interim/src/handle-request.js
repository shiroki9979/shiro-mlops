// Routing of the interim Worker (docs/reference/forecast-view-hosting.md §7): /published/* is read
// from S3, everything else goes to the static assets. Kept free of aws4fetch so that
// scripts/infra_check.sh can run the tests with plain `node --test`.

// SYNC: infra/cloudflare-interim/_headers, docs/reference/forecast-view-hosting.md
// Cloudflare applies _headers only to static asset responses, never to ones the Worker builds.
export const SECURITY_HEADERS = Object.freeze({
  'Referrer-Policy': 'strict-origin-when-cross-origin',
  'Strict-Transport-Security': 'max-age=31536000',
  'X-Content-Type-Options': 'nosniff',
  'X-Frame-Options': 'SAMEORIGIN',
  'X-XSS-Protection': '1; mode=block',
})

// SYNC: frontend/nginx.conf, infra/terraform/main.tf
export const PUBLISHED_CACHE_CONTROL = 'public, max-age=60'

const PUBLISHED_PREFIX = '/published/'
// The export writes flat file names; anything else cannot exist, so S3 is not asked.
const PUBLISHED_FILE_NAME = /^[A-Za-z0-9][A-Za-z0-9._-]*$/
const FORWARDED_OBJECT_HEADERS = ['Content-Type', 'Content-Length', 'ETag', 'Last-Modified']

/**
 * @param {Request} request
 * @param {{
 *   s3: { getObject(key: string, method: string): Promise<Response> },
 *   assets: { fetch(request: Request): Promise<Response> },
 * }} deps
 */
export async function handleRequest(request, { s3, assets }) {
  const { pathname } = new URL(request.url)
  if (!pathname.startsWith(PUBLISHED_PREFIX)) {
    return assets.fetch(request)
  }
  if (request.method !== 'GET' && request.method !== 'HEAD') {
    return workerResponse(405, { Allow: 'GET, HEAD' })
  }
  const fileName = pathname.slice(PUBLISHED_PREFIX.length)
  if (!PUBLISHED_FILE_NAME.test(fileName)) {
    return workerResponse(404)
  }
  return servePublished(await s3.getObject(`published/${fileName}`, request.method))
}

/** @param {Response} object */
async function servePublished(object) {
  if (object.ok) {
    const headers = { 'Cache-Control': PUBLISHED_CACHE_CONTROL }
    for (const name of FORWARDED_OBJECT_HEADERS) {
      const value = object.headers.get(name)
      if (value !== null) headers[name] = value
    }
    return workerResponse(200, headers, object.body)
  }
  const code = s3ErrorCode(await object.text())
  // WHY-NOT(MISSING_OBJECT_CODES): a 403 is not always a missing object. Without s3:ListBucket, S3
  // answers a missing key with AccessDenied, but a wrong key or signature is also a 403; mapping
  // those to 404 would hide the misconfiguration behind "no forecast yet".
  if (object.status === 404 || (object.status === 403 && MISSING_OBJECT_CODES.has(code))) {
    return workerResponse(404)
  }
  console.error(`S3 GetObject failed: HTTP ${object.status} ${code}`)
  return workerResponse(502)
}

// A HEAD response has no body, so a 403 there has no code and counts as missing.
const MISSING_OBJECT_CODES = new Set(['AccessDenied', ''])

/** @param {string} body */
function s3ErrorCode(body) {
  return /<Code>([^<]*)<\/Code>/.exec(body)?.[1] ?? ''
}

/**
 * @param {number} status
 * @param {Record<string, string>} [headers]
 * @param {BodyInit | null} [body]
 */
function workerResponse(status, headers = {}, body = null) {
  return new Response(body, { status, headers: { ...SECURITY_HEADERS, ...headers } })
}
