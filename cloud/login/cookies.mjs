// CloudFront signed cookies with a custom policy, valid for every path of the distribution's key group.
import {createSign} from 'node:crypto'

const HOURS = 12
const safe = value=>value.toString('base64').replaceAll('+','-').replaceAll('=','_').replaceAll('/','~')

export function signedCookies(privateKey,keyPairId,now=Date.now()) {
  const expires = Math.floor(now/1000)+HOURS*3600
  const policy = JSON.stringify({Statement:[{Resource:'https://*',Condition:{DateLessThan:{'AWS:EpochTime':expires}}}]})
  const signature = createSign('RSA-SHA1').update(policy).sign(privateKey)
  const attributes = `Path=/; Max-Age=${HOURS*3600}; Secure; HttpOnly; SameSite=Strict`
  return [
    `CloudFront-Policy=${safe(Buffer.from(policy))}; ${attributes}`,
    `CloudFront-Signature=${safe(signature)}; ${attributes}`,
    `CloudFront-Key-Pair-Id=${keyPairId}; ${attributes}`,
  ]
}
