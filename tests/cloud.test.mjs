import assert from 'node:assert/strict'
import {test} from 'node:test'
import {createVerify,generateKeyPairSync} from 'node:crypto'
import {signedCookies} from '../cloud/login/cookies.mjs'
import {loginPage} from '../cloud/login/page.mjs'
import {connectPage,gallerySessions} from '../cloud/render/gallery.mjs'

test('login issues verifiable CloudFront signed cookies that are Secure and HttpOnly',()=>{
  const {privateKey,publicKey} = generateKeyPairSync('rsa',{modulusLength:2048})
  const cookies = signedCookies(privateKey.export({type:'pkcs1',format:'pem'}),'K123',Date.UTC(2026,0,1))
  const value = name=>cookies.find(c=>c.startsWith(name+'=')).split(';')[0].slice(name.length+1)
  const unsafe = text=>Buffer.from(text.replaceAll('-','+').replaceAll('_','=').replaceAll('~','/'),'base64')
  const policy = unsafe(value('CloudFront-Policy'))
  assert.equal(JSON.parse(policy).Statement[0].Condition.DateLessThan['AWS:EpochTime'],Date.UTC(2026,0,1)/1000+12*3600)
  assert.ok(createVerify('RSA-SHA1').update(policy).verify(publicKey,unsafe(value('CloudFront-Signature'))))
  assert.equal(value('CloudFront-Key-Pair-Id'),'K123')
  for (const cookie of cookies) assert.match(cookie,/Secure; HttpOnly; SameSite=Lax/)
})

test('render rebuilds gallery sessions with the latest session row and deduplicated messages',()=>{
  const sessions = [{id:'s',title:'Old',kind:'Claude Code',pushed_at:'1'},{id:'s',title:'New',kind:'Claude Code',pushed_at:'2'},
    {id:'empty',title:'x',kind:'Cowork',pushed_at:'1'}]
  const message = (uuid,ts,role,text)=>({uuid,session_id:'s',ts,role,text})
  const result = gallerySessions(sessions,[message('b','2026-01-02','assistant','two'),message('a','2026-01-01','user','one'),
    message('a','2026-01-01','user','one'),message('z','2026-01-01','user','orphan')].map((m,i)=>i===3?{...m,session_id:'gone'}:m))
  assert.deepEqual(result,[{id:'s',title:'New',kind:'Claude Code',date:'2026-01-01',turns:[[false,'2026-01-01','one'],[true,'2026-01-02','two']]}])
})

test('connect page escapes values and names the IAM proxy',()=>{
  const html = connectPage({query:'https://q/mcp?a=<b>',ingest:'https://i/mcp',region:'us-east-1'})
  assert.ok(!html.includes('<b>'))
  assert.match(html,/mcp-proxy-for-aws@latest https:\/\/q\/mcp\?a=&lt;b&gt; --service bedrock-agentcore/)
})

test('sign-in page points at aws open and shows a password form only when the stack has one',()=>{
  assert.match(loginPage(),/context\.py aws open/)
  assert.ok(!loginPage().includes('type="password"'))
  assert.ok(loginPage({password:true}).includes('type="password"'))
  assert.match(loginPage({expired:true}),/expired or was already used/)
})
