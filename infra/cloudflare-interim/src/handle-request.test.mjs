// Offline tests for the interim Worker's routing (forecast-view-hosting.md §7). S3 and the static
// assets binding are fakes, so the tests need neither node_modules nor AWS credentials.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { describe, it } from 'node:test'

import { PUBLISHED_CACHE_CONTROL, SECURITY_HEADERS, handleRequest } from './handle-request.js'

const ORIGIN = 'https://shiro-mlops-forecast-view.example.workers.dev'

function fakeS3(response) {
  const calls = []
  return {
    calls,
    getObject: async (key, method) => {
      calls.push({ key, method })
      return typeof response === 'function' ? response() : response
    },
  }
}

function fakeAssets() {
  const requests = []
  return {
    requests,
    fetch: async (request) => {
      requests.push(request)
      return new Response('asset', { status: 200 })
    },
  }
}

function s3Error(status, code) {
  return new Response(`<?xml version="1.0"?><Error><Code>${code}</Code></Error>`, {
    status,
    headers: { 'Content-Type': 'application/xml' },
  })
}

async function send(path, { method = 'GET', s3 = fakeS3(new Response('{}')), assets = fakeAssets() } = {}) {
  const response = await handleRequest(new Request(ORIGIN + path, { method }), { s3, assets })
  return { response, s3, assets }
}

function assertSecurityHeaders(response) {
  for (const [name, value] of Object.entries(SECURITY_HEADERS)) {
    assert.equal(response.headers.get(name), value, name)
  }
}

describe('/published/*', () => {
  it('reads the object under published/ and serves it with a 60 second Cache-Control', async () => {
    const object = new Response('{"issued_at":null}', {
      headers: { 'Content-Type': 'application/json', ETag: '"abc"' },
    })
    const { response, s3 } = await send('/published/latest_issued_forecast.json', { s3: fakeS3(object) })

    assert.deepEqual(s3.calls, [{ key: 'published/latest_issued_forecast.json', method: 'GET' }])
    assert.equal(response.status, 200)
    assert.equal(await response.text(), '{"issued_at":null}')
    assert.equal(response.headers.get('Content-Type'), 'application/json')
    assert.equal(response.headers.get('ETag'), '"abc"')
    assert.equal(response.headers.get('Cache-Control'), PUBLISHED_CACHE_CONTROL)
    assertSecurityHeaders(response)
  })

  it('passes HEAD through to S3', async () => {
    const { response, s3 } = await send('/published/forecast_track_record.json', { method: 'HEAD' })

    assert.deepEqual(s3.calls, [{ key: 'published/forecast_track_record.json', method: 'HEAD' }])
    assert.equal(response.status, 200)
  })

  it('never falls back to the static assets', async () => {
    const { assets } = await send('/published/latest_issued_forecast.json')

    assert.equal(assets.requests.length, 0)
  })

  // Without s3:ListBucket, S3 answers a missing key with 403 AccessDenied rather than 404.
  for (const [status, code] of [
    [403, 'AccessDenied'],
    [404, 'NoSuchKey'],
  ]) {
    it(`answers S3 ${status} ${code} with 404 and the security headers`, async () => {
      const { response } = await send('/published/missing.json', { s3: fakeS3(() => s3Error(status, code)) })

      assert.equal(response.status, 404)
      assertSecurityHeaders(response)
    })
  }

  it('answers a HEAD for a missing object with 404', async () => {
    const { response } = await send('/published/missing.json', {
      method: 'HEAD',
      s3: fakeS3(new Response(null, { status: 403 })),
    })

    assert.equal(response.status, 404)
  })

  // A rejected key or signature is a misconfiguration, not a missing export.
  for (const [status, code] of [
    [403, 'InvalidAccessKeyId'],
    [403, 'SignatureDoesNotMatch'],
    [500, 'InternalError'],
  ]) {
    it(`answers S3 ${status} ${code} with 502 and logs the S3 error code`, async (t) => {
      const logged = t.mock.method(console, 'error', () => {})
      const { response } = await send('/published/latest_issued_forecast.json', {
        s3: fakeS3(() => s3Error(status, code)),
      })

      assert.equal(response.status, 502)
      assertSecurityHeaders(response)
      assert.match(logged.mock.calls[0].arguments[0], new RegExp(`HTTP ${status} ${code}$`))
    })
  }

  for (const path of ['/published/', '/published/nested/file.json', '/published/a%20b.json']) {
    it(`answers ${path} with 404 without calling S3`, async () => {
      const { response, s3 } = await send(path)

      assert.equal(response.status, 404)
      assert.equal(s3.calls.length, 0)
    })
  }

  it('rejects methods other than GET and HEAD without calling S3', async () => {
    const { response, s3 } = await send('/published/latest_issued_forecast.json', { method: 'POST' })

    assert.equal(response.status, 405)
    assert.equal(response.headers.get('Allow'), 'GET, HEAD')
    assert.equal(s3.calls.length, 0)
    assertSecurityHeaders(response)
  })
})

describe('other paths', () => {
  for (const path of ['/', '/history', '/assets/index-abc.js', '/publishedx']) {
    it(`hands ${path} to the static assets unchanged`, async () => {
      const { response, s3, assets } = await send(path)

      assert.equal(await response.text(), 'asset')
      assert.equal(assets.requests.length, 1)
      assert.equal(assets.requests[0].url, ORIGIN + path)
      assert.equal(s3.calls.length, 0)
    })
  }
})

describe('security headers', () => {
  // _headers covers the static assets and SECURITY_HEADERS the Worker's own responses; Cloudflare
  // applies _headers only to the former, so the two lists must stay identical.
  it('match the /* rule of _headers', () => {
    const lines = readFileSync(new URL('../_headers', import.meta.url), 'utf8').split('\n')
    const start = lines.indexOf('/*')
    assert.notEqual(start, -1, '_headers must have a /* rule')
    const rule = {}
    for (const line of lines.slice(start + 1)) {
      if (!line.startsWith('  ')) break
      const [name, ...value] = line.trim().split(': ')
      rule[name] = value.join(': ')
    }
    delete rule['Cache-Control']

    assert.deepEqual(rule, SECURITY_HEADERS)
  })
})
