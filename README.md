# explorers-infra

AWS CDK infrastructure for the Explorer apps, the Sage web apps built in
[sage-monorepo](https://github.com/Sage-Bionetworks/sage-monorepo). This repo deploys each explorer
environment to AWS ECS from its own config file in [config/](./config/). It's for the developers
who release those apps.

Explorers deployed from this repo:

- **xQTL Explorer**: [config/qtl/](./config/qtl/), [dev site](https://dev.xqtlexplorer.adknowledgeportal.org/)

## Quick start

Open the repo in its dev container, create a `.env` file with `GITHUB_TOKEN`, `EXPLORER` and
`ENV`, then synthesize the stacks:

```console
env $(cat .env | xargs) uv run cdk synth
```

See [Development](./docs/development.md) for the token and the rest of the setup.

# Configuration

The `EXPLORER` and `ENV` environment variables tell the CDK which explorer environment to
synthesize or deploy. Its settings come from two files:

- `config/<explorer>/base.yaml`: settings every environment of that explorer shares
- `config/<explorer>/<env>.yaml`: settings for one environment (`dev`, `stage` or `prod`),
  merged over `base.yaml`

[config/qtl/dev.yaml](./config/qtl/dev.yaml) is a complete example, with a comment on every key.

| Key                   | Meaning                                                              |
| --------------------- | -------------------------------------------------------------------- |
| `AWS_ROLE_ARN`        | OIDC role the deploy workflow assumes in the environment's account. Before changing it, make sure no Deploy run for that environment is waiting |
| `VPC_CIDR`            | CIDR block of the environment's VPC                                  |
| `FQDN`                | Domain the app is served at                                          |
| `CERTIFICATE_ID`      | ID of the ACM certificate for `FQDN`                                 |
| `TAGS`                | Tags applied to every AWS resource: `CostCenter` in `base.yaml`, `Environment` per environment |
| `AUTO_SCALE_CAPACITY` | `MIN` and `MAX` number of tasks per ECS service                      |
| `GTM_CONTAINER_ID`    | Google Tag Manager container ID; empty turns Google Tag Manager off  |
| `APP_VERSION`         | Image tag of the app, API, apex and data images: `edge` or a release candidate such as `4.0.0-rc3` |

Missing or unknown keys and wrong types stop the synth with an error naming the file and key.

For example, synthesis with the QTL `prod` settings:

```console
GITHUB_TOKEN=<token> EXPLORER=qtl ENV=prod uv run cdk synth
```

> [!NOTE]
> The `VPC_CIDR` must be a unique value within the Sage AWS organization. See the IT
> [wiki](https://sagebionetworks.jira.com/wiki/spaces/IT/pages/2850586648/Setup+AWS+VPC)
> for information on how to obtain a unique CIDR

## Adding an explorer or environment

1. Add `config/<explorer>/base.yaml` and `config/<explorer>/<env>.yaml`. Before the first
   deploy, the environment needs a unique `VPC_CIDR` (see the note above), an ACM certificate
   for `CERTIFICATE_ID` (see [AWS setup](./docs/aws-setup.md)) and the OIDC role in
   `AWS_ROLE_ARN`, which Sage IT creates in that AWS account.
2. Create the `<explorer>-<env>` GitHub environment, limited to the `main` branch.
3. If it's the first environment in its AWS account, create the `explorers-synapse-auth-token`
   secret (see [Secrets](./docs/aws-setup.md#secrets)).
4. Add `<explorer>/<env>` to `DEPLOYABLE_TARGETS` in [tools/deploy_plan.py](./tools/deploy_plan.py),
   and `<explorer>` and `<env>` to the Explorer and Environment options in
   [deploy.yaml](./.github/workflows/deploy.yaml); a unit test checks they match. Until then,
   neither merges nor the Deploy form deploy it. The merge that adds it doesn't deploy
   it either, because `tools/` isn't CDK code, so run Deploy once afterwards.

# How deploys work

Every explorer environment deploys from `main` with GitHub Actions:

- A PR to `main` runs the checks: dependency audit, unit tests and `cdk synth`.
- Merging to `main` runs the [deploy workflow](./.github/workflows/deploy.yaml). Its first job,
  **Check what to deploy**, deploys each deployable target whose own config (`config/<explorer>/base.yaml` or
  `config/<explorer>/<env>.yaml`) or CDK code (`app.py`, `cdk.json`, `pyproject.toml`, `uv.lock`
  or `src/`) changed, and the run summary says why each target deploys or why nothing does.
- **Actions → Deploy → Run workflow** on `main` opens the Deploy form: choose the explorer and
  environment, then tick **Deploy the app and API** (e.g. to pick up new `edge` images), **Load the
  data release**, or both. A run from any other branch stops before it deploys anything. Anyone
  with write access to this repo can run it.
- Each target deploys in its own job, with the role in its `AWS_ROLE_ARN`, through the
  `<explorer>-<env>` GitHub environment (e.g. `qtl-dev`). A failed deploy doesn't stop the
  other targets, and isn't retried by the next merge, because the plan compares each merge only
  with the one before it. To retry, use **Re-run failed jobs**, which reruns only the failed job,
  or run Deploy again.
- One run per environment at a time: another run for the same environment waits until this one,
  app and data, has finished.
- A deploy always applies the latest `main`, not the commit that started its run, so a slower,
  older run can't roll back a newer deploy.
- Merges never load data. A data load runs only when **Load the data release** is ticked, after
  the app deploy if both are ticked. See [Data release](./docs/releasing.md#data-release).
- The deployable targets are listed in `DEPLOYABLE_TARGETS` in
  [tools/deploy_plan.py](./tools/deploy_plan.py). Today that's `qtl/dev`.

> [!NOTE]
> A deploy flow diagram is coming soon.

See [Releasing](./docs/releasing.md) for the release steps.

# Documentation

- [Development](./docs/development.md): dev container, local development and tests
- [AWS setup](./docs/aws-setup.md): bootstrap, AWS CLI login, certificates, secrets, DNS,
  debugging and manual deploys
- [Releasing](./docs/releasing.md): dev, staging, production and hotfix deployments
