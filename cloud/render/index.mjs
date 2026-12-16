// Scheduled gallery render. When new batches have arrived since the last render, rebuild the self-contained gallery
// from raw/ in the data bucket with the same render.mjs the local app uses, and publish it to the site bucket.
import {mkdir,readdir,readFile,rm,writeFile} from 'node:fs/promises'
import {join} from 'node:path'
import {GetObjectCommand,ListObjectsV2Command,PutObjectCommand,S3Client} from '@aws-sdk/client-s3'
import {renderGallery} from './scripts/render.mjs'
import {connectPage,gallerySessions} from './gallery.mjs'

const s3 = new S3Client({})
const {DATA_BUCKET,SITE_BUCKET,QUERY_MCP_URL,INGEST_MCP_URL,REGION} = process.env

async function list(prefix) {
  const objects = []
  let token
  do {
    const page = await s3.send(new ListObjectsV2Command({Bucket:DATA_BUCKET,Prefix:prefix,ContinuationToken:token}))
    objects.push(...(page.Contents||[]))
    token = page.NextContinuationToken
  } while (token)
  return objects
}

async function text(bucket,key) {
  try {
    return await (await s3.send(new GetObjectCommand({Bucket:bucket,Key:key}))).Body.transformToString()
  } catch (error) {
    if (error.name==='NoSuchKey') return null
    throw error
  }
}

async function rows(kind) {
  const out = []
  for (const object of await list(`raw/${kind}/`)) {
    for (const line of (await text(DATA_BUCKET,object.Key)).split('\n')) if (line) out.push(JSON.parse(line))
  }
  return out
}

export async function handler() {
  const objects = await list('raw/')
  const latest = objects.reduce((max,o)=>o.LastModified>max?o.LastModified:max,new Date(0)).toISOString()
  const marker = JSON.parse(await text(DATA_BUCKET,'render/last.json') || '{}')
  if (marker.latest===latest && objects.length===marker.objects) return {status:'unchanged'}
  const workspace = '/tmp/gallery-workspace'
  await rm(workspace,{recursive:true,force:true})
  await mkdir(join(workspace,'data'),{recursive:true})
  const sessions = gallerySessions(await rows('sessions'),await rows('messages'))
  await writeFile(join(workspace,'data/sessions.json'),JSON.stringify(sessions))
  await writeFile(join(workspace,'data/search-results.json'),'[]')
  const counts = sessions.length ? await renderGallery(workspace,join(workspace,'gallery'),true) : {sessions:0}
  const files = sessions.length ? await readdir(join(workspace,'gallery')) : []
  for (const name of files.filter(name=>name.endsWith('.html'))) {
    await s3.send(new PutObjectCommand({Bucket:SITE_BUCKET,Key:name,Body:await readFile(join(workspace,'gallery',name)),
      ContentType:'text/html; charset=utf-8',CacheControl:'no-store'}))
  }
  await s3.send(new PutObjectCommand({Bucket:SITE_BUCKET,Key:'connect.html',Body:connectPage({query:QUERY_MCP_URL,ingest:INGEST_MCP_URL,region:REGION}),
    ContentType:'text/html; charset=utf-8',CacheControl:'no-store'}))
  await s3.send(new PutObjectCommand({Bucket:DATA_BUCKET,Key:'render/last.json',Body:JSON.stringify({latest,objects:objects.length,...counts})}))
  return {status:'rendered',...counts}
}
