# Audit and first-run design

**Status, 15 December 2026.** The proof of concept works end to end on one Mac and one AWS account (us-east-1):
- local capture of 63 sessions and 5,819 messages
- a password-protected local gallery and MCP
- a pushed copy in AWS with IAM-authenticated MCP endpoints and a CloudFront gallery behind signed cookies

About 2,800 lines of new code and 31 tests. Nothing is committed yet.

This document records what holds up, what doesn't, and proposals for a simpler login and a from-scratch first run.

## 1. Audit

### What holds up

- **One store, many views.** SQLite locally, NDJSON in S3 remotely, one message shape keyed by source UUID. Ingest is append-only and idempotent at every hop: transcript cursor, local `INSERT OR IGNORE`, content-addressed S3 batches, and deduplicating reads.
- **The same contract everywhere.** The six query tools have one definition (`context_queries.TOOLS`) that the local MCP serves and the Gateway schema is generated from. Local and cloud answers matched exactly in testing.
- **The same renderer everywhere.** `render.mjs` builds the local gallery, the downloadable ZIP and the CloudFront gallery. The cloud render matched local word for word (431,172 words).
- **The edge does the sensitive work.** Redaction, project exclusion and the decision about what leaves the machine all happen before upload. The cloud never reads transcripts.
- **Your own account, IAM by default.** Sessions never enter a shared account, and MCP clients sign with the user's own CLI profile.
- **Cheap when idle.** The render runs every 15 minutes, takes 0.2–0.6 s when nothing has changed, and uses about 100 MB. Secrets Manager (about $0.80 a month) is the only fixed cost. This is an estimate; check it in Cost Explorer after a full month.

### Bugs found while building (all fixed, with tests)

| Found by | Bug |
| --- | --- |
| Unit test | Static file paths could escape the allowed folders (`/experiences/../secret.txt`) |
| Real browser | `Referrer-Policy: no-referrer` made Chrome send `Origin: null`, so every form login was refused |
| Real browser | A refused POST left its body on a kept-alive connection; the next request carried the password in its first line |
| Real deploy | The CDK CLI truncates `-c` values at the first newline, so CloudFront got a one-line public key |
| Real deploy | `lambda invoke … /dev/stdout` mixed payload and metadata, so the push reported failure after succeeding |
| Full test run | Port 0 was ignored as falsy, so tests collided with the user's live server |

**Lesson:** half of these only showed up against a real browser or a real AWS account. CI needs a browser login test and a nightly deploy-and-teardown test in a sandbox account.

### Weaknesses, most important first

1. **Login is the weakest part, and there are two different ones.**
   - The local server checks a key and holds sessions in memory. The cloud uses a public Lambda URL and CloudFront signed cookies.
   - The same password lives in two places (Keychain and Secrets Manager), kept in step only by `rebuild`.
   - The user has to copy a 32-character key out of a terminal, which we did twice today through tmux.
   - MCP uses IAM, so "one password for everything" is already untrue.
2. **Cloud sessions can't be revoked.** CloudFront cookies are stateless. Logging out or rotating the key leaves existing cookies valid for up to 12 hours, and the CloudFront signing key never rotates.
3. **The login endpoint is public and only lightly protected.** The Lambda URL uses `auth NONE`, with an 0.8 s delay on failure and 2 concurrent executions. That limits guessing, but a flood can lock the owner out. There is no WAF, and the only credential is the password.
4. **Deploy prerequisites are heavy:**
   - the AWS CLI, plus Node, uv and openssl
   - a CDK bootstrap
   - a local checkout of `infra/`

   That's fine for us, but too much for a first run.
5. **Full text leaves the machine.** Redaction is regex-based and misses secrets that don't match its patterns. `source_path` includes local usernames and folders. This is acceptable in the user's own account, but it should be an explicit, displayed choice, with a metadata-only mode.
6. **Scans grow with history.**
   - Athena scans every batch on every query, and `search_sessions` is a substring match.
   - The render reads every object, and sessions are "latest push wins".
   - Fine at personal scale (12 message batches today). It needs compaction, or the planned move to S3 Tables, before team scale.
7. **Capture isn't on yet.** The hooks only run once the plugin is installed from this branch, and auto-push is off. Today, the local store only updates when someone runs `open` or `backfill`.
8. **Gaps in coverage.**
   - Subagent transcripts, Desktop Chat (export only) and screenshots in the cloud are missing.
   - AWS Context (the knowledge base, agent context and `ask` tool) isn't built.
   - The AWS CLI needs 2.43+ for it.
9. **Housekeeping.**
   - Nothing is committed.
   - No teardown command exists. Data buckets are kept on stack deletion, which is correct but undocumented.
   - Tool names come out as `context___<tool>` through the Gateway.
   - Only US/EU Context regions are checked.

## 2. A simpler login

The aim is one identity per person that works in the browser, in MCP clients and in the CLI, with nothing to copy and paste. I propose three tiers, each simpler than today.

### Tier 1: local, no password at all

The local server only listens on loopback, so the risk it guards against is other local processes and web pages, not other people.
- `context.py open` creates a single-use, 60-second token and opens `http://127.0.0.1:PORT/login?token=…`. The server swaps the token for the session cookie and removes it from the URL. This is the same pattern Jupyter uses.
- The local MCP key is written straight into the client's config by `context.py connect --apply` (with consent), so nobody types it.
- A password stays available, but optional, for a second browser.

### Tier 2: personal AWS stack, your AWS sign-in is the login

The person already has a working identity: their AWS CLI profile. We already require it for deploy, push and MCP. So it can be the gallery login too.
- `context.py aws open` calls a small IAM-authenticated function (or reads the signing key directly) and gets a **60-second, single-use handoff link**: `https://<gallery>/login/handoff?t=…`.
- The login function checks the token and sets the CloudFront cookies.
- This removes the gallery password and its second copy in Secrets Manager. It means `aws sso login` once a day, then one command.
- For other devices (a phone or a second laptop), `aws open --qr` prints the same short-lived link as a QR code.
- Store used token IDs in a small DynamoDB table with a time-to-live, so a link can't be replayed.
- Revocation: rotating the CloudFront signing key invalidates every cookie at once. Add `context.py aws revoke-sessions`, which creates a new key pair and swaps it into the key group.

### Tier 3: shared or non-AWS users, managed login with passkeys

For people without AWS credentials, or a team stack:
- Add a **Cognito user pool with managed login**: passkeys or email one-time codes, and optionally federation to IAM Identity Center or Google Workspace.
- The gallery login function becomes the OAuth callback and still issues CloudFront cookies, so the gallery doesn't change.
- The query Gateway switches to `CUSTOM_JWT` authorization with the pool's discovery URL. MCP clients that support OAuth can then connect as a remote MCP server with no proxy and no AWS CLI. For agents without OAuth, a Cognito client-credentials app client remains the option.
- Check before building:
  - how Claude's custom connectors handle OAuth providers that lack dynamic client registration (Cognito lacks it)
  - Cognito's managed login pricing tier

**Recommendation:** build Tier 1 now (small, and it removes all copying for local use). Make Tier 2 the default for AWS stacks. Keep the password only as a fallback. Design the stack so Tier 3 can be added later without changing the gallery or the tools.

## 3. First run from scratch

The goal: install the plugin, ask Claude to open your context, and see your gallery in about two minutes. AWS stays optional, and each step can be resumed.

### The flow

The skill drives a single resumable command, `context.py setup`, which records its progress in `setup.json`. Each step is safe to re-run.

1. **Show what will be read.** Run the survey: transcript counts and sizes per source, the default exclusions, and what is and isn't stored. Ask for consent in the conversation.
2. **Build it locally.** Init (Tier 1, no password), backfill, render, then open the gallery through the token link. No AWS, no password and no export are needed.
3. **Turn on capture.** Confirm the plugin hooks are active. Offer the opt-in watcher for Desktop sessions that run without the plugin.
4. **Add Desktop Chat (optional).** Explain the export, and pick it up from Downloads automatically when it arrives. The current manifest flow already does this.
5. **Connect agents (optional).** `connect --apply` registers the local MCP with Claude Code, with consent.
6. **Put it in AWS (optional).** This becomes its own guided sequence:
   - **Profile:** list profiles (`aws configure list-profiles`) and let the user pick one. If the token has expired, ask them to run `aws sso login --profile X`. If the AWS CLI is missing, give install steps and stop.
   - **Content mode:** choose full redacted text (the default) or metadata only.
   - **Cost:** show the cost estimate and that it is billed to their own account, then ask for consent.
   - **Deploy, push, open:** deploy (see below), push, then `aws open` to view the gallery.
   - **Connect:** register the cloud query MCP, then turn on auto-push.

### Make deploy need only the AWS CLI

Today's deploy needs Node, uv, openssl, CDK bootstrap and a checkout. For first-time users:
- **Publish each release as a ready-made CloudFormation template**, with its Lambda bundles in a public, versioned release bucket. `context.py aws deploy` becomes `aws cloudformation deploy --template-url …` with a few parameters. There's no CDK, no bootstrap and no local build, and the same template supports a console "Launch stack" link.
- **Create secrets inside the stack.** Secrets Manager generates the access key, and a small custom resource generates the CloudFront signing key, so nothing secret passes through the user's machine. With Tier 2, the access key goes away entirely.
- **Keep CDK** for us and for contributors. CI synthesizes the published template from CDK and tests it.

### Teardown and portability

- `context.py aws destroy` deletes the stacks. It asks separately before deleting the data bucket, which is kept by default.
- `context.py export` writes a portable archive (SQLite plus NDJSON) for moving machines or accounts.

## 4. Suggested next steps

1. Commit the proof of concept on `context-builder` and open a draft pull request.
2. Tier 1 local login (token handoff, `connect --apply`).
3. Tier 2 cloud login (`aws open`, handoff tokens, `revoke-sessions`).
4. A `setup` wizard for the first run, plus pre-built templates for a CLI-only deploy.
5. CI: a browser login test, and a nightly sandbox deploy, push, query and teardown.
6. Then the AWS Context milestone (KB, agent context, `ask`), compaction or S3 Tables, and a metadata-only mode.

## Decisions needed

- Is Tier 2 (AWS sign-in as the login) acceptable as the default for AWS stacks, with the password as a fallback?
- Should Tier 3 (Cognito managed login and OAuth MCP) wait until there's a team stack?
- Default content mode for AWS: full redacted text or metadata only?
- Where should release templates be published (which account and bucket)?
