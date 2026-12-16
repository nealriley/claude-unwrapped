// Pure helpers for the render function: rebuild gallery sessions from raw rows, and the connect page.
export function gallerySessions(sessionRows,messageRows) {
  const sessions = new Map()
  for (const row of sessionRows) {
    const current = sessions.get(row.id)
    if (!current || row.pushed_at>current.pushed_at) sessions.set(row.id,row)
  }
  const seen = new Set()
  const turns = new Map()
  for (const message of messageRows) {
    if (seen.has(message.uuid) || !sessions.has(message.session_id)) continue
    seen.add(message.uuid)
    if (!turns.has(message.session_id)) turns.set(message.session_id,[])
    turns.get(message.session_id).push([message.role==='assistant',message.ts,message.text])
  }
  const result = []
  for (const [id,list] of turns) {
    list.sort((a,b)=>a[1]<b[1]?-1:a[1]>b[1]?1:0)
    const session = sessions.get(id)
    result.push({id,title:session.title||'Untitled session',kind:session.kind,date:list[0][1].slice(0,10),turns:list})
  }
  return result.sort((a,b)=>a.turns.at(-1)[1]<b.turns.at(-1)[1]?1:-1)
}

const escape = value=>String(value).replace(/[&<>"]/g,ch=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'})[ch])

export function connectPage({query,ingest,region}) {
  const proxy = url=>`uvx mcp-proxy-for-aws@latest ${url} --service bedrock-agentcore --region ${region} --profile YOUR_PROFILE`
  const desktop = JSON.stringify({mcpServers:{'claude-context':{command:'uvx',args:['mcp-proxy-for-aws@latest',query,'--service','bedrock-agentcore','--region',region,'--profile','YOUR_PROFILE']}}},null,2)
  return `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Connect an MCP client</title><style>body{margin:0 auto;max-width:52rem;padding:2rem;font:16px/1.6 system-ui,sans-serif;background:#16131a;color:#f3eee6}
pre{white-space:pre-wrap;word-break:break-all;background:#221d28;padding:1rem;border-radius:.5rem}code{color:#eeb85d}a{color:#eeb85d}</style></head><body>
<p><a href="/index.html">← Gallery</a></p><h1>Connect an MCP client</h1>
<p>Both endpoints use AWS IAM. Clients sign requests with your AWS CLI profile through <code>mcp-proxy-for-aws</code>, so no password is stored in the client. If your profile uses IAM Identity Center, run <code>aws sso login --profile YOUR_PROFILE</code> when the session expires.</p>
<h2>Claude Code</h2><pre>claude mcp add --scope user claude-context -- ${escape(proxy(query))}</pre>
<h2>Claude Desktop</h2><p>Add this to <code>claude_desktop_config.json</code>:</p><pre>${escape(desktop)}</pre>
<h2>Sending data</h2><p>The local app pushes new sessions with <code>context.py aws push</code>, and the plugin's hooks do it after each session. Other agents can call <code>ingest_batch</code> on the ingest endpoint:</p>
<pre>${escape(proxy(ingest))}</pre>
<h2>Endpoints</h2><pre>Query:  ${escape(query)}\nIngest: ${escape(ingest)}\nRegion: ${escape(region)}</pre></body></html>`
}
