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

test('public vocabulary keeps only shared, non-identifying words, as bags of words on the hour',async ()=>{
  const {publicVocabulary,vocabularySnapshot,publicFilmstrip} = await import('../skills/context-gallery/scripts/publish.mjs')
  const vocabulary = ['the','secret','plan','alpha-project','deadbeefcafe','neal']
  const message = (ts,assistant,ids)=>[ts,assistant,ids]
  const sessions = [0,1,2].map(n=>({title:'Private title '+n,kind:'Claude Code',count:0,
    messages:[message(Date.UTC(2026,0,1,10,n*7,13),0,[2,0,1,3,4,5]),message(Date.UTC(2026,0,1,11),1,n===0?[1]:[0])]}))
  sessions[2].messages[0][2] = [2,0,3,4,5]  // "secret" appears in only two sessions
  const {data,report} = publicVocabulary({vocabulary,sessions,tokens:0},{minSessions:3,deny:['Alpha-Project','neal']})
  assert.deepEqual(data.vocabulary,['the','plan'])
  assert.deepEqual(report.words_dropped,{rare:1,pattern:1,denied:2})
  assert.deepEqual(data.sessions[0].messages[0],[Date.UTC(2026,0,1,10),0,[0,1]])  // sorted ids, hour stamp
  assert.ok(data.sessions.every(session=>session.title==='Claude Code session'))
  const snapshot = vocabularySnapshot(data)
  assert.deepEqual(snapshot.words[0],['the',5,3])
  assert.equal(snapshot.totals.distinct_words,2)
  const film = publicFilmstrip({images:[
    {url:'https://example.com/a/b?q=private#x',title:'A',observed:'2026-01-02T03:04:05Z',src:'data:image/jpeg;base64,AA'},
    {url:'http://plain.example/',title:'B',observed:'2026-01-02',src:'data:image/jpeg;base64,AA'},
    {url:'https://example.com/c',title:'C',observed:'2026-01-02',src:'../captures/x.jpg'}]})
  assert.deepEqual(film.data.images.map(image=>[image.url,image.observed]),[['https://example.com/a/b','2026-01-02T00:00:00Z']])
  assert.equal(film.report.dropped,2)
})
