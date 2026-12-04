import subprocess
from pathlib import Path

import pytest
import yaml

from src.config_loader import ConfigError
from tests.unit.example_config import VALID_CONFIG
from tools.deploy_plan import (
    DATA_LOAD_REASON,
    DEPLOYABLE_TARGETS,
    MANUAL_RUN_REASON,
    NO_BASE_REASON,
    NULL_SHA,
    GitError,
    changed_files_between,
    plan_deploys,
    plan_data_load,
    plan_from_git,
    summary_lines,
    target_base_config_path,
    target_config_path,
)

TARGET = "qtl/dev"


def configs(config: dict | None) -> dict[str, dict | None]:
    return {target: config for target in DEPLOYABLE_TARGETS}


def test_qtl_dev_is_the_only_deployable_target():
    assert DEPLOYABLE_TARGETS == ("qtl/dev",)


def test_data_load_workflow_offers_every_deployable_target():
    workflow_path = Path(__file__).parents[2] / ".github/workflows/data-load.yaml"
    workflow = yaml.safe_load(workflow_path.read_text())
    # PyYAML reads the bare `on` key as the boolean True.
    target_input = workflow[True]["workflow_dispatch"]["inputs"]["target"]
    assert target_input["options"] == list(DEPLOYABLE_TARGETS)


def test_config_change_deploys_that_target():
    new = {**VALID_CONFIG, "APP_VERSION": "1.2.0"}
    plans = plan_deploys(
        [target_config_path(TARGET)], configs(VALID_CONFIG), configs(new)
    )
    assert [plan.target for plan in plans] == [TARGET]
    assert plans[0].app is True
    assert plans[0].aws_role_arn == VALID_CONFIG["AWS_ROLE_ARN"]
    assert plans[0].reason == f"{target_config_path(TARGET)} changed"


@pytest.mark.parametrize(
    "path", ["app.py", "cdk.json", "pyproject.toml", "uv.lock", "src/service_stack.py"]
)
def test_cdk_code_change_deploys_every_target(path):
    plans = plan_deploys([path], configs(VALID_CONFIG), configs(VALID_CONFIG))
    assert [plan.target for plan in plans] == list(DEPLOYABLE_TARGETS)
    assert path in plans[0].reason


@pytest.mark.parametrize(
    "path",
    [
        "README.md",
        "tests/unit/test_deploy_plan.py",
        "tools/deploy_plan.py",
        ".github/workflows/deploy.yaml",
        "config/qtl/stage.yaml",
    ],
)
def test_other_changes_deploy_nothing(path):
    assert plan_deploys([path], configs(VALID_CONFIG), configs(VALID_CONFIG)) == []


def test_without_a_base_commit_every_target_deploys():
    plans = plan_deploys(
        [], configs(None), configs(VALID_CONFIG), deploy_all_reason=NO_BASE_REASON
    )
    assert [plan.target for plan in plans] == list(DEPLOYABLE_TARGETS)
    assert plans[0].reason == NO_BASE_REASON


def test_target_without_a_config_file_is_skipped():
    assert plan_deploys(["app.py"], configs(VALID_CONFIG), configs(None)) == []


def test_summary_explains_each_target_and_the_empty_case():
    plans = plan_deploys(["app.py"], configs(VALID_CONFIG), configs(VALID_CONFIG))
    assert summary_lines(plans) == [
        f"- **{TARGET}**: app deploy, because CDK code changed (app.py)"
    ]
    assert summary_lines([])[0].startswith("Nothing to deploy")


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def commit_config(
    repo: Path, config: dict, message: str, path: str = target_config_path(TARGET)
) -> str:
    path = repo / path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(config))
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.email", "test@example.org")
    git(tmp_path, "config", "user.name", "Test")
    return tmp_path


def test_plan_from_git_reads_configs_at_both_commits(repo):
    base = commit_config(repo, VALID_CONFIG, "base")
    head = commit_config(repo, {**VALID_CONFIG, "APP_VERSION": "1.2.0"}, "bump")
    plans = plan_from_git(base, head, repo)
    assert [plan.target for plan in plans] == [TARGET]


def test_plan_from_git_deploys_the_target_when_its_base_yaml_changes(repo):
    env_config = {key: value for key, value in VALID_CONFIG.items() if key != "FQDN"}
    commit_config(repo, env_config, "env")
    base = commit_config(
        repo, {"FQDN": "dev.example.org"}, "base", target_base_config_path(TARGET)
    )
    head = commit_config(
        repo, {"FQDN": "new.example.org"}, "move", target_base_config_path(TARGET)
    )
    plans = plan_from_git(base, head, repo)
    assert [plan.target for plan in plans] == [TARGET]
    assert plans[0].reason == f"{target_base_config_path(TARGET)} changed"


def test_plan_from_git_ignores_a_base_value_the_environment_overrides(repo):
    commit_config(repo, VALID_CONFIG, "env")
    base = commit_config(
        repo, {"FQDN": "a.example.org"}, "base", target_base_config_path(TARGET)
    )
    head = commit_config(
        repo, {"FQDN": "b.example.org"}, "base", target_base_config_path(TARGET)
    )
    assert plan_from_git(base, head, repo) == []


def test_plan_from_git_with_unchanged_config_deploys_nothing(repo):
    base = commit_config(repo, VALID_CONFIG, "base")
    (repo / "README.md").write_text("docs")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "docs")
    assert plan_from_git(base, git(repo, "rev-parse", "HEAD"), repo) == []


@pytest.mark.parametrize("base", [None, NULL_SHA, "1234567890abcdef"])
def test_plan_from_git_without_a_usable_base_deploys_everything(repo, base):
    head = commit_config(repo, VALID_CONFIG, "first")
    plans = plan_from_git(base, head, repo)
    assert [plan.target for plan in plans] == [TARGET]


@pytest.mark.parametrize(
    "role_arn", [None, 123456789012, "arn:aws:iam::12345:role/example"]
)
def test_missing_or_malformed_role_arn_stops_the_plan(role_arn):
    config = {**VALID_CONFIG, "AWS_ROLE_ARN": role_arn}
    with pytest.raises(ConfigError, match="AWS_ROLE_ARN"):
        plan_deploys(["app.py"], configs(config), configs(config))


def test_manual_run_deploys_every_target_even_when_nothing_changed(repo):
    base = commit_config(repo, VALID_CONFIG, "base")
    (repo / "README.md").write_text("docs")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "docs")
    head = git(repo, "rev-parse", "HEAD")
    plans = plan_from_git(base, head, repo, deploy_all=True)
    assert [plan.target for plan in plans] == [TARGET]
    assert plans[0].reason == MANUAL_RUN_REASON


def test_an_invalid_head_config_stops_the_plan():
    config = {**VALID_CONFIG, "VPC_CIDR": "10.252.173.5/24"}
    with pytest.raises(ConfigError, match="VPC_CIDR"):
        plan_deploys(["app.py"], configs(VALID_CONFIG), configs(config))


def test_the_base_commit_config_is_not_validated(repo):
    old_config = {key: value for key, value in VALID_CONFIG.items() if key != "FQDN"}
    base = commit_config(repo, {**old_config, "OLD_KEY": "renamed since"}, "old")
    head = commit_config(repo, VALID_CONFIG, "rename")
    assert [plan.target for plan in plan_from_git(base, head, repo)] == [TARGET]


def test_a_failed_diff_raises_a_git_error(repo):
    head = commit_config(repo, VALID_CONFIG, "first")
    with pytest.raises(GitError, match="git diff"):
        changed_files_between("not-a-commit", head, repo)


def test_malformed_yaml_at_a_commit_names_the_file(repo):
    head = commit_config(repo, VALID_CONFIG, "first")
    (repo / target_config_path(TARGET)).write_text("bad: [\n")
    git(repo, "commit", "-q", "-am", "break")
    with pytest.raises(
        ConfigError, match=f"{target_config_path(TARGET)} at .* is not valid YAML"
    ):
        plan_from_git(head, git(repo, "rev-parse", "HEAD"), repo)


def test_data_load_plans_only_the_chosen_target_without_an_app_deploy(repo):
    head = commit_config(repo, VALID_CONFIG, "config")
    plans = plan_data_load(TARGET, head, repo)
    assert [plan.target for plan in plans] == [TARGET]
    assert plans[0].app is False
    assert plans[0].aws_role_arn == VALID_CONFIG["AWS_ROLE_ARN"]
    assert summary_lines(plans) == [f"- **{TARGET}**: {DATA_LOAD_REASON}"]


def test_data_load_refuses_a_target_that_isnt_deployable(repo):
    head = commit_config(repo, VALID_CONFIG, "config")
    with pytest.raises(ConfigError, match="qtl/prod isn't deployable"):
        plan_data_load("qtl/prod", head, repo)
