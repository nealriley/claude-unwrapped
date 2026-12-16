"""Claude Context in AWS: Storage, Service (ingest and query MCP on AgentCore Gateway, IAM auth) and Gallery stacks."""
import sys
from pathlib import Path

from aws_cdk import CfnOutput, Duration, RemovalPolicy, Stack
from aws_cdk import aws_athena as athena
from aws_cdk import aws_bedrockagentcore as agentcore
from aws_cdk import aws_cloudfront as cloudfront
from aws_cdk import aws_cloudfront_origins as origins
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_glue as glue
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_secretsmanager as secretsmanager
from constructs import Construct

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'skills/context-gallery/scripts'))
import context_queries  # noqa: E402

COLUMNS = {
    'sessions': ['id', 'source', 'kind', 'title', 'project', 'started_at', 'ended_at', 'model', 'pushed_at'],
    'messages': ['uuid', 'session_id', 'role', 'ts', 'text', 'sha256', 'source_path', 'pushed_at'],
    'tool_calls': ['tool_use_id', 'session_id', 'name', 'target_kind', 'target', 'ts', 'pushed_at'],
    'urls': ['url', 'kind', 'session_id', 'title', 'observed', 'pushed_at'],
}


def private_bucket(scope, name, **kwargs):
    return s3.Bucket(scope, name, encryption=s3.BucketEncryption.S3_MANAGED, block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
                     enforce_ssl=True, object_ownership=s3.ObjectOwnership.BUCKET_OWNER_ENFORCED, **kwargs)


def logged(scope, name):
    return logs.LogGroup(scope, name + 'Logs', retention=logs.RetentionDays.ONE_MONTH, removal_policy=RemovalPolicy.DESTROY)


class StorageStack(Stack):
    """Raw NDJSON batches in a versioned bucket, Glue tables over them, and an Athena workgroup."""

    def __init__(self, scope: Construct, construct_id: str, *, prefix: str, **kwargs):
        super().__init__(scope, construct_id, **kwargs)
        self.data = private_bucket(self, 'Data', versioned=True, removal_policy=RemovalPolicy.RETAIN, lifecycle_rules=[
            s3.LifecycleRule(abort_incomplete_multipart_upload_after=Duration.days(7)),
            s3.LifecycleRule(noncurrent_version_expiration=Duration.days(30))])
        self.results = private_bucket(self, 'QueryResults', removal_policy=RemovalPolicy.DESTROY, auto_delete_objects=True,
                                      lifecycle_rules=[s3.LifecycleRule(expiration=Duration.days(7))])
        self.database = prefix.replace('-', '_')
        database = glue.CfnDatabase(self, 'Database', catalog_id=self.account, database_input={'name': self.database})
        for kind, columns in COLUMNS.items():
            table = glue.CfnTable(self, f'{kind.title().replace("_", "")}Table', catalog_id=self.account, database_name=self.database,
                                  table_input={
                                      'name': f'raw_{kind}', 'tableType': 'EXTERNAL_TABLE',
                                      'parameters': {'classification': 'json'},
                                      'storageDescriptor': {
                                          'location': f's3://{self.data.bucket_name}/raw/{kind}/',
                                          'inputFormat': 'org.apache.hadoop.mapred.TextInputFormat',
                                          'outputFormat': 'org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat',
                                          'serdeInfo': {'serializationLibrary': 'org.openx.data.jsonserde.JsonSerDe',
                                                        'parameters': {'ignore.malformed.json': 'true'}},
                                          'columns': [{'name': c, 'type': 'string'} for c in columns]}})
            table.add_resource_dependency(database)
        self.workgroup = f'{prefix}-query'
        athena.CfnWorkGroup(self, 'WorkGroup', name=self.workgroup, recursive_delete_option=True, work_group_configuration={
            'enforceWorkGroupConfiguration': True, 'bytesScannedCutoffPerQuery': 1024 ** 3,
            'resultConfiguration': {'outputLocation': f's3://{self.results.bucket_name}/athena/',
                                    'encryptionConfiguration': {'encryptionOption': 'SSE_S3'}}})
        CfnOutput(self, 'DataBucket', value=self.data.bucket_name)


def gateway(scope, name, gateway_name, function, target_name, tools):
    role = iam.Role(scope, f'{name}Role', assumed_by=iam.ServicePrincipal('bedrock-agentcore.amazonaws.com').with_conditions(
        {'StringEquals': {'aws:SourceAccount': Stack.of(scope).account}}))
    grant = function.grant_invoke(role)
    gw = agentcore.CfnGateway(scope, name, name=gateway_name, protocol_type='MCP', authorizer_type='AWS_IAM', role_arn=role.role_arn)
    target = agentcore.CfnGatewayTarget(scope, f'{name}Target', name=target_name, gateway_identifier=gw.attr_gateway_identifier,
                                        credential_provider_configurations=[{'credentialProviderType': 'GATEWAY_IAM_ROLE'}],
                                        target_configuration={'mcp': {'lambda': {'lambdaArn': function.function_arn,
                                                                                 'toolSchema': {'inlinePayload': tools}}}})
    grant.apply_before(target)
    return gw


def query_tools():
    """The local MCP tool contract, reduced to the JSON Schema subset Gateway accepts."""
    tools = []
    for name, (_, description, properties, required) in context_queries.TOOLS.items():
        props = {key: {'type': spec['type'], **({'description': spec['description']} if 'description' in spec else {})}
                 for key, spec in properties.items()}
        tools.append({'name': name, 'description': description,
                      'inputSchema': {'type': 'object', 'properties': props, 'required': required}})
    return tools


INGEST_TOOL = {
    'name': 'ingest_batch',
    'description': 'Store a batch of Claude session records in this context stack. Resending the same batch is harmless. '
                   'Limits: 500 sessions, 2000 messages, 5000 tool calls and 5000 URLs per call.',
    'inputSchema': {'type': 'object', 'properties': {
        kind: {'type': 'array', 'description': 'Rows with fields: ' + ', '.join(c for c in cols if c != 'pushed_at'),
               'items': {'type': 'object'}} for kind, cols in COLUMNS.items()}, 'required': []},
}


class ServiceStack(Stack):
    """Two IAM-authenticated MCP endpoints: ingest (write) and query (read-only)."""

    def __init__(self, scope: Construct, construct_id: str, *, prefix: str, storage: StorageStack, **kwargs):
        super().__init__(scope, construct_id, **kwargs)
        ingest = lambda_.Function(self, 'Ingest', runtime=lambda_.Runtime.PYTHON_3_13, handler='handler.handler',
                                  code=lambda_.Code.from_asset(str(ROOT / 'cloud/ingest')), timeout=Duration.seconds(30),
                                  memory_size=256, log_group=logged(self, 'Ingest'),
                                  environment={'DATA_BUCKET': storage.data.bucket_name, 'STACK_NAME': prefix})
        storage.data.grant_put(ingest, 'raw/*')
        query = lambda_.Function(self, 'Query', runtime=lambda_.Runtime.PYTHON_3_13, handler='handler.handler',
                                 code=lambda_.Code.from_asset(str(ROOT / 'cloud/query')), timeout=Duration.seconds(60),
                                 memory_size=256, reserved_concurrent_executions=5, log_group=logged(self, 'Query'),
                                 environment={'WORKGROUP': storage.workgroup, 'DATABASE': storage.database})
        storage.data.grant_read(query, 'raw/*')
        storage.results.grant_read_write(query)
        query.add_to_role_policy(iam.PolicyStatement(
            actions=['athena:StartQueryExecution', 'athena:GetQueryExecution', 'athena:GetQueryResults', 'athena:StopQueryExecution'],
            resources=[self.format_arn(service='athena', resource='workgroup', resource_name=storage.workgroup)]))
        query.add_to_role_policy(iam.PolicyStatement(
            actions=['glue:GetDatabase', 'glue:GetTable', 'glue:GetTables', 'glue:GetPartitions'],
            resources=[self.format_arn(service='glue', resource='catalog'),
                       self.format_arn(service='glue', resource='database', resource_name=storage.database),
                       self.format_arn(service='glue', resource='table', resource_name=f'{storage.database}/*')]))
        self.ingest_gateway = gateway(self, 'IngestGateway', f'{prefix}-ingest', ingest, 'context', [INGEST_TOOL])
        self.query_gateway = gateway(self, 'QueryGateway', f'{prefix}-query', query, 'context', query_tools())
        CfnOutput(self, 'IngestMcpUrl', value=self.ingest_gateway.attr_gateway_url)
        CfnOutput(self, 'QueryMcpUrl', value=self.query_gateway.attr_gateway_url)


class GalleryStack(Stack):
    """CloudFront gallery behind signed cookies, issued by a login function that checks the stack key."""

    def __init__(self, scope: Construct, construct_id: str, *, prefix: str, storage: StorageStack, service: ServiceStack,
                 render_asset: str, access_key_secret: str, signing_key_secret: str, signing_public_key: str, **kwargs):
        super().__init__(scope, construct_id, **kwargs)
        site = private_bucket(self, 'Site', removal_policy=RemovalPolicy.DESTROY, auto_delete_objects=True)
        render = lambda_.Function(self, 'Render', runtime=lambda_.Runtime.NODEJS_22_X, handler='index.handler',
                                  code=lambda_.Code.from_asset(render_asset), timeout=Duration.minutes(5), memory_size=1024,
                                  reserved_concurrent_executions=1, log_group=logged(self, 'Render'), environment={
                                      'DATA_BUCKET': storage.data.bucket_name, 'SITE_BUCKET': site.bucket_name,
                                      'QUERY_MCP_URL': service.query_gateway.attr_gateway_url,
                                      'INGEST_MCP_URL': service.ingest_gateway.attr_gateway_url, 'REGION': self.region})
        storage.data.grant_read(render)
        storage.data.grant_put(render, 'render/*')
        site.grant_put(render)
        events.Rule(self, 'RenderSchedule', schedule=events.Schedule.rate(Duration.minutes(15)),
                    targets=[targets.LambdaFunction(render)])

        access = secretsmanager.Secret.from_secret_name_v2(self, 'AccessKey', access_key_secret)
        signing = secretsmanager.Secret.from_secret_name_v2(self, 'SigningKey', signing_key_secret)
        public_key = cloudfront.PublicKey(self, 'SigningPublicKey', encoded_key=signing_public_key)
        login = lambda_.Function(self, 'Login', runtime=lambda_.Runtime.NODEJS_22_X, handler='index.handler',
                                 code=lambda_.Code.from_asset(str(ROOT / 'cloud/login')), timeout=Duration.seconds(10),
                                 memory_size=256, reserved_concurrent_executions=2, log_group=logged(self, 'Login'), environment={
                                     'ACCESS_KEY_SECRET': access_key_secret, 'SIGNING_KEY_SECRET': signing_key_secret,
                                     'KEY_PAIR_ID': public_key.public_key_id})
        access.grant_read(login)
        signing.grant_read(login)
        login_url = login.add_function_url(auth_type=lambda_.FunctionUrlAuthType.NONE)
        login_behavior = cloudfront.BehaviorOptions(
            origin=origins.FunctionUrlOrigin(login_url), allowed_methods=cloudfront.AllowedMethods.ALLOW_ALL,
            cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
            origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
            viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS)
        distribution = cloudfront.Distribution(
            self, 'Website', default_root_object='index.html',
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.S3BucketOrigin.with_origin_access_control(site),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                response_headers_policy=cloudfront.ResponseHeadersPolicy.SECURITY_HEADERS,
                cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
                trusted_key_groups=[cloudfront.KeyGroup(self, 'SigningKeys', items=[public_key])]),
            additional_behaviors={'/login': login_behavior, '/logout': login_behavior},
            error_responses=[cloudfront.ErrorResponse(http_status=403, response_http_status=200, response_page_path='/login',
                                                      ttl=Duration.seconds(0))])
        CfnOutput(self, 'GalleryUrl', value=f'https://{distribution.distribution_domain_name}/')
        CfnOutput(self, 'RenderFunction', value=render.function_name)
