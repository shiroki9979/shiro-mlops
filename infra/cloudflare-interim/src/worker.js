// Entry of the interim Worker (docs/reference/forecast-view-hosting.md §7): wires S3 signing and
// the static assets binding into handle-request.js, which holds the routing.
import { AwsClient } from 'aws4fetch'

import { handleRequest } from './handle-request.js'

export default {
  /**
   * @param {Request} request
   * @param {{
   *   ASSETS: { fetch(request: Request): Promise<Response> },
   *   AWS_ACCESS_KEY_ID: string,
   *   AWS_SECRET_ACCESS_KEY: string,
   *   AWS_REGION: string,
   *   S3_BUCKET: string,
   * }} env
   */
  fetch(request, env) {
    const aws = new AwsClient({
      accessKeyId: env.AWS_ACCESS_KEY_ID,
      secretAccessKey: env.AWS_SECRET_ACCESS_KEY,
      service: 's3',
      region: env.AWS_REGION,
    })
    const bucketUrl = `https://${env.S3_BUCKET}.s3.${env.AWS_REGION}.amazonaws.com/`
    const s3 = {
      getObject: (key, method) => aws.fetch(bucketUrl + key, { method }),
    }
    return handleRequest(request, { s3, assets: env.ASSETS })
  },
}
