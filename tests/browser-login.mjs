// Real-browser sign-in to the local server: the single-use link, then the typed-key fallback. Chrome caught two
// login bugs that HTTP-level tests missed (Origin: null under no-referrer, and a leaked POST body).
import assert from 'node:assert/strict'
import {execFileSync} from 'node:child_process'
import {mkdtemp,rm} from 'node:fs/promises'
import {tmpdir} from 'node:os'
import {join} from 'node:path'
import {chromium} from 'playwright-core'

const temp = await mkdtemp(join(tmpdir(),'context-login-'))
const workspace = join(temp,'workspace')
const env = {...process.env,HOME:join(temp,'home'),CLAUDE_CONTEXT_SECRET_BACKEND:'file',PYTHONDONTWRITEBYTECODE:'1'}
const python = process.env.PYTHON_BIN || 'python3'
const cli = (...args)=>execFileSync(python,['skills/context-gallery/scripts/context.py',...args,'--workspace',workspace],{env,encoding:'utf8'})
execFileSync(python,['-c','import sys; sys.path.insert(0,"tests"); from context_test import code_transcript; from pathlib import Path; code_transcript(Path(sys.argv[1]))',
  join(temp,'home/.claude/projects/-work-alpha')],{env})
let browser
try {
  cli('setup','--consent')
  cli('init','--backend','file','--port','0','--force')
  const {sign_in_link:link,url} = JSON.parse(cli('open','--no-browser','--print-link'))
  const executablePath = process.env.CHROME_BIN || (process.platform==='darwin'?'/Applications/Google Chrome.app/Contents/MacOS/Google Chrome':undefined)
  browser = await chromium.launch({executablePath})
  const page = await browser.newPage()
  const errors = []
  page.on('pageerror',error=>errors.push(error.message))
  await page.goto(link)
  assert.match(page.url(),/\/experiences\/index\.html$/)
  await page.goto(link)
  assert.match(await page.textContent('body'),/expired or was already used/)
  const fresh = await browser.newPage()
  await fresh.goto(url+'experiences/index.html')
  assert.match(fresh.url(),/\/login$/)
  await fresh.getByText('Sign in with your key instead').click()
  await fresh.getByLabel('Key').fill('not the key at all')
  await fresh.getByRole('button',{name:'Open'}).click()
  assert.match(await fresh.textContent('body'),/That key is not right/)
  await fresh.getByLabel('Key').fill(cli('key').trim())
  await fresh.getByRole('button',{name:'Open'}).click()
  await fresh.waitForURL(/\/experiences\/index\.html$/)
  assert.deepEqual(errors,[])
  console.log('Verified browser sign-in by single-use link (and its reuse refused) and by the typed-key fallback.')
} finally {
  if (browser) await browser.close()
  try { cli('stop') } catch {}
  await rm(temp,{recursive:true,force:true})
}
