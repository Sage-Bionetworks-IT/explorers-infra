# AWS setup

# Prerequisites

AWS CDK projects require some bootstrapping before synthesis or deployment.
Please review the [bootstapping documentation](https://docs.aws.amazon.com/cdk/v2/guide/getting_started.html#getting_started_bootstrap)
before development.

> [!Note]
> Sage IT deploys this CDK bootstrap upon creation of every AWS account in our AWS Organization.

## Certificates

Certificates to set up HTTPS connections should be created manually in AWS certificate manager.
This is not automated due to AWS requiring manual verification of the domain ownership.
Once created, copy the ID after `certificate/` in its ARN into `CERTIFICATE_ID` in
`config/<explorer>/<env>.yaml`.

![ACM certificate](./acm-certificate.png)

## Secrets

Secrets can be manually created in the
[AWS Secrets Manager](https://docs.aws.amazon.com/secretsmanager/latest/userguide/create_secret.html).
When naming your secret make sure that the secret does not end in a pattern that matches
`-??????`, this will cause issues with how AWS CDK looks up secrets.

Containers get secrets through `container_secrets` on their `ServiceProps` in [app.py](../app.py).
`app.py` is shared by every explorer, so a secret added there must exist for every explorer
environment that deploys. Name it after the environment, e.g. `<explorer>-<env>-<name>`,
unless every environment in the account shares it. Today there are two: the DocumentDB master
password, which CDK creates, and the data load's Synapse token, which you create by hand, once per
AWS account (below).

![Secrets Manager secret](./secrets-manager-secret.png)

> [!NOTE]
> Retrieving secrets requires access to the AWS Secrets Manager

Before the first data load in an AWS account, create a secret named
`explorers-synapse-auth-token` holding the Synapse personal access token the data load downloads
with, as plain text. Every explorer environment in the account reads it by that name, because they
all download with the same Synapse account; without it, the data load task fails to start.

## DNS

A DNS CNAME must be created in org-formation after the initial
deployment of the application to make the application available at the desired
URL. The CDK application exports the DNS name of the Application Load Balancer
to be consumed in org-formation. [An example PR setting up a CNAME](https://github.com/Sage-Bionetworks-IT/organizations-infra/pull/1299).

Login to the AWS cloudformation console and navigate to the deployed stack
`<explorer>-<env>-load-balancer`, e.g. `qtl-dev-load-balancer`,
and click on the `Outputs` tab. On the row whose key is `LoadBalancerDNS` look for the
value in the `Export Name` column, e.g., `qtl-dev-load-balancer-dns`.
![Cloudformation Load Balancer](./cloudformation-load-balancer.png)

Now use the name in the `TargetHostName` definition, for example:

```
TargetHostName: !CopyValue [!Sub 'qtl-dev-load-balancer-dns', !Ref DnTDevAccount]
```

(You would also replace `DnTDevAccount` with the name of the account in which the application is deployed.)

> [!NOTE]
> Setting up the DNS cname should be done at the very end of this infra setup

## Debugging

Generally CDK deployments will create cloudformation events during a CDK deploy.
The events can be viewed in the AWS console under the cloudformation service page.
Viewing those events will help with errors during a deployment. Below are cases
where it might be difficult to debug due to misleading or insufficient error
messages from AWS

### Missing Secrets

Each new environment (dev/staging/prod/etc..) may require adding secrets. If a
secret is not created for the environment you may get an error with the following
stack trace..

```
Resource handler returned message: "Error occurred during operation 'ECS Deployment Circuit Breaker was triggered'." (RequestToken: d180e115-ba94-d8a2-acf9-abe17a3aaed9, HandlerErrorCode: GeneralServiceException)
    new BaseService (/private/var/folders/qr/ztb40vmn2pncyh8jpsgfnrt40000gp/T/jsii-kernel-4PEWmj/node_modules/aws-cdk-lib/aws-ecs/lib/base/base-service.js:1:3583)
    \_ new FargateService (/private/var/folders/qr/ztb40vmn2pncyh8jpsgfnrt40000gp/T/jsii-kernel-4PEWmj/node_modules/aws-cdk-lib/aws-ecs/lib/fargate/fargate-service.js:1:967)
    \_ new ApplicationLoadBalancedFargateService (/private/var/folders/qr/ztb40vmn2pncyh8jpsgfnrt40000gp/T/jsii-kernel-4PEWmj/node_modules/aws-cdk-lib/aws-ecs-patterns/lib/fargate/application-load-balanced-fargate-service.js:1:2300)
    \_ Kernel._create (/private/var/folders/qr/ztb40vmn2pncyh8jpsgfnrt40000gp/T/tmpqkmckdm2/lib/program.js:9964:29)
    \_ Kernel.create (/private/var/folders/qr/ztb40vmn2pncyh8jpsgfnrt40000gp/T/tmpqkmckdm2/lib/program.js:9693:29)
    \_ KernelHost.processRequest (/private/var/folders/qr/ztb40vmn2pncyh8jpsgfnrt40000gp/T/tmpqkmckdm2/lib/program.js:11544:36)
    \_ KernelHost.run (/private/var/folders/qr/ztb40vmn2pncyh8jpsgfnrt40000gp/T/tmpqkmckdm2/lib/program.js:11504:22)
    \_ Immediate._onImmediate (/private/var/folders/qr/ztb40vmn2pncyh8jpsgfnrt40000gp/T/tmpqkmckdm2/lib/program.js:11505:46)
    \_ processImmediate (node:internal/timers:464:21)
```

# Deployment

## Bootstrap

There are a few items that need to be manually bootstrapped before deploying the application.

- Add any secrets the environment needs to the AWS Secrets Manager (see [Secrets](#secrets)).
- Create an [ACM certificate for the application](#certificates) using the AWS Certificates Manager.
- Add the config file, GitHub environment and deployable target as described in
  [Adding an explorer or environment](../README.md#adding-an-explorer-or-environment).
- Check that the `<explorer>-app`, `<explorer>-api` and `<explorer>-apex` images exist in GHCR
  (`ghcr.io/sage-bionetworks/<explorer>-app` and so on), and `<explorer>-data` before the first
  data load. `app.py` derives the image names from the
  explorer name and the tag from `APP_VERSION`, so don't edit image references or `ServiceProps` in
  `app.py` for one explorer: that changes every explorer.

## Deploy

Deploys run from `main` through the deploy workflow; see
[How deploys work](../README.md#how-deploys-work). Don't run `cdk deploy` from a laptop: the next
deploy from `main` would overwrite it, and nothing would record what was deployed.

## Login with the AWS CLI

The commands below need an AWS CLI session in the environment's account, with your own SSO profile:

```console
aws sso login --profile <profile>
```

## Force new deployment

```console
AWS_PROFILE=<profile> AWS_DEFAULT_REGION=us-east-1 aws ecs update-service \
  --cluster <cluster-name> \
  --service <service-name> \
  --force-new-deployment
```

The cluster and services are in the `<explorer>-<env>-ecs` and `<explorer>-<env>-app`, `-api` and
`-apex` stacks.

# Execute a command from a container running on ECS

Once a container has been deployed successfully it is accessible for debugging using the
[ECS execute-command](https://docs.aws.amazon.com/cli/latest/reference/ecs/execute-command.html)

Example to get an interactive shell run into a container:

```console
AWS_PROFILE=<profile> AWS_DEFAULT_REGION=us-east-1 aws ecs execute-command \
  --cluster <cluster-name> \
  --task <task-id> \
  --container <explorer>-api \
  --command "/bin/sh" --interactive
```
