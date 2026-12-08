"""Work out which explorer environments a push to main deploys, and why.

Usage (in CI):
    python -m tools.deploy_plan --base <sha before the push> --head <sha after it>
    python -m tools.deploy_plan --head <sha> --ref <git ref> --target qtl/dev \
        --app true --data false   # manual run from the Deploy form

Writes `matrix` (JSON list of targets) and `has_targets` to $GITHUB_OUTPUT and a
short explanation to $GITHUB_STEP_SUMMARY. Without those variables, prints the
plan as JSON.
"""

import argparse
import json
import logging
import os
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

import yaml

from src.config_loader import (
    CONFIG_DIR_NAME,
    ConfigError,
    base_config_path,
    config_path,
    merge_config,
    parse_config,
)

logging.basicConfig(level=logging.INFO, format="%(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

DEPLOYABLE_TARGETS: tuple[str, ...] = ("qtl/dev",)
CDK_CODE_FILES: tuple[str, ...] = ("app.py", "cdk.json", "pyproject.toml", "uv.lock")
CDK_CODE_DIRS: tuple[str, ...] = ("src/",)
NULL_SHA = "0" * 40
NO_BASE_REASON = "because there's no earlier commit to compare with"
MANUAL_RUN_REASON = "as asked on the Deploy form"
# The Deploy form's checkbox labels, quoted in messages so people find the right box.
APP_LABEL = "Deploy the app and API"
DATA_LABEL = "Load the data release"
APP_ACTION = "deploying the app and API"
DATA_ACTION = "loading the data release"
MAIN_REF = "refs/heads/main"
MAIN_ONLY_MESSAGE = (
    "Can't deploy from this branch. Deploys run from main only, so each environment "
    "matches reviewed code. Run it again and choose main under 'Use workflow from'."
)
NOTHING_SELECTED_MESSAGE = (
    f"Nothing to deploy. Tick '{APP_LABEL}', '{DATA_LABEL}', "
    "or both, then run it again."
)
NOTHING_CHANGED_MESSAGE = (
    "Nothing to deploy. This merge didn't change any explorer's config or CDK code."
)
# Config paths as git sees them, relative to the repo root.
REPO_CONFIG_DIR = Path(CONFIG_DIR_NAME)


class GitError(RuntimeError):
    """Raised when a git command the plan needs fails."""


class RequestError(ValueError):
    """Raised when a manual run asks for something the plan can't do."""


@dataclass(frozen=True)
class TargetPlan:
    target: str
    explorer: str
    environment: str
    aws_role_arn: str
    app: bool
    data: bool
    reason: str


def display_target(target: str) -> str:
    """`qtl/dev` as people read it: `qtl dev`."""
    return target.replace("/", " ")


def not_set_up_message(target: str) -> str:
    choices = ", ".join(display_target(choice) for choice in DEPLOYABLE_TARGETS)
    return f"{display_target(target)} isn't set up yet. You can deploy to: {choices}."


def target_config_path(target: str) -> str:
    explorer, environment = target.split("/")
    return config_path(explorer, environment, REPO_CONFIG_DIR).as_posix()


def target_base_config_path(target: str) -> str:
    explorer, _ = target.split("/")
    return base_config_path(explorer, REPO_CONFIG_DIR).as_posix()


def is_cdk_code(path: str) -> bool:
    return path in CDK_CODE_FILES or path.startswith(CDK_CODE_DIRS)


def plan_deploys(
    changed_files: list[str],
    old_configs: dict[str, dict | None],
    new_configs: dict[str, dict | None],
    deploy_all_reason: str | None = None,
) -> list[TargetPlan]:
    """Decide what each deployable target needs.

    With `deploy_all_reason`, every deployable target gets an app deploy for that
    reason, whatever changed.
    """
    cdk_changes = sorted(path for path in changed_files if is_cdk_code(path))
    plans = []
    for target in DEPLOYABLE_TARGETS:
        explorer, environment = target.split("/")
        if new_configs.get(target) is None:
            logger.warning(
                "Skipping %s: it's set up, but %s is missing.",
                display_target(target),
                target_config_path(target),
            )
            continue
        if deploy_all_reason:
            reason = deploy_all_reason
        elif cdk_changes:
            reason = f"because {', '.join(cdk_changes)} changed"
        elif old_configs.get(target) != new_configs[target]:
            config_files = [target_base_config_path(target), target_config_path(target)]
            changed = [path for path in config_files if path in changed_files]
            reason = f"because {', '.join(changed) or 'its config'} changed"
        else:
            continue
        # Only the head config is checked: the base one may predate a key rename.
        config = parse_config(
            new_configs[target], explorer, environment, target_config_path(target)
        )
        plans.append(
            TargetPlan(
                target=target,
                explorer=explorer,
                environment=environment,
                aws_role_arn=config.aws_role_arn,
                app=True,
                data=False,
                reason=reason,
            )
        )
    return plans


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=False
    )


def commit_exists(sha: str | None, cwd: Path) -> bool:
    if not sha or sha == NULL_SHA:
        return False
    return _git(["cat-file", "-e", f"{sha}^{{commit}}"], cwd).returncode == 0


def changed_files_between(base: str, head: str, cwd: Path) -> list[str]:
    result = _git(["diff", "--name-only", base, head], cwd)
    if result.returncode != 0:
        raise GitError(
            f"Can't tell what this merge changed. git diff {base} {head} failed: "
            f"{result.stderr.strip()}. Run Deploy by hand to deploy the targets you need."
        )
    return [line for line in result.stdout.splitlines() if line]


def read_yaml_at(commit: str, path: str, cwd: Path) -> object | None:
    result = _git(["show", f"{commit}:{path}"], cwd)
    if result.returncode != 0:
        return None
    try:
        return yaml.safe_load(result.stdout)
    except yaml.YAMLError as error:
        raise ConfigError(
            f"Can't read {path} at {commit}. It isn't valid YAML ({error}). "
            "Fix the file on main, then run Deploy again."
        ) from error


def read_config_at(commit: str, target: str, cwd: Path) -> dict | None:
    """Return the target's base.yaml merged with its <env>.yaml, as of `commit`."""
    config = read_yaml_at(commit, target_config_path(target), cwd)
    if config is None:
        return None
    base = read_yaml_at(commit, target_base_config_path(target), cwd) or {}
    return merge_config(base, config, f"{target_config_path(target)} at {commit}")


def plan_from_git(base: str | None, head: str, cwd: Path) -> list[TargetPlan]:
    compare = commit_exists(base, cwd)
    if not compare:
        deploy_all_reason = NO_BASE_REASON
        logger.info(
            "Can't compare with the previous commit (%s), "
            "so deploying every explorer environment.",
            base,
        )
    else:
        deploy_all_reason = None
    changed_files = changed_files_between(base, head, cwd) if compare else []
    old_configs = {
        target: read_config_at(base, target, cwd) if compare else None
        for target in DEPLOYABLE_TARGETS
    }
    new_configs = {
        target: read_config_at(head, target, cwd) for target in DEPLOYABLE_TARGETS
    }
    return plan_deploys(
        changed_files, old_configs, new_configs, deploy_all_reason=deploy_all_reason
    )


def plan_manual_run(
    target: str, head: str, cwd: Path, ref: str, app: bool, data: bool
) -> list[TargetPlan]:
    """The one target a Deploy form run asks for, with what to do there"""
    problems = []
    if ref != MAIN_REF:
        problems.append(MAIN_ONLY_MESSAGE)
    if not (app or data):
        problems.append(NOTHING_SELECTED_MESSAGE)
    if target not in DEPLOYABLE_TARGETS:
        problems.append(not_set_up_message(target))
    if problems:
        raise RequestError(" ".join(problems))
    config = read_config_at(head, target, cwd)
    if config is None:
        raise ConfigError(
            f"Can't deploy {display_target(target)}. {target_config_path(target)} "
            f"is missing on main ({head}). Add it, then run Deploy again."
        )
    explorer, environment = target.split("/")
    parsed = parse_config(config, explorer, environment, target_config_path(target))
    return [
        TargetPlan(
            target=target,
            explorer=explorer,
            environment=environment,
            aws_role_arn=parsed.aws_role_arn,
            app=app,
            data=data,
            reason=MANUAL_RUN_REASON,
        )
    ]


def summary_lines(plans: list[TargetPlan]) -> list[str]:
    if not plans:
        return [NOTHING_CHANGED_MESSAGE]
    lines = []
    for plan in plans:
        actions = [
            action
            for action, wanted in ((APP_ACTION, plan.app), (DATA_ACTION, plan.data))
            if wanted
        ]
        lines.append(
            f"- **{display_target(plan.target)}**: "
            f"{', then '.join(actions)} {plan.reason}"
        )
    return lines


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", help="commit before the push")
    parser.add_argument("--head", required=True, help="commit after the push")
    parser.add_argument("--target", help="manual run: the explorer/environment chosen")
    parser.add_argument("--ref", help="manual run: the git ref the run started from")
    parser.add_argument(
        "--app", choices=("true", "false"), help="manual run: deploy the app"
    )
    parser.add_argument(
        "--data", choices=("true", "false"), help="manual run: load data"
    )
    args = parser.parse_args()

    try:
        if args.target:
            plans = plan_manual_run(
                args.target,
                args.head,
                Path.cwd(),
                ref=args.ref,
                app=args.app == "true",
                data=args.data == "true",
            )
        else:
            plans = plan_from_git(args.base, args.head, Path.cwd())
    except RequestError as error:
        # Shown on the run's page, so the person who clicked sees why nothing ran.
        print(f"::error title=Can't deploy::{error}")
        raise SystemExit(str(error))
    except (ConfigError, GitError) as error:
        raise SystemExit(str(error))
    matrix = json.dumps([asdict(plan) for plan in plans])
    for line in summary_lines(plans):
        logger.info(line)

    github_output = os.getenv("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a") as output:
            output.write(f"matrix={matrix}\n")
            output.write(f"has_targets={'true' if plans else 'false'}\n")
    else:
        print(matrix)

    step_summary = os.getenv("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a") as summary:
            summary.write("### Deploy plan\n\n")
            summary.write("\n".join(summary_lines(plans)) + "\n")


if __name__ == "__main__":
    main()
