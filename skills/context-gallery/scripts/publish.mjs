// Public snapshots. Each publishable experience has a manifest: the fields it may carry and the rules applied to them.
// Anything not listed is dropped here, at build time, on the person's own machine; the public plane only ever receives
// the output. Pure functions first, then a small CLI used by context_publish.py.
import {mkdir,readFile,writeFile} from 'node:fs/promises'
import {join} from 'node:path'
import {fileURLToPath} from 'node:url'

export const MANIFESTS = {
  vocabulary: {
    title:'Vocabulary mosaic', page:'word-pulse.html', dataset:'vocabulary.json',
    shows:['Words you and Claude used, as a playback of tiles',
      'Only words used in at least {minSessions} different sessions',
      'Each message as a bag of words in a fixed order, so sentences cannot be read back',
      'Times rounded to the hour; whether a word came from you or from Claude'],
    removes:['Message text and word order','Session titles, IDs and projects','Rare words, numbers, long tokens and hashes',
      'Your username, machine name, project names and any words on your deny list'],
  },
  filmstrip: {
    title:'Search filmstrip', page:'search-filmstrip.html', dataset:'filmstrip.json',
    shows:['Screenshots of public web pages that came up in web searches','Each page title, host and address without its query',
      'The day it came up'],
    removes:['Session titles and IDs','Query strings and fragments','Anything not served over https'],
  },
}

const HOUR = 3600*1000
const DEFAULT_PATTERNS = [/\d{4,}/u, /^[a-f0-9]{8,}$/u, /^.{25,}$/u, /[0-9].*[a-z].*[0-9]/u]

export function publicVocabulary(words,{minSessions=3,deny=[]}={}) {
  const denied = new Set(deny.map(word=>word.normalize('NFKC').toLowerCase()))
  const seen = new Map()
  words.sessions.forEach((session,index)=>{
    for (const [, , ids] of session.messages) for (const id of ids) {
      const sessions = seen.get(id) || new Set()
      sessions.add(index)
      seen.set(id,sessions)
    }
  })
  const remap = new Map()
  const vocabulary = []
  const dropped = {rare:0,pattern:0,denied:0}
  words.vocabulary.forEach((word,id)=>{
    if (denied.has(word)) dropped.denied++
    else if (DEFAULT_PATTERNS.some(pattern=>pattern.test(word))) dropped.pattern++
    else if ((seen.get(id)?.size || 0) < minSessions) dropped.rare++
    else {
      remap.set(id,vocabulary.length)
      vocabulary.push(word)
    }
  })
  let tokens = 0
  const sessions = []
  for (const session of words.sessions) {
    const messages = []
    for (const [timestamp,assistant,ids] of session.messages) {
      const kept = ids.filter(id=>remap.has(id)).map(id=>remap.get(id)).sort((a,b)=>a-b)
      if (kept.length) messages.push([Math.floor(timestamp/HOUR)*HOUR,assistant,kept])
    }
    const count = messages.reduce((sum,message)=>sum+message[2].length,0)
    if (count) {
      sessions.push({title:session.kind+' session',kind:session.kind,messages,count})
      tokens += count
    }
  }
  // Order by first hour; titles, IDs and projects are already gone, and the player picks sessions at random.
  sessions.sort((a,b)=>a.messages[0][0]-b.messages[0][0])
  return {data:{vocabulary,sessions,tokens},
    report:{words_kept:vocabulary.length,words_dropped:dropped,sessions:sessions.length,tokens,minSessions}}
}

export function vocabularySnapshot(publicData,limit=5000) {
  const uses = new Map(), sessionsPerWord = new Map(), byKind = {}, months = {}
  publicData.sessions.forEach((session,index)=>{
    for (const [timestamp,assistant,ids] of session.messages) {
      const month = new Date(timestamp).toISOString().slice(0,7)
      months[month] = (months[month]||0)+ids.length
      byKind[session.kind] = (byKind[session.kind]||0)+ids.length
      for (const id of ids) {
        uses.set(id,(uses.get(id)||0)+1)
        const set = sessionsPerWord.get(id) || new Set()
        set.add(index)
        sessionsPerWord.set(id,set)
      }
    }
  })
  const words = [...uses].sort((a,b)=>b[1]-a[1]).slice(0,limit)
    .map(([id,count])=>[publicData.vocabulary[id],count,sessionsPerWord.get(id).size])
  return {experience:'vocabulary',totals:{sessions:publicData.sessions.length,tokens:publicData.tokens,
    distinct_words:publicData.vocabulary.length},by_kind:byKind,months,words}
}

export function publicFilmstrip(filmstrip) {
  const images = []
  for (const image of filmstrip.images) {
    let url
    try { url = new URL(image.url) } catch { continue }
    if (url.protocol!=='https:' || !image.src?.startsWith('data:image/jpeg;base64,')) continue
    images.push({id:String(images.length),host:url.host,url:url.origin+url.pathname,title:image.title||url.host,
      observed:String(image.observed).slice(0,10)+'T00:00:00Z',captured:String(image.captured||image.observed).slice(0,10),
      src:image.src})
  }
  return {data:{images,eligible:images.length,attempted:images.length},report:{images:images.length,dropped:filmstrip.images.length-images.length}}
}

export function filmstripSnapshot(publicData) {
  return {experience:'filmstrip',totals:{pages:publicData.images.length},
    pages:publicData.images.map(({host,url,title,observed})=>({host,url,title,observed:observed.slice(0,10)}))}
}

const inlineJson = value=>JSON.stringify(value).replaceAll('<','\\u003c')

export async function buildExperience(workspace,experience,outDir,rules) {
  const manifest = MANIFESTS[experience]
  if (!manifest) throw new Error('Unknown experience: '+experience)
  const source = JSON.parse(await readFile(join(workspace,'data',manifest.dataset),'utf8'))
  let built, snapshot
  if (experience==='vocabulary') {
    built = publicVocabulary(source,rules)
    snapshot = vocabularySnapshot(built.data)
  } else {
    // The filmstrip's private dataset points at local capture files; embed them so the public page is self-contained.
    const images = []
    for (const image of source.images) {
      const file = image.src?.split('/').pop()
      if (!/^[a-f0-9]{16}\.jpg$/.test(file||'')) continue
      const bytes = await readFile(join(workspace,'captures',file))
      images.push({...image,src:'data:image/jpeg;base64,'+bytes.toString('base64')})
    }
    built = publicFilmstrip({...source,images})
    snapshot = filmstripSnapshot(built.data)
  }
  const assets = new URL('../assets/app/',import.meta.url)
  const html = (await readFile(new URL(manifest.page,assets),'utf8')).replace('/*DATA*/',()=>inlineJson(built.data))
  await mkdir(outDir,{recursive:true,mode:0o700})
  await writeFile(join(outDir,'index.html'),html,{mode:0o600})
  await writeFile(join(outDir,'snapshot.json'),JSON.stringify(snapshot),{mode:0o600})
  const words = experience==='vocabulary' ? snapshot.words.slice(0,60).map(([word])=>word) : undefined
  return {...built.report,experience,title:manifest.title,shows:manifest.shows.map(line=>line.replace('{minSessions}',rules.minSessions??3)),
    removes:manifest.removes,...(words?{top_words:words}:{})}
}

if (process.argv[1]===fileURLToPath(import.meta.url)) {
  const [workspace,experience,outDir,rules] = process.argv.slice(2)
  console.log(JSON.stringify(await buildExperience(workspace,experience,outDir,JSON.parse(rules||'{}'))))
}
