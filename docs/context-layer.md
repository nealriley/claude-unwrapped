# Context layer

The context layer turns Claude sessions on this computer into one local store, renders the gallery from it, and exposes it read-only over MCP. One key protects the browser gallery, the JSON API and MCP.

## Sources

| Source | Where it is read | Label |
| --- | --- | --- |
| Claude Code (CLI) | `~/.claude/projects/<folder>/<session>.jsonl` | `code` |
| Desktop Code tab | Same transcripts; titles from `~/Library/Application Support/Claude/claude-code-sessions/**/local_*.json` | `desktop-code` |
| Cowork | `~/Library/Application Support/Claude/local-agent-mode-sessions/**/.claude/projects/**/*.jsonl` | `cowork` |
| Desktop Chat and Design | Official Claude export ZIPs (`context.py import-export`) | `export` |

Desktop Chat lives on claude.ai, so it comes from the export. Only the title, working folder and session IDs are read from Desktop metadata files; system prompts and account details in them are ignored.

## What is stored

`context.db` (SQLite, mode 0600) holds sessions, the visible text of user and assistant messages, tool calls with a file or URL target, and web pages from searches and fetches. Thinking, tool output, subagent transcripts, meta messages and Bash commands are not stored. Common credential shapes are redacted before storage. Projects matching `exclude_projects` in `context.json` are skipped; temporary folders are excluded by default.

Messages are append-only and keyed by their source UUID. A byte cursor per transcript means each run reads only new complete lines. Claude Code deletes old transcripts after `cleanupPeriodDays` (30 by default), so the store is the durable copy: rotating the key never deletes it.

## Collection

- `context.py backfill --dry-run`, then `context.py backfill`, reads every source once.
- The plugin's `Stop` hook ingests the current transcript after each turn; `SessionEnd` also re-renders the gallery. Both hand off to a detached process and never block or fail the session. They do nothing until `context.py init` has created a workspace.
- `context.py open` catches up any sessions the hooks missed (for example Desktop Code sessions without the plugin).

## Access

- `context.py init` creates the key and stores it in the macOS Keychain (default), AWS Secrets Manager (`--backend aws`, tagged `project=claude-context`) or a 0600 file (`--backend file`).
- The server binds to 127.0.0.1 (port 47317 by default), only answers to its own loopback host names and refuses foreign `Origin` headers.
- `context.py open` uses the key to ask the running server for a single-use sign-in link, valid for 60 seconds, and opens it. The link becomes an HttpOnly, SameSite=Lax session cookie for 12 hours, and the address bar loses the token. Typing the key at `/login` still works as a fallback.
- API and MCP clients send `Authorization: Bearer <key>`. `context.py connect --apply` registers the MCP with Claude Code using a `headersHelper` that reads the key from the store on each connection, so it is never written to a config file.
- `context.py rebuild --new-password` stores a new key, restarts the server (ending every browser session) and re-indexes.

## MCP tools

Streamable HTTP at `/mcp`, stateless with JSON responses. All tools are read-only and cite session, timestamp, source and source path.

| Tool | Answers |
| --- | --- |
| `search_sessions` | Full-text search, or newest sessions, with source, project and date filters |
| `get_session` | One session's messages, tools used and files touched |
| `list_projects` | Working folders with session counts, dates and sources |
| `project_timeline` | Sessions in one project in time order |
| `search_vocabulary` | How often you and Claude used a word, when, and where most |
| `find_urls` | Web pages seen through searches and fetches |

Register it with Claude Code with `context.py connect --apply`.

## The same stack in your own AWS account

The local app stays the edge: it captures, redacts and buffers. `context.py aws` deploys a matching stack into your own account and pushes to it. Your sessions never go to a shared or vendor account.

| Stack | What it holds |
| --- | --- |
| Storage | A private, versioned S3 bucket of NDJSON batches (`raw/<kind>/<sha256>.json`), Glue tables over them, an Athena workgroup with a 1 GiB scan cap |
| Service | Two AgentCore Gateways with **IAM auth**: ingest (`ingest_batch`) and query (the same six read-only tools as the local MCP, answered by Athena) |
| Gallery | CloudFront over a private bucket. Every path needs CloudFront signed cookies, issued by `/login/handoff` for a single-use token that only your AWS profile can create. A render function rebuilds the gallery at most every 15 minutes when new batches have arrived, and publishes `connect.html` |
| Public (optional) | A separate bucket and CloudFront distribution for experiences you publish, and optionally a no-auth MCP over the same snapshots behind a per-IP WAF limit. It cannot read the data bucket |

### Access: the AWS CLI first

Every AWS step goes through the AWS CLI with `--profile`, so IAM Identity Center (SSO), IAM users and environment credentials all work. `push` signs requests with short-lived credentials from `aws configure export-credentials`; nothing reads credential files. When an SSO session expires, run `aws sso login --profile NAME`.

```sh
context.py aws doctor --profile NAME --region us-east-1   # read-only readiness checks
context.py aws deploy --profile NAME --yes                # billable: S3, Lambda, Gateway, Athena, CloudFront, Secrets Manager
context.py aws push                                       # send new local rows, then re-render the AWS gallery
context.py aws auto-push on                               # the SessionEnd hook pushes after each session
context.py aws connect                                    # gallery URL and ready-to-paste MCP commands
context.py aws open                                       # sign in to the AWS gallery (--qr for a phone)
context.py aws revoke-sessions --yes                      # sign every browser out (rotates the signing key)
context.py aws destroy --yes                              # remove the stacks; the data bucket is kept
```

### Signing in to the AWS gallery: your AWS profile is the login

`aws open` creates a random token, writes its SHA-256 with a 60-second expiry to the stack's DynamoDB handoff table (an IAM-authorised `PutItem`), and opens `https://<gallery>/login/handoff?t=TOKEN`. The login function deletes that row with a condition that it exists and hasn't expired, so each link works once, then issues CloudFront signed cookies for 12 hours. Anyone who can run `aws open` with your profile can sign in; nobody else can. Giving someone else access means giving them `dynamodb:PutItem` on that table.

Deploy creates a CloudFront signing key and keeps its private half in Secrets Manager (`<stack>/cloudfront-signing-key`). `aws revoke-sessions` replaces it, which invalidates every cookie at once. A password is off by default; `aws deploy --password-fallback on` copies the local key to `<stack>/access-key` and adds a password form to the sign-in page.

### Publishing experiences

The public plane never reads your store: `context.py publish NAME` builds an allowlisted snapshot on your computer and serves a preview at `/public/NAME/` on the local server. `publish NAME --yes` uploads exactly that preview (its hashes are checked). For the vocabulary mosaic, the snapshot:
- keeps only words used in at least three sessions (`--min-sessions`)
- drops numbers, hashes, long tokens, your username and machine name, project folder names and anything in `publish_deny_words`
- turns each message into a bag of words in a fixed order, so sentences cannot be read back
- replaces session titles with their kind, and rounds times to the hour

The filmstrip keeps only https pages, without query strings or fragments. `unpublish NAME --yes` removes a snapshot and invalidates the CDN cache.

### Connecting MCP clients

Both endpoints use IAM, so clients sign requests through `mcp-proxy-for-aws` with your CLI profile and no password is stored in the client:

```sh
claude mcp add --scope user claude-context -- \
  uvx mcp-proxy-for-aws@latest <QueryMcpUrl> --service bedrock-agentcore --region us-east-1 --profile NAME
```

`context.py aws connect` prints this with the real URLs, and the deployed gallery's `connect.html` covers Claude Code, Claude Desktop and the ingest endpoint for other agents.

### Not yet

The AWS Context layer (a Managed KB over the message text plus an agent context over the Glue catalog, with an `ask` tool behind a spend cap) is the next milestone and needs AWS CLI 2.43+. The cloud Search Filmstrip has no screenshots yet. Deploying from a published CloudFormation template, with only the AWS CLI installed, waits on a decision about where releases are hosted.
