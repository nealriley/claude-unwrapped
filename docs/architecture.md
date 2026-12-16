# Architecture: your own service, a private MCP and public experiences

Claude Context follows the same shape as the release-radar reference architecture. Each person runs their own
service in their own AWS account. Their agents reach it as a local MCP client, and a curated set of experiences can
be shown publicly. It has three planes, and each plane has one way in. All three share one data contract
(`context_queries.TOOLS`, one message shape keyed by source UUID) and one renderer (`render.mjs`).

## The three planes

**Edge: your computer.**
- Capture: plugin hooks and backfill. Redaction, project exclusion and the SQLite store.
- The only place raw transcripts are ever read.
- Everything that leaves the machine is decided here: pushes to the private plane, and published snapshots.
- Serves a local gallery and MCP on 127.0.0.1.

**Private plane: your AWS account.**
- Storage: S3 NDJSON batches, Glue tables and Athena.
- Ingest and query MCP endpoints on AgentCore Gateway.
- The private gallery on CloudFront.
- Every way in is IAM. Your CLI profile signs MCP requests (`mcp-proxy-for-aws`), and the gallery login is a
  single-use link that only your profile can create.

**Public plane: optional.**
- A separate bucket and CloudFront distribution for the experiences you publish, plus an optional read-only MCP over
  the same snapshots. That MCP sits behind a no-auth Gateway with a per-IP WAF limit and capped Lambda concurrency.
- It has no access to the private data bucket.
- It only receives snapshots built and previewed on the edge, under a per-experience allowlist (`publish.mjs`
  `MANIFESTS`).

## Who gets in, and how

| Who | Plane | How |
| --- | --- | --- |
| You, in a browser | Edge | `context.py open`: a single-use link created with the stored key; key form as a fallback |
| You, in a browser | Private | `context.py aws open`: a single-use link created with your AWS profile (`--qr` for a phone) |
| Your agents | Edge | `context.py connect --apply`: HTTP MCP with a `headersHelper` that reads the key from the Keychain |
| Your agents | Private | The query MCP through `mcp-proxy-for-aws` with your profile |
| Capture | Edge → Private | Hooks write the local store; `aws auto-push on` pushes through the ingest MCP (SigV4) |
| Anyone | Public | The published URLs, and the public MCP's read-only tools |

Signing out:
- `context.py rebuild --new-password` ends local sessions and rotates the key. MCP clients registered with
  `connect --apply` pick up the new key.
- `context.py aws revoke-sessions --yes` replaces the CloudFront signing key, which invalidates every cookie.

## Modules

Each module is a CloudFormation stack, deployed in this order and destroyed in reverse:
1. **Storage**: the data bucket (kept on delete), Glue database and tables, and the Athena workgroup.
2. **Service**: the ingest and query Lambdas and their two IAM-auth Gateways.
3. **Gallery**: the render Lambda, site bucket, CloudFront, login function, handoff table and signing key.
4. **Public** (`--public on`): the public bucket and CloudFront. With `--public-mcp on`, also the public tools
   Lambda, the no-auth Gateway and the WAF ACL.
5. **Budget** (`--budget-email`, `--budget-usd`): a monthly cost budget on the stack's tag.
6. **Context** (next): the AWS Context layer (a Managed KB and agent context, plus an `ask` tool), as another private
   module.

## Decisions taken by default (change them by saying so)

- **No gallery password.** Local sign-in uses links; AWS sign-in uses your profile. `--password-fallback on` brings a
  password back for the AWS gallery.
- **Vocabulary first.** It is the first publishable experience. The filmstrip is also supported, but there are no
  local screenshots yet.
- **Public site without the MCP.** The public site deploys without the public MCP unless asked
  (`--public-mcp on`), because the WAF is the plane's only fixed cost.
- **The CloudFront domain.** A custom domain needs a certificate and DNS; not built.

## Not yet

- **CloudFormation templates per release.** These would allow deploys with only the AWS CLI, and need a decision on
  where releases are hosted. Key rotation in that mode also needs two key slots, because CloudFront cannot change a
  public key in place.
- **The AWS Context layer.**
- **Compaction or S3 Tables.** Needed when scans outgrow personal scale.
