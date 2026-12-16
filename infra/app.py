"""CDK app for one person's Claude Context stack. Deploy through `context.py aws deploy`, which supplies the context."""
import os
import shutil
from pathlib import Path

from aws_cdk import App, Environment, Stack, Tags
from aws_cdk import aws_budgets as budgets
from stacks import ROOT, GalleryStack, PublicStack, ServiceStack, StorageStack


def stage_render(out):
    """The render function runs the same render.mjs and templates as the local app."""
    target = Path(out)
    shutil.rmtree(target, ignore_errors=True)
    skill = ROOT / 'skills/context-gallery'
    (target / 'scripts').mkdir(parents=True)
    (target / 'assets').mkdir()
    for name in ('index.mjs', 'gallery.mjs'):
        shutil.copy(ROOT / 'cloud/render' / name, target / name)
    for name in ('render.mjs', 'word-data.mjs'):
        shutil.copy(skill / 'scripts' / name, target / 'scripts' / name)
    shutil.copytree(skill / 'assets/app', target / 'assets/app')
    return str(target)


def main():
    app = App()
    prefix = app.node.try_get_context('stackName') or 'claude-context'
    region = app.node.try_get_context('region') or os.getenv('CDK_DEFAULT_REGION') or 'us-east-1'
    env = Environment(account=os.getenv('CDK_DEFAULT_ACCOUNT'), region=region)
    name = ''.join(part.title() for part in prefix.split('-'))
    storage = StorageStack(app, f'{name}Storage', prefix=prefix, env=env)
    service = ServiceStack(app, f'{name}Service', prefix=prefix, storage=storage, env=env)
    key_file = app.node.try_get_context('signingPublicKeyFile')
    public_key = Path(key_file).read_text().strip() + '\n' if key_file else None
    if public_key:
        GalleryStack(app, f'{name}Gallery', prefix=prefix, storage=storage, service=service, env=env,
                     render_asset=stage_render(Path(app.outdir).parent / 'build/render'),
                     access_key_secret=f'{prefix}/access-key' if app.node.try_get_context('passwordFallback') == 'on' else None,
                     signing_key_secret=f'{prefix}/cloudfront-signing-key',
                     signing_public_key=public_key)
    if app.node.try_get_context('public') == 'on':
        PublicStack(app, f'{name}Public', prefix=prefix, with_mcp=app.node.try_get_context('publicMcp') == 'on', env=env)
    email, amount = app.node.try_get_context('budgetEmail'), app.node.try_get_context('budgetUsd')
    if email and amount:
        guard = Stack(app, f'{name}Budget', env=env)
        budgets.CfnBudget(guard, 'Budget', budget={'budgetType': 'COST', 'timeUnit': 'MONTHLY',
                                                   'budgetLimit': {'amount': float(amount), 'unit': 'USD'},
                                                   'costFilters': {'TagKeyValue': [f'user:project${prefix}']}},
                          notifications_with_subscribers=[{
                              'notification': {'comparisonOperator': 'GREATER_THAN', 'notificationType': 'ACTUAL',
                                               'threshold': 80, 'thresholdType': 'PERCENTAGE'},
                              'subscribers': [{'address': email, 'subscriptionType': 'EMAIL'}]}])
    Tags.of(app).add('project', prefix)
    app.synth()


if __name__ == '__main__':
    main()
