// Gallery sign-in for CloudFront. GET shows the form; POST checks the stack key from Secrets Manager and issues
// CloudFront signed cookies, which the distribution's key group requires on every other path.
import {createHash,timingSafeEqual} from 'node:crypto'
import {GetSecretValueCommand,SecretsManagerClient} from '@aws-sdk/client-secrets-manager'
import {signedCookies} from './cookies.mjs'

const secrets = new SecretsManagerClient({})
let cache = {until:0}

async function material() {
  if (cache.until > Date.now()) return cache
  const read = async id=>(await secrets.send(new GetSecretValueCommand({SecretId:id}))).SecretString
  const [key,signing] = await Promise.all([read(process.env.ACCESS_KEY_SECRET),read(process.env.SIGNING_KEY_SECRET)])
  cache = {key:createHash('sha256').update(key).digest(),signing,until:Date.now()+5*60*1000}
  return cache
}

const page = error=>`<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Claude Context</title><style>
body{margin:0;min-height:100vh;display:grid;place-items:center;font:16px/1.5 system-ui,sans-serif;background:#16131a;color:#f3eee6}
form{width:min(22rem,90vw);display:grid;gap:.75rem}h1{font-size:1.4rem;margin:0 0 .5rem}
input,button{font:inherit;padding:.65rem .8rem;border-radius:.5rem;border:1px solid #4a4250;background:#221d28;color:inherit}
button{background:#eeb85d;color:#16131a;border:0;font-weight:600;cursor:pointer}p{margin:0;color:#ff9a8a}small{color:#a59cae}
</style></head><body><form method="post" action="/login"><h1>Claude Context</h1>
<label for="key">Password</label><input id="key" name="key" type="password" autocomplete="current-password" autofocus required>
${error?'<p>That password is not right.</p>':''}<button type="submit">Open</button><small>Hosted in your own AWS account.</small></form></body></html>`

const headers = {'Content-Type':'text/html; charset=utf-8','Cache-Control':'no-store','X-Frame-Options':'DENY','X-Content-Type-Options':'nosniff'}

export async function handler(event) {
  const method = event.requestContext?.http?.method
  const path = event.rawPath || '/login'
  if (method==='POST' && path==='/logout') {
    const expired = ['CloudFront-Policy','CloudFront-Signature','CloudFront-Key-Pair-Id'].map(name=>`${name}=; Path=/; Max-Age=0; Secure; HttpOnly; SameSite=Strict`)
    return {statusCode:303,headers:{...headers,Location:'/login'},cookies:expired,body:''}
  }
  if (method!=='POST') return {statusCode:200,headers,body:page(false)}
  const raw = event.isBase64Encoded?Buffer.from(event.body||'','base64').toString():(event.body||'')
  const candidate = new URLSearchParams(raw).get('key') || ''
  const {key,signing} = await material()
  if (!timingSafeEqual(createHash('sha256').update(candidate).digest(),key)) {
    await new Promise(done=>setTimeout(done,800))
    return {statusCode:401,headers,body:page(true)}
  }
  return {statusCode:303,headers:{...headers,Location:'/index.html'},cookies:signedCookies(signing,process.env.KEY_PAIR_ID),body:''}
}
