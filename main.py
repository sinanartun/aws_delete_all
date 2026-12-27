import argparse
import json
import os
import socket
import sys
from loguru import logger
import threading
import time
from typing import Callable, NamedTuple, Optional
import boto3
import botocore.loaders
import botocore.session
import urllib.request
from botocore.awsrequest import AWSResponse
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError, EndpointConnectionError, WaiterError


# Operations with these prefixes only read. A dry run blocks all others.
READ_ONLY_PREFIXES = ('Describe', 'List', 'Get', 'Head')

# Order matters: things that create other things go first, the network goes last.
REGIONAL_STEPS = [
    'delete_elasticbeanstalk_applications_and_environments',
    'delete_cloudformation_stacks',
    'delete_eks_clusters',
    'delete_emr_clusters',
    'delete_auto_scaling_groups',
    'delete_all_notebook_instances',
    'delete_ecs_cluster',
    'delete_ecs_tasks',
    'delete_ecr',
    'delete_instances',
    'delete_volumes',
    'delete_firehose_delivery_streams',
    'delete_all_kinesis_data_streams',
    'delete_all_redshift_clusters',
    'delete_redshift_serverless',
    'delete_redshift_subnet_groups',
    'delete_elasticache',
    'delete_elasticache_serverless',
    'delete_dynamodb_tables',
    'delete_dynamodb_backups',
    'delete_peering_connection',
    'delete_load_balancer',
    'delete_classic_load_balancers',
    'delete_target_groups',
    'delete_lambda_functions',
    'delete_lambda_layers',
    'delete_efs',
    'delete_rds_proxies',
    'delete_rds',
    'delete_rds_subnet_groups',
    'delete_rds_option_groups',
    'delete_rds_parameter_groups',
    'delete_db_cluster_parameter_groups',
    'delete_db_cluster_snapshots',
    'delete_db_instance_automated_backups',
    'delete_endpoints',
    'delete_nat_gateways',
    'delete_route_tables',
    'delete_network_interface',
    'delete_subnets',
    'delete_sg',
    'delete_elastic_ip',
    'delete_internet_gateway',
    'delete_vpc',
    'delete_all_sqs',
    'delete_namespaces',
    'delete_launch_templates',
    'delete_key_pairs',
    'delete_amis',
    'delete_all_secrets',
    'delete_rest_apis',
    'delete_http_apis',
    'delete_eventbridge_rules',
    'delete_cognito_user_pools',
    'delete_cognito_identity_pools',
    'delete_sns_topics',
    'delete_step_functions_state_machines',
    'delete_codebuild_projects',
    'delete_cloudwatch_alarms_and_dashboards',
    'delete_codecommit_repositories',
    'delete_codepipeline_pipelines',
    'delete_codedeploy_applications_and_deployment_groups',
    'delete_quicksight_dashboards_and_analyses',
    'delete_athena_saved_queries',
    'delete_glue_jobs_workflows_crawlers',
    'delete_config_recorders_and_delivery_channels',
    'delete_log_groups',
]

# These services are not tied to a region and run once per account.
GLOBAL_STEPS = [
    'delete_cloudfront_distributions',
    'delete_s3_buckets',
    'delete_route53_hosted_zones_and_record_sets',
]


class Lookup(NamedTuple):
    """A read-only call that tells whether a step has anything to do."""
    service: str
    operation: str
    key: str
    params: dict = {}
    # Items for which this is false do not count.
    counts: Optional[Callable] = None


def _not_default(name_key):
    return lambda group: not group[name_key].startswith('default')


# What each regional step deletes. A step only runs in regions where one of its lookups
# finds something, so every new step needs an entry here. A lookup must also find things
# that the step can only delete later: a volume that is still attached is free once its
# instance is gone, so filter out only what will never need deleting.
LOOKUPS = {
    'delete_elasticbeanstalk_applications_and_environments': [
        Lookup('elasticbeanstalk', 'describe_applications', 'Applications')],
    'delete_cloudformation_stacks': [
        Lookup('cloudformation', 'describe_stacks', 'Stacks', {}, lambda s: s['StackStatus'] != 'DELETE_COMPLETE')],
    'delete_eks_clusters': [Lookup('eks', 'list_clusters', 'clusters')],
    'delete_emr_clusters': [
        Lookup('emr', 'list_clusters', 'Clusters',
               {'ClusterStates': ['STARTING', 'BOOTSTRAPPING', 'RUNNING', 'WAITING']})],
    'delete_auto_scaling_groups': [Lookup('autoscaling', 'describe_auto_scaling_groups', 'AutoScalingGroups')],
    'delete_all_notebook_instances': [Lookup('sagemaker', 'list_notebook_instances', 'NotebookInstances')],
    'delete_ecs_cluster': [Lookup('ecs', 'list_clusters', 'clusterArns')],
    'delete_ecs_tasks': [
        Lookup('ecs', 'list_task_definitions', 'taskDefinitionArns', {'status': 'ACTIVE'}),
        Lookup('ecs', 'list_task_definitions', 'taskDefinitionArns', {'status': 'INACTIVE'})],
    'delete_ecr': [Lookup('ecr', 'describe_repositories', 'repositories')],
    'delete_instances': [
        Lookup('ec2', 'describe_instances', 'Reservations',
               {'Filters': [{'Name': 'instance-state-name', 'Values': ['running', 'pending', 'stopping', 'stopped']}]})],
    'delete_volumes': [Lookup('ec2', 'describe_volumes', 'Volumes')],
    'delete_firehose_delivery_streams': [Lookup('firehose', 'list_delivery_streams', 'DeliveryStreamNames')],
    'delete_all_kinesis_data_streams': [Lookup('kinesis', 'list_streams', 'StreamNames')],
    'delete_all_redshift_clusters': [Lookup('redshift', 'describe_clusters', 'Clusters')],
    'delete_redshift_serverless': [
        Lookup('redshift-serverless', 'list_workgroups', 'workgroups'),
        Lookup('redshift-serverless', 'list_namespaces', 'namespaces')],
    'delete_redshift_subnet_groups': [
        Lookup('redshift', 'describe_cluster_subnet_groups', 'ClusterSubnetGroups', {},
               lambda g: g['ClusterSubnetGroupName'] != 'default')],
    'delete_elasticache': [
        Lookup('elasticache', 'describe_replication_groups', 'ReplicationGroups'),
        Lookup('elasticache', 'describe_cache_clusters', 'CacheClusters')],
    'delete_elasticache_serverless': [Lookup('elasticache', 'describe_serverless_caches', 'ServerlessCaches')],
    'delete_dynamodb_tables': [Lookup('dynamodb', 'list_tables', 'TableNames')],
    'delete_dynamodb_backups': [Lookup('dynamodb', 'list_backups', 'BackupSummaries')],
    'delete_peering_connection': [
        Lookup('ec2', 'describe_vpc_peering_connections', 'VpcPeeringConnections',
               {'Filters': [{'Name': 'status-code', 'Values': ['pending-acceptance', 'provisioning', 'active']}]})],
    'delete_load_balancer': [
        Lookup('elbv2', 'describe_load_balancers', 'LoadBalancers'),
        # This step also deletes the endpoint services in front of the load balancers.
        Lookup('ec2', 'describe_vpc_endpoint_service_configurations', 'ServiceConfigurations')],
    'delete_classic_load_balancers': [Lookup('elb', 'describe_load_balancers', 'LoadBalancerDescriptions')],
    'delete_target_groups': [Lookup('elbv2', 'describe_target_groups', 'TargetGroups')],
    'delete_lambda_functions': [Lookup('lambda', 'list_functions', 'Functions')],
    'delete_lambda_layers': [Lookup('lambda', 'list_layers', 'Layers')],
    'delete_efs': [Lookup('efs', 'describe_file_systems', 'FileSystems')],
    'delete_rds_proxies': [Lookup('rds', 'describe_db_proxies', 'DBProxies')],
    'delete_rds': [
        Lookup('rds', 'describe_db_instances', 'DBInstances'),
        Lookup('rds', 'describe_db_clusters', 'DBClusters')],
    'delete_rds_subnet_groups': [Lookup('rds', 'describe_db_subnet_groups', 'DBSubnetGroups')],
    'delete_rds_option_groups': [
        Lookup('rds', 'describe_option_groups', 'OptionGroupsList', {}, _not_default('OptionGroupName'))],
    'delete_rds_parameter_groups': [
        Lookup('rds', 'describe_db_parameter_groups', 'DBParameterGroups', {}, _not_default('DBParameterGroupName'))],
    'delete_db_cluster_parameter_groups': [
        Lookup('rds', 'describe_db_cluster_parameter_groups', 'DBClusterParameterGroups', {},
               _not_default('DBClusterParameterGroupName'))],
    'delete_db_cluster_snapshots': [
        Lookup('rds', 'describe_db_cluster_snapshots', 'DBClusterSnapshots', {'SnapshotType': 'manual'})],
    'delete_db_instance_automated_backups': [
        Lookup('rds', 'describe_db_instance_automated_backups', 'DBInstanceAutomatedBackups')],
    'delete_endpoints': [
        Lookup('ec2', 'describe_vpc_endpoints', 'VpcEndpoints', {},
               lambda e: e.get('State', '').lower() not in ('deleting', 'deleted'))],
    'delete_nat_gateways': [
        Lookup('ec2', 'describe_nat_gateways', 'NatGateways',
               {'Filters': [{'Name': 'state', 'Values': ['pending', 'available']}]})],
    'delete_route_tables': [
        Lookup('ec2', 'describe_route_tables', 'RouteTables', {},
               lambda t: not any(a.get('Main') for a in t['Associations']))],
    'delete_network_interface': [Lookup('ec2', 'describe_network_interfaces', 'NetworkInterfaces')],
    'delete_subnets': [Lookup('ec2', 'describe_subnets', 'Subnets')],
    'delete_sg': [
        Lookup('ec2', 'describe_security_groups', 'SecurityGroups', {}, lambda g: g['GroupName'] != 'default')],
    'delete_elastic_ip': [Lookup('ec2', 'describe_addresses', 'Addresses')],
    'delete_internet_gateway': [Lookup('ec2', 'describe_internet_gateways', 'InternetGateways')],
    'delete_vpc': [Lookup('ec2', 'describe_vpcs', 'Vpcs')],
    'delete_all_sqs': [Lookup('sqs', 'list_queues', 'QueueUrls')],
    'delete_namespaces': [
        Lookup('servicediscovery', 'list_namespaces', 'Namespaces'),
        Lookup('servicediscovery', 'list_services', 'Services')],
    'delete_launch_templates': [Lookup('ec2', 'describe_launch_templates', 'LaunchTemplates')],
    'delete_key_pairs': [Lookup('ec2', 'describe_key_pairs', 'KeyPairs')],
    'delete_amis': [Lookup('ec2', 'describe_images', 'Images', {'Owners': ['self']})],
    'delete_all_secrets': [Lookup('secretsmanager', 'list_secrets', 'SecretList')],
    'delete_rest_apis': [Lookup('apigateway', 'get_rest_apis', 'items')],
    'delete_http_apis': [Lookup('apigatewayv2', 'get_apis', 'Items')],
    # Rules are listed per event bus, see _lookup_items.
    'delete_eventbridge_rules': [Lookup('events', 'list_rules', 'Rules')],
    'delete_cognito_user_pools': [Lookup('cognito-idp', 'list_user_pools', 'UserPools', {'MaxResults': 60})],
    'delete_cognito_identity_pools': [
        Lookup('cognito-identity', 'list_identity_pools', 'IdentityPools', {'PaginationConfig': {'PageSize': 60}})],
    'delete_sns_topics': [Lookup('sns', 'list_topics', 'Topics')],
    'delete_step_functions_state_machines': [Lookup('stepfunctions', 'list_state_machines', 'stateMachines')],
    'delete_codebuild_projects': [Lookup('codebuild', 'list_projects', 'projects')],
    'delete_cloudwatch_alarms_and_dashboards': [
        Lookup('cloudwatch', 'describe_alarms', 'MetricAlarms'),
        Lookup('cloudwatch', 'list_dashboards', 'DashboardEntries')],
    'delete_codecommit_repositories': [Lookup('codecommit', 'list_repositories', 'repositories')],
    'delete_codepipeline_pipelines': [Lookup('codepipeline', 'list_pipelines', 'pipelines')],
    'delete_codedeploy_applications_and_deployment_groups': [
        Lookup('codedeploy', 'list_applications', 'applications')],
    'delete_quicksight_dashboards_and_analyses': [
        Lookup('quicksight', 'list_dashboards', 'DashboardSummaryList'),
        Lookup('quicksight', 'list_analyses', 'AnalysisSummaryList', {}, lambda a: a.get('Status') != 'DELETED'),
        Lookup('quicksight', 'list_data_sets', 'DataSetSummaries')],
    'delete_athena_saved_queries': [Lookup('athena', 'list_named_queries', 'NamedQueryIds')],
    'delete_glue_jobs_workflows_crawlers': [
        Lookup('glue', 'get_jobs', 'Jobs'),
        Lookup('glue', 'list_workflows', 'Workflows'),
        Lookup('glue', 'get_crawlers', 'Crawlers')],
    'delete_config_recorders_and_delivery_channels': [
        Lookup('config', 'describe_configuration_recorders', 'ConfigurationRecorders'),
        Lookup('config', 'describe_delivery_channels', 'DeliveryChannels')],
    'delete_log_groups': [Lookup('logs', 'describe_log_groups', 'logGroups')],
}

# The parts of a VPC that stay when the default VPC is kept.
VPC_LOOKUPS = ('describe_vpcs', 'describe_subnets', 'describe_route_tables', 'describe_internet_gateways')

# Deleting one thing can create another after the lookups were done. These steps
# therefore also run when one of the steps on the right does.
FOLLOW_UPS = {
    'delete_instances': ('delete_auto_scaling_groups',),  # an instance that was just being launched
    'delete_volumes': ('delete_auto_scaling_groups',),
    'delete_db_cluster_snapshots': ('delete_cloudformation_stacks',),  # DeletionPolicy: Snapshot
    # Functions, builds and stacks log until they are gone.
    'delete_log_groups': tuple(step for step in REGIONAL_STEPS if step != 'delete_log_groups'),
}


class AwsDeleteAll:
    def __init__(self, profile=None, dry_run=False, regions=None, exclude_regions=(),
                 skip=(), include_global=None, keep_default_vpc=False):
        self.dry_run = dry_run
        prefix = "[DRY RUN] " if dry_run else ""
        logger.remove()
        logger.add(
            sink=sys.stdout,
            format="<level>{time:HH:mm:ss}</level>|<level>{level: <8}</level>|{line: <4}| <level>"
                   + prefix + "{message}</level>",
            level="DEBUG"
        )
        # Every error is also collected so run() can print a summary at the end.
        self.errors = []
        logger.add(sink=lambda message: self.errors.append(message.record["message"]), level="ERROR", format="{message}")

        self.profile = profile
        self.regions = list(regions or [])
        self.exclude_regions = set(exclude_regions)
        self.skip = set(skip)
        # Global services (S3, CloudFront, Route 53) are not tied to a region, so
        # they are left alone when the run is limited to some regions, unless asked for.
        if include_global is None:
            include_global = not (self.regions or self.exclude_regions)
        self.include_global = include_global
        self.keep_default_vpc = keep_default_vpc
        self.max_retries = 10
        self.retry_delay = 10
        self.waiter_delay = 5
        self.final_pass = False
        # Regions where CloudFormation stacks were found.
        self.stack_regions = set()
        self._local = threading.local()
        self._loader = botocore.loaders.create_loader()

        identity = self._client('sts', self._default_region()).get_caller_identity()
        self.aws_account_id = identity['Account']
        self.caller_arn = identity['Arn']

    def _session(self):
        """Return this thread's own boto3 session (sessions are not thread safe)."""
        if not hasattr(self._local, 'session'):
            # The API definitions are large, so all sessions share one cache of them.
            core = botocore.session.get_session()
            core.register_component('data_loader', self._loader)
            self._local.session = boto3.session.Session(profile_name=self.profile, botocore_session=core)
        return self._local.session

    def _default_region(self):
        return (
            os.environ.get('AWS_REGION')
            or os.environ.get('AWS_DEFAULT_REGION')
            or self._session().region_name
            or 'us-east-1'
        )

    def _client(self, service, region_name=None, config=None):
        base = Config(retries={'mode': 'standard', 'max_attempts': 5}, connect_timeout=15)
        client = self._session().client(
            service,
            region_name=region_name or self._default_region(),
            config=base.merge(config) if config else base,
        )
        if self.dry_run:
            # Returning a value from before-call stops botocore from sending the request.
            client.meta.events.register('before-call', self._block_writes)
        return client

    @staticmethod
    def _block_writes(model, **kwargs):
        if model.name.startswith(READ_ONLY_PREFIXES):
            return None
        return AWSResponse('', 200, {}, None), {}

    @staticmethod
    def _list(client, operation, key, **kwargs):
        """Call a list/describe operation and return the items of every page."""
        return list(AwsDeleteAll._iterate(client, operation, key, **kwargs))

    @staticmethod
    def _iterate(client, operation, key, **kwargs):
        """Like _list, but only fetches a page once its items are needed."""
        if client.can_paginate(operation):
            for page in client.get_paginator(operation).paginate(**kwargs):
                yield from page.get(key) or []
            return
        while True:
            response = getattr(client, operation)(**kwargs)
            yield from response.get(key) or []
            if not response.get('NextToken'):
                return
            kwargs['NextToken'] = response['NextToken']

    @staticmethod
    def _is_gone(error):
        code = error.response.get('Error', {}).get('Code', '')
        return 'NotFound' in code or code.startswith('NoSuch')

    @staticmethod
    def _has_no_endpoint(error):
        """True when the host name of the service does not exist: it is not offered in this region."""
        if not isinstance(error, EndpointConnectionError):
            return False
        reason = error.kwargs.get('error')
        while reason is not None and not isinstance(reason, socket.gaierror):
            reason = reason.__cause__
        # Other codes, like EAI_AGAIN, only mean that the DNS lookup itself failed.
        return reason is not None and reason.errno == socket.EAI_NONAME

    def _delete_each(self, region_name, kind, items, delete, name=str):
        """Call delete(item) for every item. One failure never stops the others.

        Returns the items whose deletion was accepted.
        """
        if not items:
            return []
        logger.warning(f"{region_name}: {kind} found: {len(items)}")
        accepted = []
        for item in items:
            try:
                delete(item)
            except ClientError as e:
                if self._is_gone(e):
                    logger.info(f"{region_name}: {kind} {name(item)} is already gone")
                else:
                    logger.error(f"{region_name}: could not delete {kind} {name(item)}: {e}")
            except Exception as e:
                logger.error(f"{region_name}: could not delete {kind} {name(item)}: {e}")
            else:
                logger.success(f"{region_name}: delete requested for {kind} {name(item)}")
                accepted.append(item)
        return accepted

    def _poll(self, what, is_done, timeout=600, delay=10):
        """Wait until is_done() is true. Always ends: gives up after timeout seconds."""
        if self.dry_run:
            return True
        deadline = time.monotonic() + timeout
        while True:
            try:
                if is_done():
                    return True
            except ClientError as e:
                if self._is_gone(e):
                    return True
                raise
            if time.monotonic() >= deadline:
                logger.error(f"Timed out after {timeout}s waiting for {what}")
                return False
            time.sleep(delay)

    def _wait(self, client, waiter_name, delay, attempts, **kwargs):
        if self.dry_run:
            return True
        try:
            client.get_waiter(waiter_name).wait(
                WaiterConfig={'Delay': delay, 'MaxAttempts': attempts}, **kwargs)
            return True
        except WaiterError as e:
            logger.error(f"Gave up waiting for {waiter_name} {kwargs}: {e}")
            return False

    def _default_vpc_ids(self, region_name):
        """VPCs that must be left alone (only with keep_default_vpc)."""
        if not self.keep_default_vpc:
            return set()
        ec2 = self._client('ec2', region_name)
        vpcs = self._list(ec2, 'describe_vpcs', 'Vpcs', Filters=[{'Name': 'is-default', 'Values': ['true']}])
        return {vpc['VpcId'] for vpc in vpcs}

    def _target_regions(self):
        ec2 = self._client('ec2')
        available = [region['RegionName'] for region in ec2.describe_regions()['Regions']]
        unknown = (set(self.regions) | self.exclude_regions) - set(available)
        if unknown:
            raise ValueError(f"Unknown or disabled region(s): {', '.join(sorted(unknown))}")
        return [r for r in available if (not self.regions or r in self.regions) and r not in self.exclude_regions]

    def _confirm(self, regions):
        """Show what is about to happen and require the account ID to be typed."""
        global_steps = [step for step in GLOBAL_STEPS if step not in self.skip] if self.include_global else []
        print(f"AWS account : {self.aws_account_id}")
        print(f"Identity    : {self.caller_arn}")
        print(f"Regions     : {', '.join(regions)}")
        print(f"Global      : {', '.join(global_steps) or 'not touched'}")
        print(f"Skipped     : {', '.join(sorted(self.skip)) or 'nothing'}")
        print(f"Default VPCs: {'kept' if self.keep_default_vpc else 'DELETED'}")
        print("This permanently deletes the resources above, and turns off deletion protection where needed.")
        try:
            answer = input("Type the account ID to continue: ")
        except EOFError:
            print("No terminal to confirm on. Use --yes to run without a prompt.")
            return False
        return answer.strip() == self.aws_account_id

    @staticmethod
    def _in_threads(regions, target):
        # Daemon threads, so Ctrl+C really stops the deletion.
        threads = [threading.Thread(target=target, args=(region,), daemon=True) for region in regions]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    def _run_step(self, step, region_name):
        """Run one step. An error is logged and never stops the steps after it."""
        if step in self.skip:
            return
        try:
            getattr(self, step)(region_name)
        except EndpointConnectionError:
            logger.warning(f"{region_name}: {step}: the service has no reachable endpoint in this region")
        except Exception as e:
            logger.error(f"{region_name}: {step} failed: {e}")

    def get_latest_available_version(self, package_name):
        url = f"https://pypi.python.org/pypi/{package_name}/json"
        try:
            with urllib.request.urlopen(url, timeout=10) as response:
                data = json.loads(response.read())
                latest_version = data['info']['version']
                return latest_version
        except Exception as e:
            logger.warning(f"Error fetching package info: {str(e)}")
            return None

    def check_boto3_version(self):
        latest_available_version = self.get_latest_available_version('boto3')
        if latest_available_version is None:
            logger.warning("Could not check for latest version of boto3.")
        elif str(latest_available_version) != str(boto3.__version__):
            logger.warning(f"Latest available version of boto3 is: {latest_available_version}")
            logger.warning("you can upgrade boto3 using this command:")
            logger.warning("pip install --upgrade boto3")

        logger.success("Current boto3 version: " + boto3.__version__)
        logger.success("Please remember to check correct boto3 version documentation !!!")
        logger.success("Boto3 Docs " + boto3.__version__ + " documentation")
        logger.success(f"https://boto3.amazonaws.com/v1/documentation/api/{boto3.__version__}/index.html")

    def run(self, assume_yes=False):
        """Delete everything in scope. Returns True when there were no errors."""
        regions = self._target_regions()
        if not regions:
            logger.error("No regions left to work on.")
            return False
        if not self.dry_run and not assume_yes and not self._confirm(regions):
            logger.warning("Cancelled. Nothing was deleted.")
            return False

        self.check_boto3_version()
        if 'cloudshell' in os.environ.get('AWS_EXECUTION_ENV', '').lower():
            logger.warning("CloudShell closes after 20-30 minutes without keyboard or mouse input, even while "
                           "this is running. Press a key now and then. If it closes, just run the tool again.")

        self._in_threads(regions, self.delete_resources)
        # Only after every region has finished: regional services write to S3 and Route 53.
        if self.include_global:
            for step in GLOBAL_STEPS:
                self._run_step(step, 'us-east-1')
        # Stacks that failed earlier (for example on a bucket with objects) can go now.
        self.final_pass = True
        self._in_threads([region for region in regions if region in self.stack_regions],
                         lambda region: self._run_step('delete_cloudformation_stacks', region))

        if self.errors:
            logger.warning(f"Finished with {len(self.errors)} error(s):")
            for error in self.errors:
                logger.warning(f"  - {error}")
            logger.warning("Running the tool again often clears resources that were still in use.")
            return False
        logger.success("Finished without errors.")
        return True

    def delete_resources(self, region_name):
        logger.info(f"{region_name}: looking for services in use")
        steps = self._find_steps(region_name)
        if 'delete_cloudformation_stacks' in steps:
            self.stack_regions.add(region_name)
        for step in steps:
            self._run_step(step, region_name)

    def _find_steps(self, region_name):
        """Return the steps that have something to delete in this region, in order."""
        clients = {}
        kept_vpcs = None
        found = {}
        unchecked = []
        missing = set()
        for step in REGIONAL_STEPS:
            if step in self.skip:
                continue
            try:
                if kept_vpcs is None:
                    kept_vpcs = self._default_vpc_ids(region_name)
                for lookup in LOOKUPS[step]:
                    if lookup.service in missing:
                        continue
                    if lookup.service not in clients:
                        clients[lookup.service] = self._client(lookup.service, region_name)
                    if any(self._lookup_items(clients[lookup.service], lookup, kept_vpcs)):
                        found[step] = lookup.service
                        break
            except Exception as e:
                if self._has_no_endpoint(e):
                    missing.add(lookup.service)
                    continue
                # Not knowing is no reason to leave something behind. The step
                # looks again by itself, and reports the error if there still is one.
                logger.debug(f"{region_name}: {step}: lookup failed: {e}")
                unchecked.append(step)

        services = sorted(set(found.values()))
        logger.info(f"{region_name}: services found: {', '.join(services) or 'none'}")
        if missing:
            logger.info(f"{region_name}: services not offered here: {', '.join(sorted(missing))}")
        if unchecked:
            logger.info(f"{region_name}: could not look up, trying anyway: {', '.join(unchecked)}")
        wanted = {*found, *unchecked}
        wanted |= {step for step, causes in FOLLOW_UPS.items() if wanted.intersection(causes)}
        return [step for step in REGIONAL_STEPS if step in wanted and step not in self.skip]

    def _lookup_items(self, client, lookup, kept_vpcs):
        """Yield True for every item of a lookup that has to be deleted."""
        params = dict(lookup.params)
        if lookup.service == 'quicksight':
            params['AwsAccountId'] = self.aws_account_id
        if lookup.operation == 'list_rules':
            variants = [{**params, 'EventBusName': bus['Name']}
                        for bus in self._iterate(client, 'list_event_buses', 'EventBuses')]
        else:
            variants = [params]
        for variant in variants:
            for item in self._iterate(client, lookup.operation, lookup.key, **variant):
                if lookup.counts and not lookup.counts(item):
                    continue
                if kept_vpcs and lookup.operation in VPC_LOOKUPS:
                    vpc_ids = {item.get('VpcId'), *(a.get('VpcId') for a in item.get('Attachments', []))}
                    if vpc_ids & kept_vpcs:
                        continue
                yield True

    def delete_config_recorders_and_delivery_channels(self, region_name):
        client = self._client('config', region_name)

        # List all configuration recorders
        recorders = client.describe_configuration_recorders()
        if len(recorders['ConfigurationRecorders']) > 0:
            logger.warning(f"Config Recorders Found: count({len(recorders['ConfigurationRecorders'])})")
            for recorder in recorders['ConfigurationRecorders']:
                # Stop the configuration recorder
                client.stop_configuration_recorder(ConfigurationRecorderName=recorder['name'])
                # Delete the configuration recorder
                client.delete_configuration_recorder(ConfigurationRecorderName=recorder['name'])

        # List all delivery channels
        channels = client.describe_delivery_channels()
        if len(channels['DeliveryChannels']) > 0:
            logger.warning(f"Delivery Channels Found: count({len(channels['DeliveryChannels'])})")
            for channel in channels['DeliveryChannels']:
                # Delete the delivery channel
                client.delete_delivery_channel(DeliveryChannelName=channel['name'])

            logger.success("All Config configuration recorders and delivery channels have been deleted.")

    def delete_glue_jobs_workflows_crawlers(self, region_name):
        client = self._client('glue', region_name)
        self._delete_each(region_name, 'Glue job', [j['Name'] for j in self._list(client, 'get_jobs', 'Jobs')],
                          lambda name: client.delete_job(JobName=name))
        self._delete_each(region_name, 'Glue workflow', self._list(client, 'list_workflows', 'Workflows'),
                          lambda name: client.delete_workflow(Name=name))
        self._delete_each(region_name, 'Glue crawler',
                          [c['Name'] for c in self._list(client, 'get_crawlers', 'Crawlers')],
                          lambda name: client.delete_crawler(Name=name))

    def delete_athena_saved_queries(self, region_name):
        client = self._client('athena', region_name)
        self._delete_each(region_name, 'Athena saved query', self._list(client, 'list_named_queries', 'NamedQueryIds'),
                          lambda query_id: client.delete_named_query(NamedQueryId=query_id))

    def delete_emr_clusters(self, region_name):
        client = self._client('emr', region_name)
        clusters = self._list(client, 'list_clusters', 'Clusters',
                              ClusterStates=['STARTING', 'BOOTSTRAPPING', 'RUNNING', 'WAITING'])

        def terminate(cluster_id):
            client.set_termination_protection(JobFlowIds=[cluster_id], TerminationProtected=False)
            client.terminate_job_flows(JobFlowIds=[cluster_id])

        for cluster_id in self._delete_each(region_name, 'EMR cluster', [c['Id'] for c in clusters], terminate):
            self._wait(client, 'cluster_terminated', 30, 40, ClusterId=cluster_id)

    def delete_quicksight_dashboards_and_analyses(self, region_name):
        client = self._client('quicksight', region_name)
        account = self.aws_account_id
        try:
            dashboards = self._list(client, 'list_dashboards', 'DashboardSummaryList', AwsAccountId=account)
            analyses = self._list(client, 'list_analyses', 'AnalysisSummaryList', AwsAccountId=account)
            datasets = self._list(client, 'list_data_sets', 'DataSetSummaries', AwsAccountId=account)
        except ClientError as e:
            # Accounts without a QuickSight subscription, and regions without QuickSight, end up here.
            logger.info(f"{region_name}: QuickSight skipped: {e}")
            return
        self._delete_each(region_name, 'QuickSight dashboard', [d['DashboardId'] for d in dashboards],
                          lambda i: client.delete_dashboard(AwsAccountId=account, DashboardId=i))
        self._delete_each(region_name, 'QuickSight analysis',
                          [a['AnalysisId'] for a in analyses if a.get('Status') != 'DELETED'],
                          lambda i: client.delete_analysis(AwsAccountId=account, AnalysisId=i))
        self._delete_each(region_name, 'QuickSight dataset', [d['DataSetId'] for d in datasets],
                          lambda i: client.delete_data_set(AwsAccountId=account, DataSetId=i))

    def delete_elasticbeanstalk_applications_and_environments(self, region_name):
        client = self._client('elasticbeanstalk', region_name)
        applications = [a['ApplicationName'] for a in client.describe_applications()['Applications']]
        # An application with a running environment can only be deleted with TerminateEnvByForce.
        accepted = self._delete_each(
            region_name, 'Elastic Beanstalk application', applications,
            lambda name: client.delete_application(ApplicationName=name, TerminateEnvByForce=True))
        if accepted:
            self._poll(f"Elastic Beanstalk environments in {region_name}", lambda: not [
                e for e in self._list(client, 'describe_environments', 'Environments', IncludeDeleted=False)
                if e['ApplicationName'] in accepted and e['Status'] != 'Terminated'], timeout=1200, delay=20)

    def delete_codepipeline_pipelines(self, region_name):
        client = self._client('codepipeline', region_name)
        self._delete_each(region_name, 'CodePipeline pipeline',
                          [p['name'] for p in self._list(client, 'list_pipelines', 'pipelines')],
                          lambda name: client.delete_pipeline(name=name))

    def delete_codedeploy_applications_and_deployment_groups(self, region_name):
        client = self._client('codedeploy', region_name)

        def delete(application):
            groups = self._list(client, 'list_deployment_groups', 'deploymentGroups', applicationName=application)
            for group in groups:
                client.delete_deployment_group(applicationName=application, deploymentGroupName=group)
            client.delete_application(applicationName=application)

        self._delete_each(region_name, 'CodeDeploy application',
                          self._list(client, 'list_applications', 'applications'), delete)

    def delete_codecommit_repositories(self, region_name):
        client = self._client('codecommit', region_name)
        self._delete_each(region_name, 'CodeCommit repository',
                          [r['repositoryName'] for r in self._list(client, 'list_repositories', 'repositories')],
                          lambda name: client.delete_repository(repositoryName=name))

    def delete_cloudwatch_alarms_and_dashboards(self, region_name):
        client = self._client('cloudwatch', region_name)
        self._delete_each(region_name, 'CloudWatch alarm',
                          [a['AlarmName'] for a in self._list(client, 'describe_alarms', 'MetricAlarms')],
                          lambda name: client.delete_alarms(AlarmNames=[name]))
        self._delete_each(region_name, 'CloudWatch dashboard',
                          [d['DashboardName'] for d in self._list(client, 'list_dashboards', 'DashboardEntries')],
                          lambda name: client.delete_dashboards(DashboardNames=[name]))

    def delete_route53_hosted_zones_and_record_sets(self, region_name='us-east-1'):
        # Route 53 is global, so this runs once per account and not once per region.
        client = self._client('route53', region_name)

        def delete(zone):
            for record in self._list(client, 'list_resource_record_sets', 'ResourceRecordSets',
                                     HostedZoneId=zone['Id']):
                # The NS and SOA records of the zone itself go away with the zone.
                if record['Type'] in ('NS', 'SOA') and record['Name'] == zone['Name']:
                    continue
                client.change_resource_record_sets(
                    HostedZoneId=zone['Id'],
                    ChangeBatch={'Changes': [{'Action': 'DELETE', 'ResourceRecordSet': record}]},
                )
            client.delete_hosted_zone(Id=zone['Id'])

        self._delete_each('global', 'Route 53 hosted zone', self._list(client, 'list_hosted_zones', 'HostedZones'),
                          delete, name=lambda zone: zone['Name'])

    def delete_codebuild_projects(self, region_name):
        client = self._client('codebuild', region_name)
        self._delete_each(region_name, 'CodeBuild project', self._list(client, 'list_projects', 'projects'),
                          lambda name: client.delete_project(name=name))

    def delete_cloudformation_stacks(self, region_name):
        client = self._client('cloudformation', region_name)

        def root_stacks():
            # Nested stacks are deleted by their parent.
            return [s for s in self._list(client, 'describe_stacks', 'Stacks')
                    if not s.get('ParentId') and s['StackStatus'] != 'DELETE_COMPLETE']

        def delete(stack):
            if stack.get('EnableTerminationProtection'):
                client.update_termination_protection(StackName=stack['StackId'], EnableTerminationProtection=False)
            client.delete_stack(StackName=stack['StackId'])

        # A stack whose outputs another stack imports can only go after that one,
        # so repeat for as long as a round makes progress.
        stacks = root_stacks()
        while stacks:
            self._delete_each(region_name, 'CloudFormation stack',
                              [s for s in stacks if s['StackStatus'] != 'DELETE_IN_PROGRESS'],
                              delete, name=lambda stack: stack['StackName'])
            if self.dry_run or not self._poll(
                    f"CloudFormation stacks in {region_name}",
                    lambda: not any(s['StackStatus'] == 'DELETE_IN_PROGRESS' for s in root_stacks()),
                    timeout=1800, delay=15):
                return
            remaining = root_stacks()
            if len(remaining) >= len(stacks):
                for stack in remaining:
                    # The first pass is expected to leave some stacks for the final one.
                    log = logger.error if self.final_pass else logger.warning
                    log(f"{region_name}: CloudFormation stack {stack['StackName']} is still "
                        f"{stack['StackStatus']}: {stack.get('StackStatusReason', '')}")
                return
            stacks = remaining

    def delete_step_functions_state_machines(self, region_name):
        client = self._client('stepfunctions', region_name)
        self._delete_each(region_name, 'Step Functions state machine',
                          [m['stateMachineArn'] for m in self._list(client, 'list_state_machines', 'stateMachines')],
                          lambda arn: client.delete_state_machine(stateMachineArn=arn))

    def delete_cloudfront_distributions(self, region_name):
        # CloudFront is a global service; only run once (when iterating us-east-1)
        # to avoid duplicate work across the per-region threads.
        if region_name != 'us-east-1':
            return

        # CloudFront's control-plane API is global and only accepts 'us-east-1'.
        client = self._client('cloudfront', 'us-east-1')  # NOSONAR python:S6262

        # List all distributions (paginated)
        distribution_ids = []
        try:
            paginator = client.get_paginator('list_distributions')
            for page in paginator.paginate():
                items = page.get('DistributionList', {}).get('Items') or []
                for d in items:
                    distribution_ids.append(d['Id'])
        except ClientError as e:
            logger.error(f"Failed to list CloudFront distributions: {e}")
            return

        if not distribution_ids:
            return

        logger.warning(f"CloudFront Distributions Found: count({len(distribution_ids)})")

        for dist_id in distribution_ids:
            try:
                # 1. Get the current distribution config (response wraps it under 'DistributionConfig' and includes 'ETag')
                response = client.get_distribution_config(Id=dist_id)
                etag = response['ETag']
                new_config = response['DistributionConfig']

                if new_config.get('Enabled', False):
                    # 2. Disable the distribution
                    new_config['Enabled'] = False
                    client.update_distribution(
                        Id=dist_id,
                        IfMatch=etag,
                        DistributionConfig=new_config,
                    )
                    logger.info(f"Disabled CloudFront distribution {dist_id}, waiting for deployment...")

                    # 3. Wait for the distribution to reach 'Deployed' state before delete
                    try:
                        waiter = client.get_waiter('distribution_deployed')
                        waiter.wait(
                            Id=dist_id,
                            WaiterConfig={'Delay': 30, 'MaxAttempts': 60},
                        )
                    except WaiterError as we:
                        logger.error(f"Timed out waiting for CloudFront distribution {dist_id} to deploy: {we}")
                        continue

                # 4. Re-fetch the latest ETag (it changes after update / on disabled distributions)
                latest = client.get_distribution_config(Id=dist_id)
                latest_etag = latest['ETag']

                # 5. Delete the distribution
                client.delete_distribution(Id=dist_id, IfMatch=latest_etag)
                logger.success(f"Deleted CloudFront distribution {dist_id}")

            except ClientError as e:
                code = e.response.get('Error', {}).get('Code', '')
                if code == 'NoSuchDistribution':
                    logger.warning(f"CloudFront distribution {dist_id} not found, may already be deleted.")
                elif code == 'DistributionNotDisabled':
                    logger.error(f"CloudFront distribution {dist_id} is not yet disabled, will be retried on next run.")
                elif code in ('Throttling', 'ThrottlingException', 'TooManyRequestsException'):
                    logger.warning(f"Throttled while deleting CloudFront distribution {dist_id}, sleeping 5s.")
                    time.sleep(5)
                else:
                    logger.error(f"Error deleting CloudFront distribution {dist_id}: {e}")
            except Exception as e:
                logger.error(f"Unexpected error deleting CloudFront distribution {dist_id}: {e}")

        logger.success("CloudFront distribution cleanup pass complete.")

    def delete_eventbridge_rules(self, region_name):
        events = self._client('events', region_name)

        for bus in self._list(events, 'list_event_buses', 'EventBuses'):
            bus_name = bus['Name']

            def delete(rule_name):
                targets = self._list(events, 'list_targets_by_rule', 'Targets', Rule=rule_name, EventBusName=bus_name)
                if targets:
                    events.remove_targets(Rule=rule_name, EventBusName=bus_name, Ids=[t['Id'] for t in targets])
                events.delete_rule(Name=rule_name, EventBusName=bus_name)

            self._delete_each(region_name, f'EventBridge rule on {bus_name}',
                              [r['Name'] for r in self._list(events, 'list_rules', 'Rules', EventBusName=bus_name)],
                              delete)

    def delete_log_groups(self, region_name):
        client = self._client('logs', region_name)
        self._delete_each(region_name, 'CloudWatch log group',
                          [g['logGroupName'] for g in self._list(client, 'describe_log_groups', 'logGroups')],
                          lambda name: client.delete_log_group(logGroupName=name))

    def delete_http_apis(self, region_name):
        client = self._client('apigatewayv2', region_name)
        self._delete_each(region_name, 'API Gateway HTTP API',
                          [a['ApiId'] for a in self._list(client, 'get_apis', 'Items')],
                          lambda api_id: client.delete_api(ApiId=api_id))

    def delete_rest_apis(self, region_name):
        # APIGateway has very low default rate limits (~5 RPS), use adaptive retry mode
        config = Config(retries={'max_attempts': 10, 'mode': 'adaptive'})
        client = self._client('apigateway', region_name, config=config)

        try:
            apis = self._list(client, 'get_rest_apis', 'items')
        except ClientError as e:
            logger.error(f"Failed to list REST APIs in {region_name}: {e}")
            return

        if not apis:
            return
        logger.warning(f"Api Gateway REST APIs Found: count({len(apis)})")
        for api in apis:
            api_id = api['id']
            api_name = api.get('name', '<unnamed>')

            # Manual exponential backoff in addition to adaptive retries to be safe against TooManyRequestsException
            for attempt in range(self.max_retries):
                try:
                    client.delete_rest_api(restApiId=api_id)
                    logger.info(f"Successfully deleted API:{region_name}=> {api_name} ({api_id})")
                    # APIGateway requires ~30s between successive delete_rest_api calls in some accounts
                    if not self.dry_run:
                        time.sleep(30)
                    break
                except client.exceptions.NotFoundException:
                    logger.warning(f"API {api_name} ({api_id}) not found. It might have been already deleted.")
                    break
                except client.exceptions.TooManyRequestsException as e:
                    backoff = min(60, (2 ** attempt))
                    logger.warning(
                        f"Throttled deleting API {api_name} ({api_id}), retry {attempt + 1}/{self.max_retries} in {backoff}s"
                    )
                    time.sleep(backoff)
                except ClientError as e:
                    logger.error(f"Error deleting API {api_name} ({api_id}): {e}")
                    break
                except Exception as e:
                    logger.error(f"Error deleting API {api_name} ({api_id}): {e}")
                    break

    def delete_all_secrets(self, region_name):
        client = self._client('secretsmanager', region_name)
        paginator = client.get_paginator('list_secrets')

        for page in paginator.paginate():
            for secret in page['SecretList']:
                secret_name = secret['Name']
                try:
                    response = client.describe_secret(SecretId=secret_name)
                    replication_status_list = response.get('ReplicationStatus')
                    
                    if replication_status_list is not None:
                        for replication_status in replication_status_list:
                            region = replication_status.get('Region')
                            status = replication_status.get('Status')
                            
                            if status == 'InSync':
                                logger.info(f"Replica found for secret {region_name} => {secret_name} in region {region}. Removing replica before deletion.")
                                client.remove_regions_from_replication(SecretId=secret_name, RemoveReplicaRegions=[region])
                                logger.info(f"Replica removed successfully for secret {region_name} => {secret_name} in region {region}.")
                            else:
                                logger.warning(f"Failed to delete secret {region_name} => {secret_name} in region {region}. Replicas still exist.")

                        # After removing replicas, describe the secret again to get updated replication status
                        response = client.describe_secret(SecretId=secret_name)
                        replication_status_list = response.get('ReplicationStatus')
                        if replication_status_list is not None:
                            all_replicas_removed = all(replication_status.get('Status') != 'InSync' for replication_status in replication_status_list)
                        else:
                            all_replicas_removed = True

                        if all_replicas_removed:
                            logger.info(f"All replicas of secret {region_name} => {secret_name} have been successfully removed. Deleting the secret.")
                            client.delete_secret(SecretId=secret_name, ForceDeleteWithoutRecovery=True)
                            logger.success(f"Successfully deleted secret: {region_name} => {secret_name}")
                        else:
                            logger.warning(f"Failed to delete secret {region_name} => {secret_name}. Replicas still exist.")
                    else:
                        # logger.warning(f"No replication status found for secret {region_name} => {secret_name}.")
                        # If there are no replicas, try deleting the secret directly
                        client.delete_secret(SecretId=secret_name, ForceDeleteWithoutRecovery=True)
                        logger.success(f"Successfully deleted secret: {region_name} => {secret_name}")
                        
                except client.exceptions.ResourceNotFoundException:
                    logger.warning(f"Secret {secret_name} not found. It might have been already deleted.")
                except Exception as e:
                    logger.error(f"Error deleting secret {region_name} => {secret_name}: {e}")

    def delete_amis(self, region_name):
        ec2 = self._client('ec2', region_name)

        def delete(ami):
            ec2.deregister_image(ImageId=ami['ImageId'])
            for device in ami.get('BlockDeviceMappings', []):
                snapshot_id = device.get('Ebs', {}).get('SnapshotId')
                if snapshot_id:
                    ec2.delete_snapshot(SnapshotId=snapshot_id)

        self._delete_each(region_name, 'AMI', self._list(ec2, 'describe_images', 'Images', Owners=['self']),
                          delete, name=lambda ami: ami['ImageId'])

    def delete_key_pairs(self, region_name):
        ec2 = self._client('ec2', region_name)
        self._delete_each(region_name, 'key pair', [k['KeyName'] for k in ec2.describe_key_pairs()['KeyPairs']],
                          lambda name: ec2.delete_key_pair(KeyName=name))

    def delete_launch_templates(self, region_name):
        ec2 = self._client('ec2', region_name)
        templates = self._list(ec2, 'describe_launch_templates', 'LaunchTemplates')
        self._delete_each(region_name, 'launch template', [t['LaunchTemplateId'] for t in templates],
                          lambda i: ec2.delete_launch_template(LaunchTemplateId=i))

    def delete_namespaces(self, region_name):
        client = self._client('servicediscovery', region_name)

        def delete_service(service_id):
            for instance in self._list(client, 'list_instances', 'Instances', ServiceId=service_id):
                client.deregister_instance(ServiceId=service_id, InstanceId=instance['Id'])
            self._poll(f"Cloud Map instances of {service_id}",
                       lambda: not self._list(client, 'list_instances', 'Instances', ServiceId=service_id),
                       timeout=300, delay=5)
            client.delete_service(Id=service_id)

        # A namespace that still contains services cannot be deleted.
        self._delete_each(region_name, 'Cloud Map service',
                          [s['Id'] for s in self._list(client, 'list_services', 'Services')], delete_service)
        accepted = self._delete_each(region_name, 'Cloud Map namespace',
                                     [n['Id'] for n in self._list(client, 'list_namespaces', 'Namespaces')],
                                     lambda i: client.delete_namespace(Id=i))
        if accepted:
            # Deleting a DNS namespace also removes its Route 53 zone, in the background.
            self._poll(f"Cloud Map namespaces in {region_name}", lambda: not [
                n for n in self._list(client, 'list_namespaces', 'Namespaces') if n['Id'] in accepted],
                timeout=300, delay=5)

    def delete_db_instance_automated_backups(self, region_name):
        rds = self._client('rds', region_name)
        # Backups of an instance that still exists ("active") go away with that instance.
        backups = [b for b in self._list(rds, 'describe_db_instance_automated_backups', 'DBInstanceAutomatedBackups')
                   if b.get('Status') != 'active']

        def delete(backup):
            if backup.get('DBInstanceAutomatedBackupsArn'):
                rds.delete_db_instance_automated_backup(
                    DBInstanceAutomatedBackupsArn=backup['DBInstanceAutomatedBackupsArn'])
            else:
                rds.delete_db_instance_automated_backup(DbiResourceId=backup['DbiResourceId'])

        self._delete_each(region_name, 'RDS automated backup', backups, delete,
                          name=lambda backup: backup['DBInstanceIdentifier'])

    def wait_for_role_deletion(self, iam, role_name):

        last_response = None

        for _ in range(self.max_retries):
            try:
                last_response = iam.get_role(RoleName=role_name)
            except iam.exceptions.NoSuchEntityException:
                return

            time.sleep(self.waiter_delay)

        raise WaiterError(name="RoleDeletionWaiter", reason="Role deletion waiter timed out", last_response=last_response)

    def delete_all_roles(self):
        iam = self._client('iam')
        response = iam.list_roles()

        for role in response['Roles']:
            role_name = role['RoleName']

            if role['Arn'].startswith('arn:aws:iam::aws:role/') or role['Path'].startswith('/aws-service-role/'):
                # logger.info(f"Skipping deletion of protected role: {role_name}")
                continue

            # Detach and delete inline policies
            response_policies = iam.list_role_policies(RoleName=role_name)
            policy_names = response_policies['PolicyNames']

            for policy_name in policy_names:
                iam.delete_role_policy(RoleName=role_name, PolicyName=policy_name)

            # Detach managed policies
            response_attached_policies = iam.list_attached_role_policies(RoleName=role_name)
            attached_policies = response_attached_policies['AttachedPolicies']

            for policy in attached_policies:
                policy_arn = policy['PolicyArn']
                iam.detach_role_policy(RoleName=role_name, PolicyArn=policy_arn)

            # Remove the role from associated instance profiles
            response_instance_profiles = iam.list_instance_profiles_for_role(RoleName=role_name)
            instance_profiles = response_instance_profiles['InstanceProfiles']

            for instance_profile in instance_profiles:
                instance_profile_name = instance_profile['InstanceProfileName']
                iam.remove_role_from_instance_profile(
                    InstanceProfileName=instance_profile_name,
                    RoleName=role_name
                )
                time.sleep(1)  # Wait for a second to allow the removal to propagate

            iam.delete_role(RoleName=role_name)

            try:
                self.wait_for_role_deletion(iam, role_name)
            except WaiterError as e:
                logger.error(f"Failed to delete role: {role_name}. Error: {str(e)}")

    def delete_db_cluster_snapshots(self, region_name):
        rds = self._client('rds', region_name)
        snapshots = self._list(rds, 'describe_db_cluster_snapshots', 'DBClusterSnapshots', SnapshotType='manual')
        self._delete_each(region_name, 'DB cluster snapshot', [s['DBClusterSnapshotIdentifier'] for s in snapshots],
                          lambda i: rds.delete_db_cluster_snapshot(DBClusterSnapshotIdentifier=i))

    def delete_rds_option_groups(self, region_name):
        rds = self._client('rds', region_name)
        groups = [g['OptionGroupName'] for g in self._list(rds, 'describe_option_groups', 'OptionGroupsList')]
        self._delete_each(region_name, 'RDS option group', [g for g in groups if not g.startswith('default')],
                          lambda name: rds.delete_option_group(OptionGroupName=name))

    def delete_lambda_layers(self, region_name):
        client = self._client('lambda', region_name)
        versions = [(layer['LayerName'], version['Version'])
                    for layer in self._list(client, 'list_layers', 'Layers')
                    for version in self._list(client, 'list_layer_versions', 'LayerVersions',
                                              LayerName=layer['LayerName'])]
        self._delete_each(region_name, 'Lambda layer version', versions,
                          lambda v: client.delete_layer_version(LayerName=v[0], VersionNumber=v[1]),
                          name=lambda v: f"{v[0]}:{v[1]}")

    def delete_db_cluster_parameter_groups(self, region_name):
        rds = self._client('rds', region_name)
        groups = [g['DBClusterParameterGroupName'] for g in
                  self._list(rds, 'describe_db_cluster_parameter_groups', 'DBClusterParameterGroups')]
        self._delete_each(region_name, 'DB cluster parameter group', [g for g in groups if not g.startswith('default')],
                          lambda name: rds.delete_db_cluster_parameter_group(DBClusterParameterGroupName=name))

    def delete_rds_parameter_groups(self, region_name):
        rds = self._client('rds', region_name)
        groups = [g['DBParameterGroupName'] for g in
                  self._list(rds, 'describe_db_parameter_groups', 'DBParameterGroups')]
        self._delete_each(region_name, 'DB parameter group', [g for g in groups if not g.startswith('default')],
                          lambda name: rds.delete_db_parameter_group(DBParameterGroupName=name))

    def delete_rds_proxies(self, region_name):
        rds = self._client('rds', region_name)
        self._delete_each(region_name, 'RDS proxy',
                          [p['DBProxyName'] for p in self._list(rds, 'describe_db_proxies', 'DBProxies')],
                          lambda name: rds.delete_db_proxy(DBProxyName=name))

    def delete_rds_subnet_groups(self, region_name):
        rds = self._client('rds', region_name)
        self._delete_each(region_name, 'DB subnet group',
                          [g['DBSubnetGroupName'] for g in
                           self._list(rds, 'describe_db_subnet_groups', 'DBSubnetGroups')],
                          lambda name: rds.delete_db_subnet_group(DBSubnetGroupName=name))

    def delete_ecs_tasks(self, region_name):
        ecs = self._client('ecs', region_name)
        self._delete_each(region_name, 'active ECS task definition',
                          self._list(ecs, 'list_task_definitions', 'taskDefinitionArns', status='ACTIVE'),
                          lambda arn: ecs.deregister_task_definition(taskDefinition=arn))
        inactive = self._list(ecs, 'list_task_definitions', 'taskDefinitionArns', status='INACTIVE')
        # The API accepts at most 10 task definitions per call.
        for start in range(0, len(inactive), 10):
            response = ecs.delete_task_definitions(taskDefinitions=inactive[start:start + 10])
            for failure in response.get('failures', []):
                logger.error(f"{region_name}: could not delete ECS task definition "
                             f"{failure.get('arn')}: {failure.get('reason')}")

    def delete_ecs_cluster(self, region_name):
        ecs = self._client('ecs', region_name)

        def empty(cluster):
            for service in self._list(ecs, 'list_services', 'serviceArns', cluster=cluster):
                ecs.delete_service(cluster=cluster, service=service, force=True)
            for task in self._list(ecs, 'list_tasks', 'taskArns', cluster=cluster):
                ecs.stop_task(cluster=cluster, task=task)
            for instance in self._list(ecs, 'list_container_instances', 'containerInstanceArns', cluster=cluster):
                ecs.deregister_container_instance(cluster=cluster, containerInstance=instance, force=True)

        def delete(cluster):
            empty(cluster)
            # Tasks take a while to stop, and the cluster cannot be deleted before that.
            for attempt in range(self.max_retries * 3):
                try:
                    ecs.delete_cluster(cluster=cluster)
                    return
                except ClientError as e:
                    code = e.response['Error']['Code']
                    if not code.startswith('ClusterContains') and code != 'UpdateInProgressException':
                        raise
                    last_error = e
                    time.sleep(self.retry_delay)
            raise last_error

        self._delete_each(region_name, 'ECS cluster', self._list(ecs, 'list_clusters', 'clusterArns'), delete)

    def delete_ecr(self, region_name):
        ecr = self._client('ecr', region_name)
        self._delete_each(region_name, 'ECR repository',
                          [r['repositoryName'] for r in self._list(ecr, 'describe_repositories', 'repositories')],
                          lambda name: ecr.delete_repository(repositoryName=name, force=True))

    def delete_s3_buckets(self, region_name='us-east-1'):
        s3 = self._client('s3', region_name)
        # ExpectedBucketOwner makes every call fail if the bucket belongs to another account.
        owner = self.aws_account_id

        def delete(bucket):
            for page in s3.get_paginator('list_object_versions').paginate(Bucket=bucket, ExpectedBucketOwner=owner):
                objects = [{'Key': o['Key'], 'VersionId': o['VersionId']}
                           for o in page.get('Versions', []) + page.get('DeleteMarkers', [])]
                if not objects:
                    continue
                response = s3.delete_objects(Bucket=bucket, Delete={'Objects': objects, 'Quiet': True},
                                             ExpectedBucketOwner=owner)
                errors = response.get('Errors', [])
                if errors:
                    raise RuntimeError(f"{len(errors)} object(s) could not be deleted, first: "
                                       f"{errors[0].get('Key')}: {errors[0].get('Message')}")
            s3.delete_bucket(Bucket=bucket, ExpectedBucketOwner=owner)

        self._delete_each('global', 'S3 bucket', [b['Name'] for b in self._list(s3, 'list_buckets', 'Buckets')], delete)

    def delete_dynamodb_tables(self, region_name):
        dynamodb = self._client('dynamodb', region_name)
        for table in self._list(dynamodb, 'list_tables', 'TableNames'):
            logger.warning(f"Deleting DynamoDB table: {table}")
            self._delete_dynamodb_table(dynamodb, table)

    def _delete_dynamodb_table(self, dynamodb, table):
        """Delete a single DynamoDB table, disabling deletion protection if needed."""
        try:
            dynamodb.delete_table(TableName=table)
            logger.success(f"Successfully deleted DynamoDB table: {table}")
            return
        except dynamodb.exceptions.ResourceNotFoundException:
            logger.warning(f"DynamoDB table {table} not found. It might have been already deleted.")
            return
        except ClientError as e:
            err_code = e.response.get('Error', {}).get('Code', '')
            err_msg = e.response.get('Error', {}).get('Message', '') or str(e)
            # Newer DynamoDB tables can have deletion protection enabled, which
            # blocks delete_table with a ValidationException. Disable it first.
            if err_code != 'ValidationException' or 'protected against deletion' not in err_msg.lower():
                logger.error(f"Error deleting DynamoDB table {table}: {e}")
                return

        # Disable deletion protection and retry once.
        try:
            logger.info(f"Disabling deletion protection on DynamoDB table {table}")
            dynamodb.update_table(TableName=table, DeletionProtectionEnabled=False)
            dynamodb.get_waiter('table_exists').wait(
                TableName=table,
                WaiterConfig={'Delay': 5, 'MaxAttempts': 60},
            )
            dynamodb.delete_table(TableName=table)
            logger.success(f"Successfully deleted DynamoDB table: {table}")
        except Exception as e:
            logger.error(f"Error deleting DynamoDB table {table} after disabling protection: {e}")

    def delete_dynamodb_backups(self, region_name):
        dynamodb = self._client('dynamodb', region_name)
        self._delete_each(region_name, 'DynamoDB backup',
                          [b['BackupArn'] for b in self._list(dynamodb, 'list_backups', 'BackupSummaries')],
                          lambda arn: dynamodb.delete_backup(BackupArn=arn))

    def delete_all_kinesis_data_streams(self, region_name):
        kinesis = self._client('kinesis', region_name)
        accepted = self._delete_each(
            region_name, 'Kinesis data stream', self._list(kinesis, 'list_streams', 'StreamNames'),
            lambda name: kinesis.delete_stream(StreamName=name, EnforceConsumerDeletion=True))
        for name in accepted:
            self._wait(kinesis, 'stream_not_exists', 10, 30, StreamName=name)

    def delete_firehose_delivery_streams(self, region_name):
        firehose = self._client('firehose', region_name)

        def list_streams():
            # This API has its own way of paging, by the last name returned.
            names, kwargs = [], {}
            while True:
                response = firehose.list_delivery_streams(**kwargs)
                names.extend(response['DeliveryStreamNames'])
                if not response['HasMoreDeliveryStreams'] or not response['DeliveryStreamNames']:
                    return names
                kwargs = {'ExclusiveStartDeliveryStreamName': names[-1]}

        accepted = self._delete_each(region_name, 'Firehose stream', list_streams(),
                                     lambda name: firehose.delete_delivery_stream(DeliveryStreamName=name))
        if accepted:
            self._poll(f"Firehose streams in {region_name}", lambda: not set(accepted) & set(list_streams()))

    def delete_redshift_subnet_groups(self, region_name):
        redshift = self._client('redshift', region_name)
        groups = [g['ClusterSubnetGroupName'] for g in
                  self._list(redshift, 'describe_cluster_subnet_groups', 'ClusterSubnetGroups')]
        self._delete_each(region_name, 'Redshift subnet group', [g for g in groups if g != 'default'],
                          lambda name: redshift.delete_cluster_subnet_group(ClusterSubnetGroupName=name))

    def delete_all_redshift_clusters(self, region_name):
        client = self._client('redshift', region_name)
        accepted = self._delete_each(
            region_name, 'Redshift cluster',
            [c['ClusterIdentifier'] for c in self._list(client, 'describe_clusters', 'Clusters')],
            lambda i: client.delete_cluster(ClusterIdentifier=i, SkipFinalClusterSnapshot=True))
        for identifier in accepted:
            self._wait(client, 'cluster_deleted', 15, 80, ClusterIdentifier=identifier)

    def delete_peering_connection(self, region_name):
        ec2 = self._client('ec2', region_name)
        connections = self._list(
            ec2, 'describe_vpc_peering_connections', 'VpcPeeringConnections',
            Filters=[{'Name': 'status-code', 'Values': ['pending-acceptance', 'provisioning', 'active']}])
        accepted = self._delete_each(region_name, 'VPC peering connection',
                                     [c['VpcPeeringConnectionId'] for c in connections],
                                     lambda i: ec2.delete_vpc_peering_connection(VpcPeeringConnectionId=i))
        for connection_id in accepted:
            self._wait(ec2, 'vpc_peering_connection_deleted', 5, 24, VpcPeeringConnectionIds=[connection_id])

    def delete_load_balancer(self, region_name):
        self._run_step('delete_vpc_endpoint_services', region_name)
        client = self._client('elbv2', region_name)

        def delete(arn):
            client.modify_load_balancer_attributes(
                LoadBalancerArn=arn, Attributes=[{'Key': 'deletion_protection.enabled', 'Value': 'false'}])
            # This also deletes the listeners.
            client.delete_load_balancer(LoadBalancerArn=arn)

        accepted = self._delete_each(
            region_name, 'load balancer',
            [lb['LoadBalancerArn'] for lb in self._list(client, 'describe_load_balancers', 'LoadBalancers')], delete)
        for arn in accepted:
            self._wait(client, 'load_balancers_deleted', 10, 30, LoadBalancerArns=[arn])

    def delete_target_groups(self, region_name):
        client = self._client('elbv2', region_name)
        self._delete_each(region_name, 'target group',
                          [t['TargetGroupArn'] for t in self._list(client, 'describe_target_groups', 'TargetGroups')],
                          lambda arn: client.delete_target_group(TargetGroupArn=arn))

    def delete_route_tables(self, region_name):
        ec2 = self._client('ec2', region_name)
        keep = self._default_vpc_ids(region_name)

        def delete(table):
            for association in table['Associations']:
                ec2.disassociate_route_table(AssociationId=association['RouteTableAssociationId'])
            ec2.delete_route_table(RouteTableId=table['RouteTableId'])

        # The main route table goes away with its VPC.
        tables = [t for t in self._list(ec2, 'describe_route_tables', 'RouteTables')
                  if t['VpcId'] not in keep and not any(a.get('Main') for a in t['Associations'])]
        self._delete_each(region_name, 'route table', tables, delete, name=lambda table: table['RouteTableId'])

    def delete_network_interface(self, region_name):
        ec2 = self._client('ec2', region_name)
        interfaces = self._list(ec2, 'describe_network_interfaces', 'NetworkInterfaces')
        for interface in interfaces:
            if interface['Status'] != 'available':
                logger.warning(f"{region_name}: network interface {interface['NetworkInterfaceId']} is still in use: "
                               f"{interface.get('Description') or 'no description'}")
        self._delete_each(region_name, 'network interface',
                          [i['NetworkInterfaceId'] for i in interfaces if i['Status'] == 'available'],
                          lambda i: ec2.delete_network_interface(NetworkInterfaceId=i))

    def delete_sg(self, region_name):
        """Delete every non-default security group."""
        ec2 = self._client('ec2', region_name)
        groups = self._list(ec2, 'describe_security_groups', 'SecurityGroups')
        default_ids = {g['GroupId'] for g in groups if g['GroupName'] == 'default'}
        to_delete = [g['GroupId'] for g in groups if g['GroupId'] not in default_ids]
        if not to_delete:
            return

        # Groups that refer to each other block each other, so drop those rules first.
        for rule in self._list(ec2, 'describe_security_group_rules', 'SecurityGroupRules'):
            if rule.get('ReferencedGroupInfo', {}).get('GroupId') not in to_delete:
                continue
            revoke = ec2.revoke_security_group_egress if rule['IsEgress'] else ec2.revoke_security_group_ingress
            try:
                revoke(GroupId=rule['GroupId'], SecurityGroupRuleIds=[rule['SecurityGroupRuleId']])
            except ClientError as e:
                logger.error(f"{region_name}: could not remove rule {rule['SecurityGroupRuleId']}: {e}")

        self._delete_each(region_name, 'security group', to_delete,
                          lambda group_id: ec2.delete_security_group(GroupId=group_id))

    def delete_cognito_user_pools(self, region_name: str):
        client = self._client('cognito-idp', region_name)

        # Initialize pagination for listing user pools
        paginator = client.get_paginator('list_user_pools')
        page_iterator = paginator.paginate(MaxResults=60)
        try:
            for page in page_iterator:
                user_pools = page.get('UserPools', [])
                

                for pool in user_pools:
                    res = client.describe_user_pool(UserPoolId=pool['Id'])
                    user_pool = res['UserPool']
                    deletion_protection = user_pool.get('DeletionProtection', 'ACTIVE')
                    if deletion_protection == 'ACTIVE':
                        try:
                            self._disable_user_pool_deletion_protection(client, user_pool)
                        except Exception as e:
                            logger.error(
                                f"Failed to disable deletion protection for user pool {user_pool['Id']}: {e}"
                            )
                            continue
                    try:
                        client.delete_user_pool(UserPoolId=user_pool['Id'])
                        logger.success(f"User pool ({user_pool['Id']}) deleted successfully.")
                    except Exception as e:
                        logger.error(f"Failed to delete user pool {user_pool['Id']}: {e}")
        except Exception as e:
            logger.error(f"Failed to update user pool: {e}")

    @staticmethod
    def _disable_user_pool_deletion_protection(client, user_pool):
        """Disable a user pool's DeletionProtection without echoing optional fields back.

        ``update_user_pool`` accepts every parameter as optional, but if a field
        is present in the request boto3 / Cognito validates it. EmailConfiguration
        and SmsConfiguration reference external SES identities and SNS caller
        ARNs that may have been deleted already, so re-sending them causes
        InvalidParameterException. We deliberately omit those fields.
        """
        params = {
            'UserPoolId': user_pool['Id'],
            'DeletionProtection': 'INACTIVE',
        }
        # Preserve only safe fields. Anything that points at external
        # resources (SES identities, SNS caller ARNs, Lambda ARNs) is dropped
        # because the targets may already be gone, which would make
        # update_user_pool fail. Defaults are fine since we delete next.
        for key in (
            'AutoVerifiedAttributes',
            'MfaConfiguration',
            'AccountRecoverySetting',
            'UserPoolTags',
            'UserAttributeUpdateSettings',
            'UserPoolAddOns',
            'AdminCreateUserConfig',
            'Policies',
        ):
            if key in user_pool:
                params[key] = user_pool[key]

        try:
            client.update_user_pool(**params)
            return
        except ClientError as e:
            code = e.response.get('Error', {}).get('Code', '')
            if code != 'InvalidParameterException':
                raise
            logger.warning(
                f"User pool {user_pool['Id']}: update with preserved fields failed ({e}); "
                f"retrying with minimal payload."
            )

        # Final fallback: only flip the protection flag. If even this fails,
        # bubble the error up so the caller logs and skips the pool.
        client.update_user_pool(
            UserPoolId=user_pool['Id'],
            DeletionProtection='INACTIVE',
        )

    def delete_cognito_identity_pools(self, region_name: str):
        client = self._client('cognito-identity', region_name)
        pools = self._list(client, 'list_identity_pools', 'IdentityPools', PaginationConfig={'PageSize': 60})
        self._delete_each(region_name, 'Cognito identity pool', [p['IdentityPoolId'] for p in pools],
                          lambda i: client.delete_identity_pool(IdentityPoolId=i))

    def delete_sns_topics(self, region_name: str):
        sns_client = self._client('sns', region_name)

        def get_all_topics():
            """Retrieve all SNS topics in the specified region, handling pagination."""
            next_token = None
            while True:
                if next_token:
                    response = sns_client.list_topics(NextToken=next_token)
                else:
                    response = sns_client.list_topics()
                yield from response.get('Topics', [])
                next_token = response.get('NextToken')
                if not next_token:
                    break

        for topic in get_all_topics():
            topic_arn = topic['TopicArn']
            try:
                sns_client.delete_topic(TopicArn=topic_arn)
                logger.info(f"Successfully deleted SNS Topic: {topic_arn} in region {region_name}")
            except sns_client.exceptions.NotFoundException:
                logger.warning(f"SNS Topic {topic_arn} not found in region {region_name}")
            except Exception as e:
                logger.error(f"Failed to delete SNS Topic {topic_arn} in region {region_name}: {e}")

    def delete_vpc(self, region_name):
        ec2 = self._client('ec2', region_name)
        keep = self._default_vpc_ids(region_name)

        def delete(vpc_id):
            for attempt in range(1, self.max_retries + 1):
                try:
                    ec2.delete_vpc(VpcId=vpc_id)
                    return
                except ClientError as e:
                    if e.response['Error']['Code'] != 'DependencyViolation' or attempt == self.max_retries:
                        raise
                    logger.info(f"{region_name}: VPC {vpc_id} is still in use, retrying in {self.retry_delay}s")
                    time.sleep(self.retry_delay)

        self._delete_each(region_name, 'VPC',
                          [v['VpcId'] for v in self._list(ec2, 'describe_vpcs', 'Vpcs') if v['VpcId'] not in keep],
                          delete)

    def delete_subnets(self, region_name):
        ec2 = self._client('ec2', region_name)
        keep = self._default_vpc_ids(region_name)
        self._delete_each(region_name, 'subnet',
                          [s['SubnetId'] for s in self._list(ec2, 'describe_subnets', 'Subnets')
                           if s['VpcId'] not in keep],
                          lambda i: ec2.delete_subnet(SubnetId=i))

    def delete_endpoints(self, region_name):
        ec2 = self._client('ec2', region_name)

        def delete(endpoint_id):
            # This API reports failures in the response instead of raising.
            response = ec2.delete_vpc_endpoints(VpcEndpointIds=[endpoint_id])
            for failure in response.get('Unsuccessful', []):
                raise RuntimeError(failure.get('Error', {}).get('Message'))

        endpoints = [e['VpcEndpointId'] for e in self._list(ec2, 'describe_vpc_endpoints', 'VpcEndpoints')
                     if e.get('State', '').lower() not in ('deleting', 'deleted')]
        accepted = self._delete_each(region_name, 'VPC endpoint', endpoints, delete)
        if accepted:
            self._poll(f"VPC endpoints in {region_name}", lambda: not [
                e for e in self._list(ec2, 'describe_vpc_endpoints', 'VpcEndpoints')
                if e['VpcEndpointId'] in accepted and e.get('State', '').lower() != 'deleted'], timeout=300)

    def delete_db_instances(self, region_name, skip_clusters=()):
        rds = self._client('rds', region_name)

        def delete(instance):
            if instance.get('DeletionProtection') and not instance.get('DBClusterIdentifier'):
                self._unprotect_db_instance(rds, instance)
            rds.delete_db_instance(DBInstanceIdentifier=instance['DBInstanceIdentifier'],
                                   SkipFinalSnapshot=True, DeleteAutomatedBackups=True)

        instances = [i for i in self._list(rds, 'describe_db_instances', 'DBInstances')
                     if i.get('DBClusterIdentifier') not in skip_clusters or not i.get('DBClusterIdentifier')]
        self._delete_each(region_name, 'RDS instance', [i for i in instances if i['DBInstanceStatus'] != 'deleting'],
                          delete, name=lambda i: i['DBInstanceIdentifier'])
        # Deletions run in parallel, so wait only after all of them were requested.
        failed_or_gone = {i['DBInstanceIdentifier'] for i in instances}
        self._poll(f"RDS instances in {region_name}", lambda: not [
            i for i in self._list(rds, 'describe_db_instances', 'DBInstances')
            if i['DBInstanceIdentifier'] in failed_or_gone and i['DBInstanceStatus'] == 'deleting'],
            timeout=2400, delay=20)

    def delete_all_notebook_instances(self, region_name):
        client = self._client('sagemaker', region_name)

        def delete(notebook):
            name = notebook['NotebookInstanceName']
            if notebook['NotebookInstanceStatus'] == 'InService':
                client.stop_notebook_instance(NotebookInstanceName=name)
            if notebook['NotebookInstanceStatus'] in ('InService', 'Stopping'):
                self._wait(client, 'notebook_instance_stopped', 15, 40, NotebookInstanceName=name)
            client.delete_notebook_instance(NotebookInstanceName=name)

        notebooks = [n for n in self._list(client, 'list_notebook_instances', 'NotebookInstances')
                     if n['NotebookInstanceStatus'] != 'Deleting']
        self._delete_each(region_name, 'SageMaker notebook', notebooks, delete,
                          name=lambda n: n['NotebookInstanceName'])

    def delete_rds(self, region_name):
        """Delete all RDS and Aurora clusters and instances, whatever state they are in."""
        rds = self._client('rds', region_name)
        clusters = [c for c in self._list(rds, 'describe_db_clusters', 'DBClusters') if c['Status'] != 'deleting']

        def cluster_available(identifier):
            return rds.describe_db_clusters(DBClusterIdentifier=identifier)['DBClusters'][0]['Status'] == 'available'

        for cluster in clusters:
            identifier = cluster['DBClusterIdentifier']
            try:
                if cluster['Status'] == 'stopped':
                    # A stopped cluster cannot be changed or deleted.
                    rds.start_db_cluster(DBClusterIdentifier=identifier)
                    self._poll(f"RDS cluster {identifier} to start", lambda: cluster_available(identifier),
                               timeout=1800, delay=20)
                if cluster.get('ReplicationSourceIdentifier'):
                    rds.promote_read_replica_db_cluster(DBClusterIdentifier=identifier)
                    self._poll(f"RDS cluster {identifier} to be promoted", lambda: cluster_available(identifier),
                               timeout=1800, delay=20)
                if cluster.get('DeletionProtection'):
                    rds.modify_db_cluster(DBClusterIdentifier=identifier, DeletionProtection=False,
                                          ApplyImmediately=True)
            except ClientError as e:
                logger.error(f"{region_name}: could not prepare RDS cluster {identifier}: {e}")

        # The instances of a Multi-AZ (non-Aurora) cluster are deleted by the cluster itself.
        multi_az = {c['DBClusterIdentifier'] for c in clusters if c.get('Engine') in ('mysql', 'postgres')}
        self.delete_db_instances(region_name, skip_clusters=multi_az)

        accepted = self._delete_each(
            region_name, 'RDS cluster', [c['DBClusterIdentifier'] for c in clusters],
            lambda i: rds.delete_db_cluster(DBClusterIdentifier=i, SkipFinalSnapshot=True))
        if accepted:
            self._poll(f"RDS clusters in {region_name}", lambda: not [
                c for c in self._list(rds, 'describe_db_clusters', 'DBClusters')
                if c['DBClusterIdentifier'] in accepted], timeout=1800, delay=20)

    def delete_lambda_functions(self, region_name):
        client = self._client('lambda', region_name)

        def delete(function):
            name = function['FunctionName']
            if function.get('VpcConfig', {}).get('VpcId'):
                # Detaching first releases the network interfaces sooner.
                client.update_function_configuration(
                    FunctionName=name, VpcConfig={'SecurityGroupIds': [], 'SubnetIds': []})
                self._wait(client, 'function_updated', 5, 60, FunctionName=name)
            client.delete_function(FunctionName=name)

        self._delete_each(region_name, 'Lambda function', self._list(client, 'list_functions', 'Functions'),
                          delete, name=lambda function: function['FunctionName'])

    def delete_internet_gateway(self, region_name):
        ec2 = self._client('ec2', region_name)
        keep = self._default_vpc_ids(region_name)

        def delete(gateway):
            for attachment in gateway['Attachments']:
                ec2.detach_internet_gateway(InternetGatewayId=gateway['InternetGatewayId'], VpcId=attachment['VpcId'])
            ec2.delete_internet_gateway(InternetGatewayId=gateway['InternetGatewayId'])

        gateways = [g for g in self._list(ec2, 'describe_internet_gateways', 'InternetGateways')
                    if not any(a['VpcId'] in keep for a in g['Attachments'])]
        self._delete_each(region_name, 'internet gateway', gateways, delete, name=lambda g: g['InternetGatewayId'])

    def delete_instances(self, region_name):
        ec2 = self._client('ec2', region_name)
        reservations = self._list(
            ec2, 'describe_instances', 'Reservations',
            Filters=[{'Name': 'instance-state-name', 'Values': ['running', 'pending', 'stopping', 'stopped']}])

        def terminate(instance_id):
            try:
                ec2.terminate_instances(InstanceIds=[instance_id])
            except ClientError as e:
                if e.response['Error']['Code'] != 'OperationNotPermitted':
                    raise
                logger.info(f"{region_name}: turning off termination protection on {instance_id}")
                ec2.modify_instance_attribute(InstanceId=instance_id, DisableApiTermination={'Value': False})
                ec2.terminate_instances(InstanceIds=[instance_id])

        accepted = self._delete_each(region_name, 'EC2 instance',
                                     [i['InstanceId'] for r in reservations for i in r['Instances']], terminate)
        for instance_id in accepted:
            self._wait(ec2, 'instance_terminated', 15, 60, InstanceIds=[instance_id])

    def delete_redshift_serverless(self, region_name):
        client = self._client('redshift-serverless', region_name)
        # A namespace cannot be deleted while a workgroup uses it.
        workgroups = [w['workgroupName'] for w in self._list(client, 'list_workgroups', 'workgroups')
                      if w.get('status') != 'DELETING']
        self._delete_each(region_name, 'Redshift Serverless workgroup', workgroups,
                          lambda name: client.delete_workgroup(workgroupName=name))
        self._poll(f"Redshift Serverless workgroups in {region_name}",
                   lambda: not self._list(client, 'list_workgroups', 'workgroups'), timeout=1200, delay=15)
        namespaces = [n['namespaceName'] for n in self._list(client, 'list_namespaces', 'namespaces')
                      if n.get('status') != 'DELETING']
        self._delete_each(region_name, 'Redshift Serverless namespace', namespaces,
                          lambda name: client.delete_namespace(namespaceName=name))

    def delete_vpc_endpoint_services(self, region_name):
        """Delete PrivateLink services. A load balancer behind one cannot be deleted."""
        ec2 = self._client('ec2', region_name)

        def delete(service_id):
            connections = self._list(ec2, 'describe_vpc_endpoint_connections', 'VpcEndpointConnections',
                                     Filters=[{'Name': 'service-id', 'Values': [service_id]}])
            endpoint_ids = [c['VpcEndpointId'] for c in connections
                            if c.get('VpcEndpointState') in ('available', 'pendingAcceptance', 'pending')]
            if endpoint_ids:
                ec2.reject_vpc_endpoint_connections(ServiceId=service_id, VpcEndpointIds=endpoint_ids)
            response = ec2.delete_vpc_endpoint_service_configurations(ServiceIds=[service_id])
            for failure in response.get('Unsuccessful', []):
                raise RuntimeError(failure.get('Error', {}).get('Message'))

        services = self._list(ec2, 'describe_vpc_endpoint_service_configurations', 'ServiceConfigurations')
        self._delete_each(region_name, 'VPC endpoint service', [s['ServiceId'] for s in services], delete)

    def delete_classic_load_balancers(self, region_name):
        client = self._client('elb', region_name)
        balancers = self._list(client, 'describe_load_balancers', 'LoadBalancerDescriptions')
        self._delete_each(region_name, 'classic load balancer', [lb['LoadBalancerName'] for lb in balancers],
                          lambda name: client.delete_load_balancer(LoadBalancerName=name))

    def delete_nat_gateways(self, region_name):
        ec2 = self._client('ec2', region_name)
        gateways = self._list(ec2, 'describe_nat_gateways', 'NatGateways',
                              Filters=[{'Name': 'state', 'Values': ['pending', 'available']}])
        accepted = self._delete_each(region_name, 'NAT gateway', [g['NatGatewayId'] for g in gateways],
                                     lambda i: ec2.delete_nat_gateway(NatGatewayId=i))
        # Its Elastic IP and subnet stay in use until the gateway is really gone.
        for gateway_id in accepted:
            self._wait(ec2, 'nat_gateway_deleted', 15, 40, NatGatewayIds=[gateway_id])

    def _unprotect_db_instance(self, rds, instance):
        """Turn off deletion protection. A stopped instance has to be started for that."""
        identifier = instance['DBInstanceIdentifier']
        if instance['DBInstanceStatus'] == 'stopped':
            logger.info(f"Starting stopped RDS instance {identifier} to turn off its deletion protection")
            rds.start_db_instance(DBInstanceIdentifier=identifier)
            self._wait(rds, 'db_instance_available', 30, 60, DBInstanceIdentifier=identifier)
        rds.modify_db_instance(DBInstanceIdentifier=identifier, DeletionProtection=False, ApplyImmediately=True)

    def delete_auto_scaling_groups(self, region_name):
        """Must run before delete_instances, or the groups start replacements."""
        client = self._client('autoscaling', region_name)
        accepted = self._delete_each(
            region_name, 'Auto Scaling group',
            [g['AutoScalingGroupName'] for g in
             self._list(client, 'describe_auto_scaling_groups', 'AutoScalingGroups')],
            lambda name: client.delete_auto_scaling_group(AutoScalingGroupName=name, ForceDelete=True))
        if accepted:
            self._poll(f"Auto Scaling groups in {region_name}", lambda: not [
                g for g in self._list(client, 'describe_auto_scaling_groups', 'AutoScalingGroups')
                if g['AutoScalingGroupName'] in accepted], timeout=900, delay=15)

    def delete_eks_clusters(self, region_name):
        client = self._client('eks', region_name)

        def delete(cluster):
            nodegroups = self._list(client, 'list_nodegroups', 'nodegroups', clusterName=cluster)
            for nodegroup in nodegroups:
                client.delete_nodegroup(clusterName=cluster, nodegroupName=nodegroup)
            # Only one Fargate profile per cluster can be deleted at a time.
            for profile in self._list(client, 'list_fargate_profiles', 'fargateProfileNames', clusterName=cluster):
                client.delete_fargate_profile(clusterName=cluster, fargateProfileName=profile)
                self._wait(client, 'fargate_profile_deleted', 15, 60, clusterName=cluster, fargateProfileName=profile)
            for nodegroup in nodegroups:
                self._wait(client, 'nodegroup_deleted', 20, 60, clusterName=cluster, nodegroupName=nodegroup)
            if client.describe_cluster(name=cluster)['cluster'].get('deletionProtection'):
                client.update_cluster_config(name=cluster, deletionProtection=False)
                self._wait(client, 'cluster_active', 10, 60, name=cluster)
            client.delete_cluster(name=cluster)

        for cluster in self._delete_each(region_name, 'EKS cluster', self._list(client, 'list_clusters', 'clusters'),
                                         delete):
            self._wait(client, 'cluster_deleted', 20, 60, name=cluster)

    def delete_elasticache(self, region_name):
        client = self._client('elasticache', region_name)
        groups = [g['ReplicationGroupId'] for g in
                  self._list(client, 'describe_replication_groups', 'ReplicationGroups')]
        # Clusters that belong to a replication group are deleted with it.
        clusters = [c['CacheClusterId'] for c in self._list(client, 'describe_cache_clusters', 'CacheClusters')
                    if not c.get('ReplicationGroupId')]
        groups = self._delete_each(
            region_name, 'ElastiCache replication group', groups,
            lambda i: client.delete_replication_group(ReplicationGroupId=i, RetainPrimaryCluster=False))
        clusters = self._delete_each(region_name, 'ElastiCache cluster', clusters,
                                     lambda i: client.delete_cache_cluster(CacheClusterId=i))
        for group in groups:
            self._wait(client, 'replication_group_deleted', 20, 90, ReplicationGroupId=group)
        for cluster in clusters:
            self._wait(client, 'cache_cluster_deleted', 20, 90, CacheClusterId=cluster)

    def delete_elasticache_serverless(self, region_name):
        client = self._client('elasticache', region_name)
        accepted = self._delete_each(
            region_name, 'ElastiCache serverless cache',
            [c['ServerlessCacheName'] for c in self._list(client, 'describe_serverless_caches', 'ServerlessCaches')],
            lambda name: client.delete_serverless_cache(ServerlessCacheName=name))
        if accepted:
            self._poll(f"ElastiCache serverless caches in {region_name}", lambda: not [
                c for c in self._list(client, 'describe_serverless_caches', 'ServerlessCaches')
                if c['ServerlessCacheName'] in accepted], timeout=1200, delay=20)

    def delete_volumes(self, region_name):
        """Delete EBS volumes that are not attached to anything."""
        ec2 = self._client('ec2', region_name)
        volumes = self._list(ec2, 'describe_volumes', 'Volumes', Filters=[{'Name': 'status', 'Values': ['available']}])
        self._delete_each(region_name, 'EBS volume', [v['VolumeId'] for v in volumes],
                          lambda i: ec2.delete_volume(VolumeId=i))

    def delete_efs(self, region_name):
        efs = self._client('efs', region_name)

        def delete(file_system_id):
            for target in self._list(efs, 'describe_mount_targets', 'MountTargets', FileSystemId=file_system_id):
                efs.delete_mount_target(MountTargetId=target['MountTargetId'])
            # A file system cannot be deleted while it has mount targets.
            self._poll(f"mount targets of {file_system_id}", lambda: not self._list(
                efs, 'describe_mount_targets', 'MountTargets', FileSystemId=file_system_id), timeout=300)
            efs.delete_file_system(FileSystemId=file_system_id)

        self._delete_each(region_name, 'EFS file system',
                          [f['FileSystemId'] for f in self._list(efs, 'describe_file_systems', 'FileSystems')], delete)

    def delete_elastic_ip(self, region_name):
        ec2 = self._client('ec2', region_name)

        def release(address):
            if address.get('AssociationId'):
                ec2.disassociate_address(AssociationId=address['AssociationId'])
            ec2.release_address(AllocationId=address['AllocationId'])

        addresses = [a for a in ec2.describe_addresses()['Addresses'] if a.get('AllocationId')]
        self._delete_each(region_name, 'Elastic IP', addresses, release, name=lambda a: a.get('PublicIp'))

    def delete_all_sqs(self, region_name):
        client = self._client('sqs', region_name)
        # Without a page size, SQS returns 1000 queues at most and no token for the rest.
        queues = self._list(client, 'list_queues', 'QueueUrls', PaginationConfig={'PageSize': 1000})
        self._delete_each(region_name, 'SQS queue', queues, lambda url: client.delete_queue(QueueUrl=url))


def _parse_args(argv=None):
    steps = REGIONAL_STEPS + GLOBAL_STEPS
    parser = argparse.ArgumentParser(
        prog='aws-delete-all',
        description="Permanently deletes the resources of an AWS account. Asks for the account ID first.",
    )
    parser.add_argument('--dry-run', action='store_true', help="show what would be deleted, change nothing")
    parser.add_argument('--yes', action='store_true', help="do not ask for confirmation")
    parser.add_argument('--profile', help="AWS CLI profile to use")
    parser.add_argument('--region', action='append', default=[], metavar='REGION',
                        help="only this region (repeatable); leaves global services alone")
    parser.add_argument('--exclude-region', action='append', default=[], metavar='REGION',
                        help="leave this region alone (repeatable); leaves global services alone")
    parser.add_argument('--include-global', action='store_true', default=None,
                        help="with --region or --exclude-region, still delete S3, CloudFront and Route 53 "
                             "for the whole account")
    parser.add_argument('--skip', action='append', default=[], metavar='STEP', choices=steps,
                        help="skip a step (repeatable), see --list-steps")
    parser.add_argument('--keep-default-vpc', action='store_true', help="keep the default VPC of each region")
    parser.add_argument('--list-steps', action='store_true', help="print the step names and exit")
    return parser.parse_args(argv)


def main(argv=None):
    args = _parse_args(argv)
    if args.list_steps:
        print('\n'.join(REGIONAL_STEPS + GLOBAL_STEPS))
        return 0
    try:
        tool = AwsDeleteAll(
            profile=args.profile,
            dry_run=args.dry_run,
            regions=args.region,
            exclude_regions=args.exclude_region,
            skip=args.skip,
            include_global=args.include_global,
            keep_default_vpc=args.keep_default_vpc,
        )
        return 0 if tool.run(assume_yes=args.yes) else 1
    except KeyboardInterrupt:
        print("\nStopped. Deletions already requested continue in AWS.")
        return 130
    except (BotoCoreError, ClientError, ValueError) as e:
        print(f"Could not start: {e}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
