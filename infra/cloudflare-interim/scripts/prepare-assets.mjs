// Copies the Forecast View build and _headers into .assets/, the directory wrangler.jsonc serves.
// wrangler runs this as its build command before every `wrangler dev` and `wrangler deploy`.
// _headers is kept out of the build so that the S3 site upload never carries it.
import { cpSync, existsSync, rmSync } from 'node:fs'

const root = new URL('../', import.meta.url)
const build = new URL('../../frontend/apps/forecast-view/dist/', root)
const target = new URL('.assets/', root)

if (!existsSync(new URL('index.html', build))) {
  console.error(`No Forecast View build at ${build.pathname}; run \`make frontend-build\` first.`)
  process.exit(1)
}
rmSync(target, { recursive: true, force: true })
cpSync(build, target, { recursive: true })
cpSync(new URL('_headers', root), new URL('_headers', target))
