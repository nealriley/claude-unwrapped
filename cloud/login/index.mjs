// Gallery sign-in for CloudFront. The owner proves who they are with their AWS credentials: `context.py aws open`
// writes the hash of a random token to the handoff table (an IAM-authorised call) and opens /login/handoff?t=TOKEN.
// This function deletes that row (so each link works once, within 60 seconds) and issues CloudFront signed cookies,
// which the distribution's key group requires on every other path. A typed password is an optional fallback, enabled
// only when the stack was deployed with one (ACCESS_KEY_SECRET).
import {createHash,timingSafeEqual} from 'node:crypto'
import {ConditionalCheckFailedException,DeleteItemCommand,DynamoDBClient} from '@aws-sdk/client-dynamodb'
import {GetSecretValueCommand,SecretsManagerClient} from '@aws-sdk/client-secrets-manager'
import {signedCookies} from './cookies.mjs'
import {loginPage} from './page.mjs'

const secrets = new SecretsManagerClient({})
const dynamo = new DynamoDBClient({})
const {ACCESS_KEY_SECRET,SIGNING_KEY_SECRET,KEY_PAIR_ID,HANDOFF_TABLE} = process.env
const sha256 = value=>createHash('sha256').update(value).digest()
let cache = {until:0}

async function material() {
  if (cache.until > Date.now()) return cache
  const read = async id=>(await secrets.send(new GetSecretValueCommand({SecretId:id}))).SecretString
  const [signing,key] = await Promise.all([read(SIGNING_KEY_SECRET),ACCESS_KEY_SECRET?read(ACCESS_KEY_SECRET):null])
  cache = {signing,key:key&&sha256(key),until:Date.now()+5*60*1000}
  return cache
}

async function redeem(token) {
  if (!/^[A-Za-z0-9_-]{32,128}$/.test(token)) return false
  try {
    await dynamo.send(new DeleteItemCommand({
      TableName:HANDOFF_TABLE, Key:{id:{S:sha256(token).toString('hex')}},
      ConditionExpression:'attribute_exists(id) AND expires > :now',
      ExpressionAttributeValues:{':now':{N:String(Math.floor(Date.now()/1000))}},
    }))
    return true
  } catch (error) {
    if (error instanceof ConditionalCheckFailedException || error.name==='ConditionalCheckFailedException') return false
    throw error
  }
}

const headers = {'Content-Type':'text/html; charset=utf-8','Cache-Control':'no-store','X-Frame-Options':'DENY',
  'X-Content-Type-Options':'nosniff','Referrer-Policy':'no-referrer'}
const page = (status,options={})=>({statusCode:status,headers,body:loginPage({password:Boolean(ACCESS_KEY_SECRET),...options})})
const signedIn = async ()=>({statusCode:303,headers:{...headers,Location:'/index.html'},
  cookies:signedCookies((await material()).signing,KEY_PAIR_ID),body:''})

export async function handler(event) {
  const method = event.requestContext?.http?.method
  const path = event.rawPath || '/login'
  if (method==='POST' && path==='/logout') {
    const expired = ['CloudFront-Policy','CloudFront-Signature','CloudFront-Key-Pair-Id'].map(name=>`${name}=; Path=/; Max-Age=0; Secure; HttpOnly; SameSite=Lax`)
    return {statusCode:303,headers:{...headers,Location:'/login'},cookies:expired,body:''}
  }
  if (path==='/login/handoff') {
    const token = new URLSearchParams(event.rawQueryString||'').get('t') || ''
    if (await redeem(token)) return signedIn()
    await new Promise(done=>setTimeout(done,400))
    return page(401,{expired:true})
  }
  if (method!=='POST' || !ACCESS_KEY_SECRET) return page(200)
  const raw = event.isBase64Encoded?Buffer.from(event.body||'','base64').toString():(event.body||'')
  const candidate = new URLSearchParams(raw).get('key') || ''
  const {key} = await material()
  if (!timingSafeEqual(sha256(candidate),key)) {
    await new Promise(done=>setTimeout(done,800))
    return page(401,{wrong:true})
  }
  return signedIn()
}
