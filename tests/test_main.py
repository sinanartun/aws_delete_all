"""Runs the tool against moto, a local AWS simulator. Never talks to AWS."""
import http.server
import inspect
import json
import re
import socket
import threading
from datetime import datetime, timedelta, timezone

import boto3
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, MetadataRetrievalError
from moto import mock_aws

import main
from main import AwsDeleteAll

REGION = 'us-east-1'
ACCOUNT = '123456789012'


@pytest.fixture(autouse=True)
def aws(monkeypatch, tmp_path):
    for name in ('AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'AWS_SESSION_TOKEN'):
        monkeypatch.setenv(name, 'testing')
    monkeypatch.setenv('AWS_DEFAULT_REGION', REGION)
    monkeypatch.setenv('AWS_CONFIG_FILE', str(tmp_path / 'config'))
    monkeypatch.setenv('AWS_SHARED_CREDENTIALS_FILE', str(tmp_path / 'credentials'))
    monkeypatch.delenv('AWS_PROFILE', raising=False)
    monkeypatch.delenv('AWS_REGION', raising=False)
    monkeypatch.setattr(main.time, 'sleep', lambda seconds: None)
    monkeypatch.setattr(AwsDeleteAll, 'check_boto3_version', lambda self: None)
    with mock_aws():
        yield


def client(service):
    return boto3.client(service, region_name=REGION)


def record_calls(monkeypatch, tool, fake=None):
    """Record every API call of the tool as (operation, params). fake(name, params) may raise."""
    calls = []
    original = tool._client

    def patched(*args, **kwargs):
        c = original(*args, **kwargs)

        def params_hook(params, model, **kw):
            calls.append((model.name, dict(params)))
            if fake:
                fake(model.name, params)

        c.meta.events.register('provide-client-params', params_hook)
        return c

    monkeypatch.setattr(tool, '_client', patched)
    return calls


def make_vpc():
    ec2 = client('ec2')
    vpc = ec2.create_vpc(CidrBlock='10.0.0.0/16')['Vpc']['VpcId']
    subnet = ec2.create_subnet(VpcId=vpc, CidrBlock='10.0.1.0/24')['Subnet']['SubnetId']
    return ec2, vpc, subnet


def bucket_names():
    return [b['Name'] for b in client('s3').list_buckets()['Buckets']]


# --- safety ---------------------------------------------------------------

@pytest.mark.parametrize('answer, deleted', [
    ('', False), ('n', False), ('no', False), ('yep', False), (ACCOUNT, False),
    ('y', True), ('Y', True), (' yes ', True),
])
def test_only_y_or_yes_deletes(monkeypatch, answer, deleted):
    client('s3').create_bucket(Bucket='data')
    monkeypatch.setattr('builtins.input', lambda prompt: answer)
    AwsDeleteAll(regions=[REGION], include_global=True).run()
    assert bucket_names() == ([] if deleted else ['data'])


def test_no_terminal_means_no_deletion(monkeypatch):
    client('s3').create_bucket(Bucket='data')

    def no_terminal(prompt):
        raise EOFError

    monkeypatch.setattr('builtins.input', no_terminal)
    assert main.main([]) == 1
    assert bucket_names() == ['data']


def test_dry_run_changes_nothing():
    client('s3').create_bucket(Bucket='data')
    client('s3').put_object(Bucket='data', Key='k', Body=b'x')
    client('sqs').create_queue(QueueName='q')
    client('ecs').create_cluster(clusterName='c')
    ec2, vpc, subnet = make_vpc()
    ec2.create_nat_gateway(SubnetId=subnet, AllocationId=ec2.allocate_address(Domain='vpc')['AllocationId'])
    instance = ec2.run_instances(ImageId='ami-12c6146b', MinCount=1, MaxCount=1)['Instances'][0]['InstanceId']

    AwsDeleteAll(dry_run=True, regions=[REGION], include_global=True).run()

    assert client('s3').get_object(Bucket='data', Key='k')
    assert len(client('sqs').list_queues()['QueueUrls']) == 1
    assert len(client('ecs').list_clusters()['clusterArns']) == 1
    assert vpc in [v['VpcId'] for v in ec2.describe_vpcs()['Vpcs']]
    assert ec2.describe_nat_gateways()['NatGateways'][0]['State'] == 'available'
    state = ec2.describe_instances(InstanceIds=[instance])['Reservations'][0]['Instances'][0]['State']['Name']
    assert state == 'running'


def test_region_limits():
    client('s3').create_bucket(Bucket='data')
    client('sqs').create_queue(QueueName='here')
    boto3.client('sqs', region_name='eu-west-1').create_queue(QueueName='there')
    AwsDeleteAll(regions=[REGION]).run(assume_yes=True)
    assert bucket_names() == ['data']
    assert not client('sqs').list_queues().get('QueueUrls')
    assert boto3.client('sqs', region_name='eu-west-1').list_queues()['QueueUrls']


def test_unknown_region_and_step_are_refused():
    assert main.main(['--region', 'us-esat-1', '--yes']) == 2
    with pytest.raises(SystemExit):
        main.main(['--skip', 'delete_s3', '--yes'])


def test_skip():
    client('sqs').create_queue(QueueName='q')
    client('sns').create_topic(Name='t')
    AwsDeleteAll(regions=[REGION], skip=['delete_all_sqs']).run(assume_yes=True)
    assert client('sqs').list_queues()['QueueUrls']
    assert not client('sns').list_topics()['Topics']


@pytest.mark.parametrize('keep', [True, False])
def test_default_vpc(keep):
    _, vpc, _ = make_vpc()
    AwsDeleteAll(regions=[REGION], keep_default_vpc=keep).run(assume_yes=True)
    left = client('ec2').describe_vpcs()['Vpcs']
    assert [v['IsDefault'] for v in left] == ([True] if keep else [])
    assert bool(client('ec2').describe_subnets()['Subnets']) == keep


# --- one failure must not stop the rest -----------------------------------

def test_failed_step_does_not_stop_the_region(monkeypatch):
    client('ec2').run_instances(ImageId='ami-12c6146b', MinCount=1, MaxCount=1)
    client('sqs').create_queue(QueueName='q')

    def boom(self, region_name):
        raise RuntimeError('boom')

    monkeypatch.setattr(AwsDeleteAll, 'delete_instances', boom)
    tool = AwsDeleteAll(regions=[REGION])
    assert tool.run(assume_yes=True) is False
    assert any('boom' in error for error in tool.errors)
    assert not client('sqs').list_queues().get('QueueUrls')


def test_failed_item_does_not_stop_the_others(monkeypatch):
    for name in ('a', 'b', 'c'):
        client('logs').create_log_group(logGroupName=name)
    tool = AwsDeleteAll()

    def fake(name, params):
        if name == 'DeleteLogGroup' and params['logGroupName'] == 'b':
            raise ClientError({'Error': {'Code': 'AccessDenied', 'Message': 'no'}}, name)

    record_calls(monkeypatch, tool, fake)
    tool.delete_log_groups(REGION)
    assert [g['logGroupName'] for g in client('logs').describe_log_groups()['logGroups']] == ['b']
    assert len(tool.errors) == 1


def test_every_step_exists():
    for step in main.REGIONAL_STEPS + main.GLOBAL_STEPS:
        assert callable(getattr(AwsDeleteAll, step))


# --- services -------------------------------------------------------------

def test_more_than_one_page():
    dynamodb = client('dynamodb')
    for i in range(105):
        dynamodb.create_table(TableName=f't{i}', BillingMode='PAY_PER_REQUEST',
                              KeySchema=[{'AttributeName': 'id', 'KeyType': 'HASH'}],
                              AttributeDefinitions=[{'AttributeName': 'id', 'AttributeType': 'S'}])
    assert 'LastEvaluatedTableName' in dynamodb.list_tables()
    AwsDeleteAll().delete_dynamodb_tables(REGION)
    assert dynamodb.list_tables()['TableNames'] == []


def test_firehose_pages():
    s3 = {'RoleARN': 'arn:aws:iam::123456789012:role/r', 'BucketARN': 'arn:aws:s3:::b'}
    for i in range(12):
        client('firehose').create_delivery_stream(DeliveryStreamName=f's{i:02}', S3DestinationConfiguration=s3)
    AwsDeleteAll().delete_firehose_delivery_streams(REGION)
    assert client('firehose').list_delivery_streams()['DeliveryStreamNames'] == []


def test_more_than_50_lambda_functions(monkeypatch):
    # moto does not page list_functions, so the paging of the real API is imitated here.
    names = [f'f{i}' for i in range(120)]
    tool = AwsDeleteAll()
    deleted = []

    class FakePaginator:
        def paginate(self):
            for start in range(0, len(names), 50):
                yield {'Functions': [{'FunctionName': n} for n in names[start:start + 50]]}

    class FakeLambda:
        def can_paginate(self, operation):
            return True

        def get_paginator(self, operation):
            return FakePaginator()

        def delete_function(self, FunctionName):
            deleted.append(FunctionName)

    monkeypatch.setattr(tool, '_client', lambda *args: FakeLambda())
    tool.delete_lambda_functions(REGION)
    assert deleted == names


def test_protected_instance_is_terminated():
    ec2 = client('ec2')
    instance = ec2.run_instances(ImageId='ami-12c6146b', MinCount=1, MaxCount=1,
                                 DisableApiTermination=True)['Instances'][0]['InstanceId']
    AwsDeleteAll().delete_instances(REGION)
    state = ec2.describe_instances(InstanceIds=[instance])['Reservations'][0]['Instances'][0]['State']['Name']
    assert state == 'terminated'


def test_auto_scaling_group_does_not_bring_instances_back():
    _, _, subnet = make_vpc()
    asg = client('autoscaling')
    asg.create_launch_configuration(LaunchConfigurationName='lc', ImageId='ami-12c6146b', InstanceType='t2.micro')
    asg.create_auto_scaling_group(AutoScalingGroupName='g', LaunchConfigurationName='lc', MinSize=2, MaxSize=2,
                                  VPCZoneIdentifier=subnet)
    AwsDeleteAll(regions=[REGION]).run(assume_yes=True)
    assert asg.describe_auto_scaling_groups()['AutoScalingGroups'] == []
    states = {i['State']['Name'] for r in client('ec2').describe_instances()['Reservations'] for i in r['Instances']}
    assert states <= {'terminated'}


def test_vpc_with_nat_gateway_and_crossed_security_groups():
    ec2, vpc, subnet = make_vpc()
    ec2.create_nat_gateway(SubnetId=subnet, AllocationId=ec2.allocate_address(Domain='vpc')['AllocationId'])
    a = ec2.create_security_group(GroupName='a', Description='a', VpcId=vpc)['GroupId']
    b = ec2.create_security_group(GroupName='b', Description='b', VpcId=vpc)['GroupId']
    for group, other in ((a, b), (b, a)):
        ec2.authorize_security_group_ingress(GroupId=group, IpPermissions=[
            {'IpProtocol': 'tcp', 'FromPort': 1, 'ToPort': 2, 'UserIdGroupPairs': [{'GroupId': other}]}])
    gateway = ec2.create_internet_gateway()['InternetGateway']['InternetGatewayId']
    ec2.attach_internet_gateway(InternetGatewayId=gateway, VpcId=vpc)
    table = ec2.create_route_table(VpcId=vpc)['RouteTable']['RouteTableId']
    ec2.associate_route_table(RouteTableId=table, SubnetId=subnet)
    ec2.create_volume(AvailabilityZone='us-east-1a', Size=1)

    AwsDeleteAll(regions=[REGION]).run(assume_yes=True)

    assert ec2.describe_vpcs()['Vpcs'] == []
    assert ec2.describe_addresses()['Addresses'] == []
    assert ec2.describe_volumes()['Volumes'] == []
    assert [g for g in ec2.describe_security_groups()['SecurityGroups'] if g['GroupName'] != 'default'] == []


def test_stopped_and_protected_databases():
    rds = client('rds')
    common = dict(Engine='postgres', DBInstanceClass='db.t3.micro', AllocatedStorage=20,
                  MasterUsername='u', MasterUserPassword='password')
    rds.create_db_instance(DBInstanceIdentifier='stopped', **common)
    rds.stop_db_instance(DBInstanceIdentifier='stopped')
    rds.create_db_instance(DBInstanceIdentifier='protected', DeletionProtection=True, **common)
    rds.create_db_cluster(DBClusterIdentifier='aurora', Engine='aurora-postgresql', DeletionProtection=True,
                          MasterUsername='u', MasterUserPassword='password')
    AwsDeleteAll().delete_rds(REGION)
    assert rds.describe_db_instances()['DBInstances'] == []
    assert rds.describe_db_clusters()['DBClusters'] == []


def test_automated_backup_parameters_are_valid(monkeypatch):
    # moto has no automated backups, so feed one in. A dry run still validates the parameters.
    tool = AwsDeleteAll(dry_run=True)
    calls = record_calls(monkeypatch, tool)
    monkeypatch.setattr(tool, '_list', lambda *args, **kwargs: [
        {'Status': 'active', 'DBInstanceIdentifier': 'a', 'DbiResourceId': 'db-A'},
        {'Status': 'retained', 'DBInstanceIdentifier': 'b', 'DbiResourceId': 'db-B'}])
    tool.delete_db_instance_automated_backups(REGION)
    assert calls == [('DeleteDBInstanceAutomatedBackup', {'DbiResourceId': 'db-B'})]
    assert tool.errors == []


def test_task_definitions_go_ten_at_a_time(monkeypatch):
    ecs = client('ecs')
    for i in range(23):
        ecs.register_task_definition(family=f'f{i}', containerDefinitions=[{'name': 'c', 'image': 'i', 'memory': 128}])
    tool = AwsDeleteAll(dry_run=True)
    calls = record_calls(monkeypatch, tool)
    arns = ecs.list_task_definitions()['taskDefinitionArns']
    monkeypatch.setattr(tool, '_list', lambda *args, **kwargs: arns)
    tool.delete_ecs_tasks(REGION)
    assert [len(p['taskDefinitions']) for name, p in calls if name == 'DeleteTaskDefinitions'] == [10, 10, 3]


def test_ecs_cluster_waits_for_tasks(monkeypatch):
    client('ecs').create_cluster(clusterName='c')
    tool = AwsDeleteAll()
    attempts = []

    def fake(name, params):
        if name == 'DeleteCluster':
            attempts.append(1)
            if len(attempts) < 3:
                raise ClientError({'Error': {'Code': 'ClusterContainsTasksException', 'Message': 'busy'}}, name)

    record_calls(monkeypatch, tool, fake)
    tool.delete_ecs_cluster(REGION)
    assert len(attempts) == 3
    assert tool.errors == []


def test_versioned_bucket():
    s3 = client('s3')
    s3.create_bucket(Bucket='data')
    s3.put_bucket_versioning(Bucket='data', VersioningConfiguration={'Status': 'Enabled'})
    for _ in range(3):
        s3.put_object(Bucket='data', Key='k', Body=b'x')
    s3.delete_object(Bucket='data', Key='k')
    AwsDeleteAll().delete_s3_buckets()
    assert bucket_names() == []


def test_cloud_map_namespace_with_a_service():
    sd = client('servicediscovery')
    sd.create_http_namespace(Name='n')
    namespace = sd.list_namespaces()['Namespaces'][0]['Id']
    sd.create_service(Name='s', NamespaceId=namespace)
    AwsDeleteAll().delete_namespaces(REGION)
    assert sd.list_services()['Services'] == []
    assert sd.list_namespaces()['Namespaces'] == []


def test_cloudformation_stack():
    cf = client('cloudformation')
    template = '{"Resources": {"Q": {"Type": "AWS::SQS::Queue"}}}'
    cf.create_stack(StackName='s', TemplateBody=template)
    AwsDeleteAll().delete_cloudformation_stacks(REGION)
    assert cf.describe_stacks()['Stacks'] == []


def test_protected_cloudformation_stack(monkeypatch):
    # moto cannot turn termination protection off, so check the calls in a dry run.
    client('cloudformation').create_stack(StackName='s', TemplateBody='{"Resources": {"Q": {"Type": "AWS::SQS::Queue"}}}',
                                          EnableTerminationProtection=True)
    tool = AwsDeleteAll(dry_run=True)
    calls = record_calls(monkeypatch, tool)
    tool.delete_cloudformation_stacks(REGION)
    assert [name for name, params in calls] == ['DescribeStacks', 'UpdateTerminationProtection', 'DeleteStack']


def test_global_services_run_once(monkeypatch):
    runs = []
    monkeypatch.setattr(AwsDeleteAll, 'delete_route53_hosted_zones_and_record_sets',
                        lambda self, region_name: runs.append(region_name))
    AwsDeleteAll(skip=[s for s in main.REGIONAL_STEPS]).run(assume_yes=True)
    assert len(runs) == 1


def test_route53_zone_with_records():
    r53 = client('route53')
    zone = r53.create_hosted_zone(Name='example.com', CallerReference='1')['HostedZone']['Id']
    r53.change_resource_record_sets(HostedZoneId=zone, ChangeBatch={'Changes': [{
        'Action': 'CREATE', 'ResourceRecordSet': {'Name': 'a.example.com', 'Type': 'A', 'TTL': 60,
                                                  'ResourceRecords': [{'Value': '1.2.3.4'}]}}]})
    AwsDeleteAll().delete_route53_hosted_zones_and_record_sets()
    assert r53.list_hosted_zones()['HostedZones'] == []


def test_load_balancers():
    ec2, vpc, subnet = make_vpc()
    elb = client('elbv2')
    lb = elb.create_load_balancer(Name='lb', Subnets=[subnet], Type='network')['LoadBalancers'][0]['LoadBalancerArn']
    elb.modify_load_balancer_attributes(LoadBalancerArn=lb, Attributes=[
        {'Key': 'deletion_protection.enabled', 'Value': 'true'}])
    elb.create_target_group(Name='tg', Protocol='TCP', Port=80, VpcId=vpc)
    client('elb').create_load_balancer(LoadBalancerName='old', AvailabilityZones=['us-east-1a'], Listeners=[
        {'Protocol': 'tcp', 'LoadBalancerPort': 80, 'InstancePort': 80}])
    tool = AwsDeleteAll()
    for step in ('delete_load_balancer', 'delete_classic_load_balancers', 'delete_target_groups'):
        getattr(tool, step)(REGION)
    assert elb.describe_load_balancers()['LoadBalancers'] == []
    assert elb.describe_target_groups()['TargetGroups'] == []
    assert client('elb').describe_load_balancers()['LoadBalancerDescriptions'] == []


def test_eks_and_elasticache():
    eks = client('eks')
    eks.create_cluster(name='c', roleArn='arn:aws:iam::123456789012:role/r', resourcesVpcConfig={})
    eks.create_nodegroup(clusterName='c', nodegroupName='n', subnets=['subnet-1'],
                         nodeRole='arn:aws:iam::123456789012:role/r')
    client('elasticache').create_cache_cluster(CacheClusterId='r', Engine='redis', NumCacheNodes=1,
                                               CacheNodeType='cache.t3.micro')
    tool = AwsDeleteAll()
    tool.delete_eks_clusters(REGION)
    tool.delete_elasticache(REGION)
    assert eks.list_clusters()['clusters'] == []
    # moto leaves a deleted cache cluster in this state forever.
    assert client('elasticache').describe_cache_clusters()['CacheClusters'][0]['CacheClusterStatus'] == 'deleting'


# Gaps in moto; anything else is a bug in the tool.
MOTO_GAPS = ('has not been implemented', 'Not yet implemented', "delete_rds_option_groups: failed: 'option_group_name'")


def test_every_step_has_valid_parameters_in_an_empty_account():
    tool = AwsDeleteAll(regions=[REGION])
    for step in main.REGIONAL_STEPS + main.GLOBAL_STEPS:
        tool._run_step(step, REGION)
    assert [e for e in tool.errors if not any(gap in e for gap in MOTO_GAPS)] == []


# --- only what a region has ----------------------------------------------

def run_steps(monkeypatch, tool):
    """Run the tool and return the (region, step) pairs it ran."""
    ran = []
    original = tool._run_step

    def run_step(step, region_name):
        ran.append((region_name, step))
        original(step, region_name)

    monkeypatch.setattr(tool, '_run_step', run_step)
    tool.run(assume_yes=True)
    return ran


def fail_lookups(monkeypatch, tool, error, *operations):
    """Make the lookups with these operations raise error."""
    original = tool._iterate

    def iterate(client, operation, key, **kwargs):
        if operation in operations:
            raise error
        return original(client, operation, key, **kwargs)

    monkeypatch.setattr(tool, '_iterate', iterate)


def test_every_regional_step_has_a_lookup():
    assert set(main.LOOKUPS) == set(main.REGIONAL_STEPS)
    assert set(main.FOLLOW_UPS) <= set(main.REGIONAL_STEPS)


def test_lookups_are_read_only_and_valid(monkeypatch):
    tool = AwsDeleteAll()
    calls = record_calls(monkeypatch, tool)
    failures = []
    for step, lookups in main.LOOKUPS.items():
        for lookup in lookups:
            try:
                list(tool._lookup_items(tool._client(lookup.service, REGION), lookup, set()))
            except (NotImplementedError, ClientError, KeyError) as e:
                failures.append(f"{step}: failed: {e}")
    assert len(calls) >= len(main.LOOKUPS)
    assert [name for name, params in calls if not name.startswith(main.READ_ONLY_PREFIXES)] == []
    assert [f for f in failures if not any(gap in f for gap in MOTO_GAPS)] == []


def test_lookup_keys_exist_in_the_api():
    # A misspelled key would look like an empty region.
    for lookups in main.LOOKUPS.values():
        for lookup in lookups:
            c = client(lookup.service)
            shape = c.meta.service_model.operation_model(c.meta.method_to_api_mapping[lookup.operation]).output_shape
            assert shape.members[lookup.key].type_name == 'list', lookup


def test_only_steps_with_resources_run_in_each_region(monkeypatch):
    client('sqs').create_queue(QueueName='q')
    boto3.client('sns', region_name='eu-west-1').create_topic(Name='t')
    tool = AwsDeleteAll(regions=[REGION, 'eu-west-1'], keep_default_vpc=True)
    # moto cannot answer every lookup, so leave those steps out.
    tool.skip = set(main.REGIONAL_STEPS) - {
        'delete_all_sqs', 'delete_sns_topics', 'delete_vpc', 'delete_subnets', 'delete_internet_gateway',
        'delete_instances', 'delete_cloudformation_stacks', 'delete_log_groups'}
    ran = run_steps(monkeypatch, tool)
    assert sorted(ran) == [
        ('eu-west-1', 'delete_log_groups'), ('eu-west-1', 'delete_sns_topics'),
        ('us-east-1', 'delete_all_sqs'), ('us-east-1', 'delete_log_groups')]
    assert not client('sqs').list_queues().get('QueueUrls')
    assert not boto3.client('sns', region_name='eu-west-1').list_topics()['Topics']


def no_connection(code):
    cause = socket.gaierror(code, 'no such host')
    return EndpointConnectionError(endpoint_url='https://sqs', error=cause)


@pytest.mark.parametrize('error, runs', [
    (ClientError({'Error': {'Code': 'AccessDenied', 'Message': 'no'}}, 'ListQueues'), True),
    (no_connection(socket.EAI_AGAIN), True),
    (no_connection(socket.EAI_NONAME), False),
])
def test_failed_lookup_runs_the_step_unless_the_service_is_not_offered(monkeypatch, error, runs):
    client('sqs').create_queue(QueueName='q')
    tool = AwsDeleteAll(regions=[REGION])
    fail_lookups(monkeypatch, tool, error, 'list_queues')
    assert ('delete_all_sqs' in tool._find_steps(REGION)) == runs


@pytest.mark.parametrize('message, runs', [
    ('Account 123456789012 is not subscribed for QuickSight', False),
    ('This operation needs the Enterprise edition', True),
])
def test_quicksight_without_a_subscription_is_nothing_to_delete(monkeypatch, capsys, message, runs):
    step = 'delete_quicksight_dashboards_and_analyses'
    tool = AwsDeleteAll(regions=[REGION])
    error = ClientError({'Error': {'Code': 'UnsupportedUserEditionException', 'Message': message}}, 'ListDashboards')
    fail_lookups(monkeypatch, tool, error, 'list_dashboards')
    assert (step in tool._find_steps(REGION)) == runs
    assert (f'{step}: lookup failed' in capsys.readouterr().out) == runs


def not_enabled(code='SubscriptionRequiredException'):
    message = 'The AWS Access Key Id needs a subscription for the service'
    return ClientError({'Error': {'Code': code, 'Message': message}}, 'Lookup')


@pytest.mark.parametrize('code', ['SubscriptionRequiredException', 'OptInRequired'])
def test_service_that_is_not_enabled_is_reported_but_is_no_error(monkeypatch, capsys, code):
    client('sqs').create_queue(QueueName='q')
    tool = AwsDeleteAll(regions=[REGION])
    # Log groups are also a follow-up of every other step.
    tool.skip = set(main.REGIONAL_STEPS) - {'delete_all_kinesis_data_streams', 'delete_all_sqs', 'delete_log_groups'}
    fail_lookups(monkeypatch, tool, not_enabled(code), 'list_streams', 'describe_log_groups')
    assert tool.run(assume_yes=True)
    assert 'Not enabled for this account, could not be checked: kinesis, logs' in capsys.readouterr().out
    assert not client('sqs').list_queues().get('QueueUrls')


def test_other_lookups_of_a_step_still_count_when_one_service_is_not_enabled(monkeypatch):
    tool = AwsDeleteAll(regions=[REGION])
    tool.skip = set(main.REGIONAL_STEPS) - {'delete_load_balancer'}
    original = tool._lookup_items

    def lookup_items(c, lookup, kept_vpcs):
        if lookup.service == 'elbv2':
            raise not_enabled()
        if lookup.operation == 'describe_vpc_endpoint_service_configurations':
            return iter([True])
        return original(c, lookup, kept_vpcs)

    monkeypatch.setattr(tool, '_lookup_items', lookup_items)
    assert tool._find_steps(REGION) == ['delete_load_balancer']


def test_defaults_do_not_count(monkeypatch):
    tool = AwsDeleteAll(regions=[REGION], keep_default_vpc=True)
    steps = tool._find_steps(REGION)
    for step in ('delete_vpc', 'delete_subnets', 'delete_internet_gateway', 'delete_route_tables', 'delete_sg',
                 'delete_eventbridge_rules'):
        assert step not in steps
    assert 'delete_vpc' in AwsDeleteAll(regions=[REGION])._find_steps(REGION)


def test_rule_on_a_custom_event_bus_is_found():
    events = client('events')
    events.create_event_bus(Name='custom')
    events.put_rule(Name='r', EventBusName='custom', EventPattern='{"source": ["x"]}')
    AwsDeleteAll(regions=[REGION]).run(assume_yes=True)
    assert events.list_rules(EventBusName='custom')['Rules'] == []


def test_attached_volume_is_found_before_it_is_free():
    ec2 = client('ec2')
    instance = ec2.run_instances(ImageId='ami-12c6146b', MinCount=1, MaxCount=1)['Instances'][0]['InstanceId']
    volume = ec2.create_volume(AvailabilityZone='us-east-1a', Size=1)['VolumeId']
    ec2.attach_volume(VolumeId=volume, InstanceId=instance, Device='/dev/sdf')
    assert 'delete_volumes' in AwsDeleteAll(regions=[REGION])._find_steps(REGION)


def test_follow_up_steps():
    client('cloudformation').create_stack(StackName='s', TemplateBody='{"Resources": {"Q": {"Type": "AWS::SQS::Queue"}}}')
    tool = AwsDeleteAll(regions=[REGION])
    assert {'delete_db_cluster_snapshots', 'delete_log_groups'} <= set(tool._find_steps(REGION))
    tool.skip = {'delete_log_groups'}
    assert 'delete_log_groups' not in tool._find_steps(REGION)


# --- credentials in CloudShell -------------------------------------------

class CredentialEndpoint:
    """A local credential endpoint. statuses are answered first, then always 200."""

    def __init__(self, seconds_left, statuses=()):
        self.requests = 0
        self.statuses = list(statuses)
        self.seconds_left = seconds_left
        endpoint = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                endpoint.requests += 1
                status = endpoint.statuses.pop(0) if endpoint.statuses else 200
                expires = datetime.now(timezone.utc) + timedelta(seconds=endpoint.seconds_left)
                body = json.dumps({
                    'AccessKeyId': f'key{endpoint.requests}', 'SecretAccessKey': 's', 'Token': 't',
                    'Expiration': expires.strftime('%Y-%m-%dT%H:%M:%SZ')}).encode() if status == 200 else b''
                self.send_response(status)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_port}/creds'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def endpoint():
    started = []

    def start(*args, **kwargs):
        started.append(CredentialEndpoint(*args, **kwargs))
        return started[-1]

    yield start
    for e in started:
        e.server.shutdown()
        e.server.server_close()


def test_all_regions_share_one_credential_request(monkeypatch, endpoint):
    # 5 minutes left: botocore alone would ask for new credentials before every single request.
    e = endpoint(seconds_left=300)
    # mock_aws sets keys in the environment, which would win over the endpoint.
    for name in ('AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'AWS_SESSION_TOKEN'):
        monkeypatch.delenv(name)
    monkeypatch.setenv('AWS_CONTAINER_CREDENTIALS_FULL_URI', e.url)
    tool = AwsDeleteAll()
    keys = []

    def work(region):
        for _ in range(5):
            tool._client('sqs', region).list_queues()
            keys.append(tool._session().get_credentials().get_frozen_credentials().access_key)

    tool._in_threads([f'eu-west-{i % 3 + 1}' for i in range(17)], work)
    assert keys == ['key1'] * 85
    assert e.requests == 1


def test_credentials_are_refreshed_during_a_long_run(endpoint):
    e = endpoint(seconds_left=300)
    fetcher = main.SharedContainerFetcher()
    assert fetcher.retrieve_full_uri(e.url)['AccessKeyId'] == 'key1'
    fetcher._asked_at -= fetcher.REUSE_SECONDS
    assert fetcher.retrieve_full_uri(e.url)['AccessKeyId'] == 'key2'
    # Credentials about to expire are replaced at once.
    fetcher._credentials['Expiration'] = '2020-01-01T00:00:00Z'
    assert fetcher.retrieve_full_uri(e.url)['AccessKeyId'] == 'key3'


def test_busy_credential_endpoint_is_tried_again(endpoint):
    e = endpoint(seconds_left=300, statuses=[429] * 7)
    assert main.SharedContainerFetcher().retrieve_full_uri(e.url)['AccessKeyId'] == 'key8'


def test_valid_credentials_are_kept_when_a_refresh_fails(endpoint):
    e = endpoint(seconds_left=300)
    fetcher = main.SharedContainerFetcher()
    fetcher.retrieve_full_uri(e.url)
    e.statuses = [429] * 100
    fetcher._asked_at -= fetcher.REUSE_SECONDS
    assert fetcher.retrieve_full_uri(e.url)['AccessKeyId'] == 'key1'


def test_dead_credential_endpoint_fails_without_endless_retries(endpoint):
    e = endpoint(seconds_left=300, statuses=[429] * 100)
    fetcher = main.SharedContainerFetcher()
    for _ in range(2):
        with pytest.raises(MetadataRetrievalError):
            fetcher.retrieve_full_uri(e.url)
    assert e.requests == 15


# --- messages -------------------------------------------------------------

LINE = re.compile(r'\d\d:\d\d:\d\d \| (DEBUG|INFO|SUCCESS|WARNING|ERROR) +\| (global|[a-z]+-[a-z]+-\d) +\| (\[DRY RUN\] )?\S')


@pytest.mark.parametrize('dry_run', [True, False])
def test_every_line_has_the_same_format(capsys, dry_run):
    client('s3').create_bucket(Bucket='data')
    client('sqs').create_queue(QueueName='q')
    client('sns').create_topic(Name='t')
    AwsDeleteAll(regions=[REGION], include_global=True, dry_run=dry_run).run(assume_yes=True)
    lines = capsys.readouterr().out.splitlines()
    assert [line for line in lines if not LINE.match(line)] == []
    done = 'would be deleted' if dry_run else 'delete requested'
    assert any(re.search(rf'us-east-1 +\| .*SNS topic arn:.*: {done}$', line) for line in lines)
    assert any(re.search(rf'global +\| .*S3 bucket data: {done}$', line) for line in lines)


def test_errors_name_their_region(monkeypatch):
    client('sns').create_topic(Name='t')
    tool = AwsDeleteAll(regions=[REGION])

    def fake(name, params):
        if name == 'DeleteTopic':
            raise ClientError({'Error': {'Code': 'AccessDenied', 'Message': 'no'}}, name)

    record_calls(monkeypatch, tool, fake)
    tool._run_step('delete_sns_topics', REGION)
    assert len(tool.errors) == 1
    assert tool.errors[0].startswith('us-east-1 | SNS topic arn:')


def test_messages_do_not_repeat_the_region():
    source = inspect.getsource(main)
    assert not re.search(r'logger\.\w+\(\s*f?"[^"]*\{region_name\}', source)


def test_protected_tables_secrets_and_user_pools():
    client('dynamodb').create_table(TableName='t', BillingMode='PAY_PER_REQUEST', DeletionProtectionEnabled=True,
                                    KeySchema=[{'AttributeName': 'id', 'KeyType': 'HASH'}],
                                    AttributeDefinitions=[{'AttributeName': 'id', 'AttributeType': 'S'}])
    client('secretsmanager').create_secret(Name='plain', SecretString='x')
    client('secretsmanager').create_secret(Name='copied', SecretString='x', AddReplicaRegions=[{'Region': 'eu-west-1'}])
    client('cognito-idp').create_user_pool(PoolName='p', DeletionProtection='ACTIVE')
    tool = AwsDeleteAll()
    for step in ('delete_dynamodb_tables', 'delete_all_secrets', 'delete_cognito_user_pools'):
        tool._run_step(step, REGION)
    assert tool.errors == []
    assert client('dynamodb').list_tables()['TableNames'] == []
    assert client('secretsmanager').list_secrets()['SecretList'] == []
    assert client('cognito-idp').list_user_pools(MaxResults=60)['UserPools'] == []


def test_rest_api_config_recorder_and_distribution():
    client('apigateway').create_rest_api(name='api')
    config = client('config')
    config.put_configuration_recorder(ConfigurationRecorder={'name': 'r', 'roleARN': 'arn:aws:iam::123456789012:role/r'})
    config.put_delivery_channel(DeliveryChannel={'name': 'c', 's3BucketName': 'b'})
    config.start_configuration_recorder(ConfigurationRecorderName='r')
    client('cloudfront').create_distribution(DistributionConfig={
        'CallerReference': '1', 'Comment': '', 'Enabled': True,
        'Origins': {'Quantity': 1, 'Items': [{'Id': 'o', 'DomainName': 'b.s3.amazonaws.com',
                                              'S3OriginConfig': {'OriginAccessIdentity': ''}}]},
        'DefaultCacheBehavior': {'TargetOriginId': 'o', 'ViewerProtocolPolicy': 'allow-all', 'MinTTL': 0,
                                 'ForwardedValues': {'QueryString': False, 'Cookies': {'Forward': 'none'}}}})
    tool = AwsDeleteAll()
    for step in ('delete_rest_apis', 'delete_config_recorders_and_delivery_channels',
                 'delete_cloudfront_distributions'):
        tool._run_step(step, REGION)
    assert tool.errors == []
    assert client('apigateway').get_rest_apis()['items'] == []
    assert config.describe_configuration_recorders()['ConfigurationRecorders'] == []
    assert config.describe_delivery_channels()['DeliveryChannels'] == []
    assert not client('cloudfront').list_distributions()['DistributionList'].get('Items')
