![PyPI - Downloads](https://img.shields.io/pypi/dw/aws-delete-all)
[![PyPI version](https://img.shields.io/pypi/v/aws-delete-all)](https://pypi.org/project/aws-delete-all/)
![GitHub License](https://img.shields.io/github/license/sinanartun/aws_delete_all)
![GitHub commit activity](https://img.shields.io/github/commit-activity/m/sinanartun/aws_delete_all)
![Github Created At](https://img.shields.io/github/created-at/sinanartun/aws_delete_all)
![GitHub last commit](https://img.shields.io/github/last-commit/sinanartun/aws_delete_all)




# AWS Delete All  Script

## Introduction
This script is designed to clean up various resources within specific AWS regions in parallel using Python threading. This script uses `boto3`, the AWS SDK for Python, and checks the version of `boto3` currently installed on your system against the latest available version.

The script creates a thread for each AWS region and works on all regions concurrently. In each region it first looks up which services have resources there, and then only runs the delete steps for those. If a lookup fails, for example because of a missing permission, the step runs anyway so that nothing is left behind unnoticed. Services that AWS refuses because the account is not signed up for them are skipped and listed as `Not enabled for this account, could not be checked`; they do not count as errors.

![Demo GIF](https://i.imgur.com/UHYNru5.gif)

## How to Use in AWS CloudShell
AWS CloudShell is a browser-based shell that you can use to manage your AWS resources. Here's how you can use this script in AWS CloudShell:

1- Open AWS CloudShell from the AWS Management Console.
```bash
pip install aws-delete-all
```
2- See what would be deleted. This changes nothing.
```bash
aws-delete-all --dry-run
```
3- Delete. It shows the account and regions, then asks y/n.
```bash
aws-delete-all
```

CloudShell closes after 20-30 minutes without keyboard or mouse input, even while the script is running.
Press a key now and then. If it closes, run the script again and it carries on with what is left.
For large accounts, run it from your own computer or an EC2 instance.

## AWS CLI Setup
Before you can use `boto3`, you need to set up authentication credentials for your AWS account using the AWS CLI. 

You can install AWS CLI using pip:

```bash
pip install awscli
```
```bash
aws configure
```

**`AWS Access Key ID`** and `AWS Secret Access Key`: You can find these on your AWS account. If you don't have one, you can generate it from the AWS Management Console.

`Default region name`: The region to which AWS CLI directs its requests. You can set any region you want. For example, us-west-2.

**`Default output format`**: The output format for AWS CLI. You can set json.


## Dependencies
```bash
pip install boto3 loguru
```



## Usage
To use this script, simply run it.

```bash
python main.py --dry-run
python main.py
```

| Option | What it does |
| --- | --- |
| `--dry-run` | Show what would be deleted, change nothing |
| `--yes` | Do not ask for confirmation (needed when there is no terminal) |
| `--profile NAME` | Use this AWS CLI profile |
| `--region REGION` | Only this region (repeatable) |
| `--exclude-region REGION` | Leave this region alone (repeatable) |
| `--include-global` | With the two options above, still delete S3, CloudFront and Route 53 of the whole account |
| `--skip STEP` | Skip a step (repeatable) |
| `--list-steps` | Print the step names |
| `--keep-default-vpc` | Keep the default VPC of each region |

With `--region` or `--exclude-region`, S3, CloudFront and Route 53 are left alone unless `--include-global` is given.

The exit code is 0 when everything went well, 1 when something could not be deleted or the run was cancelled, and 2 when the script could not start.




WARNING: Be very cautious when using this script as it deletes resources. It also turns off deletion protection
(EC2, RDS, DynamoDB, Cognito, load balancers, EKS, CloudFormation) and deletes the default VPCs.


Resources Deleted
This script deletes the following AWS resources in every AWS region (see `--list-steps` for the exact steps):

- **Amazon EC2**: instances, Auto Scaling groups, unattached EBS volumes, AMIs and their snapshots, launch templates, key pairs, Elastic IPs
- **Amazon VPC**: VPCs, subnets, route tables, NAT and internet gateways, endpoints and endpoint services, peering connections, network interfaces, security groups
- **Elastic Load Balancing**: load balancers (all types), target groups
- **Amazon ECS, ECR and EKS**: clusters, services, tasks, task definitions, node groups, Fargate profiles, repositories
- **AWS Lambda**: functions, all layer versions
- **Amazon RDS and Aurora**: instances, clusters, proxies, cluster snapshots, retained automated backups, subnet, option and parameter groups
- **Amazon Redshift**: clusters, subnet groups, serverless workgroups and namespaces
- **Amazon ElastiCache**: clusters, replication groups, serverless caches
- **Amazon DynamoDB**: tables, backups
- **Amazon EFS**: file systems
- **Amazon Kinesis**: data streams, Firehose streams
- **Amazon EMR, Glue, Athena, QuickSight**: clusters, jobs, workflows, crawlers, saved queries, dashboards, analyses, datasets
- **Amazon SageMaker**: notebook instances
- **Amazon SQS** ([furkanbilgin](https://github.com/furkanbilgin)), **SNS**, **EventBridge**, **Step Functions**
- **Amazon API Gateway**, **Amazon Cognito**, **AWS Cloud Map**, **AWS Secrets Manager**
- **AWS CloudFormation**, **Elastic Beanstalk**, **CodeBuild**, **CodeCommit**, **CodeDeploy**, **CodePipeline**
- **Amazon CloudWatch**: alarms, dashboards, log groups
- **AWS Config**: recorders, delivery channels

Once per account:

- **Amazon S3**: buckets with all object versions
- **Amazon CloudFront**: distributions
- **Amazon Route 53**: hosted zones

Not deleted: IAM roles (disabled), EBS snapshots that do not belong to an AMI, and manual snapshots of RDS instances.

## Tests
The tests use [moto](https://github.com/getmoto/moto), a local AWS simulator, and never talk to AWS.

```bash
pip install . "moto[all]" pytest
python -m pytest
```

License
This project is licensed under the MIT License. See the LICENSE file for details.