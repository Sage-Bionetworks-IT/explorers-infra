import subprocess
from pathlib import Path

import pytest
import yaml

from src.config_loader import ConfigError
from tests.unit.example_config import VALID_CONFIG
from tools.deploy_plan import (
    APP_ACTION,
    APP_LABEL,
    CANT_DEPLOY_TITLE,
    DATA_ACTION,
    DATA_LABEL,
    DEPLOYABLE_TARGETS,
    MAIN_ONLY_MESSAGE,
    MAIN_REF,
    MANUAL_RUN_REASON,
    NO_BASE_REASON,
    NOTHING_CHANGED_MESSAGE,
    NOTHING_SELECTED_MESSAGE,
    NULL_SHA,
    GitError,
    RequestError,
    changed_files_between,
    display_target,
    not_set_up_message,
    plan_deploys,
    plan_from_git,
    plan_manual_run,
    summary_lines,
    target_base_config_path,
    target_config_path,
)

TARGET = "qtl/dev"


def configs(config: dict | None) -> dict[str, dict | None]:
    return {target: config for target in DEPLOYABLE_TARGETS}


def test_qtl_dev_is_the_only_deployable_target():
    assert DEPLOYABLE_TARGETS == ("qtl/dev",)


def test_deploy_form_offers_the_deployable_explorers_and_environments():
    workflow_path = Path(__file__).parents[2] / ".github/workflows/deploy.yaml"
    workflow = yaml.safe_load(workflow_path.read_text())
    # PyYAML reads the bare `on` key as the boolean True.
    inputs = workflow[True]["workflow_dispatch"]["inputs"]
    explorers, environments = zip(*(target.split("/") for target in DEPLOYABLE_TARGETS))
    assert inputs["explorer"]["options"] == list(dict.fromkeys(explorers))
    assert inputs["environment"]["options"] == list(dict.fromkeys(environments))


def test_messages_quote_the_form_labels_as_the_form_shows_them():
    workflow_path = Path(__file__).parents[2] / ".github/workflows/deploy.yaml"
    workflow = yaml.safe_load(workflow_path.read_text())
    inputs = workflow[True]["workflow_dispatch"]["inputs"]
    assert inputs["app"]["description"] == APP_LABEL
    assert inputs["data"]["description"] == DATA_LABEL
    assert f"'{APP_LABEL}', '{DATA_LABEL}'" in NOTHING_SELECTED_MESSAGE


def test_config_change_deploys_that_target():
    new = {**VALID_CONFIG, "APP_VERSION": "1.2.0"}
    plans = plan_deploys(
        [target_config_path(TARGET)], configs(VALID_CONFIG), configs(new)
    )
    assert [plan.target for plan in plans] == [TARGET]
    assert plans[0].app is True
    assert plans[0].aws_role_arn == VALID_CONFIG["AWS_ROLE_ARN"]
    assert plans[0].reason == f"because {target_config_path(TARGET)} changed"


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
        f"- **qtl dev**: {APP_ACTION} because app.py changed"
    ]
    assert summary_lines([]) == [NOTHING_CHANGED_MESSAGE]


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
    assert plans[0].reason == f"because {target_base_config_path(TARGET)} changed"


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
        ConfigError,
        match=f"Can't read {target_config_path(TARGET)} at .*\\. It isn't valid YAML",
    ):
        plan_from_git(head, git(repo, "rev-parse", "HEAD"), repo)


@pytest.mark.parametrize("app,data", [(True, False), (True, True), (False, True)])
def test_manual_run_plans_only_the_chosen_target_and_steps(repo, app, data):
    head = commit_config(repo, VALID_CONFIG, "config")
    plans = plan_manual_run(TARGET, head, repo, ref=MAIN_REF, app=app, data=data)
    assert [(plan.target, plan.app, plan.data) for plan in plans] == [
        (TARGET, app, data)
    ]
    assert plans[0].aws_role_arn == VALID_CONFIG["AWS_ROLE_ARN"]
    assert plans[0].reason == MANUAL_RUN_REASON


def test_summary_names_each_step_of_a_manual_run(repo):
    head = commit_config(repo, VALID_CONFIG, "config")
    plans = plan_manual_run(TARGET, head, repo, ref=MAIN_REF, app=True, data=True)
    assert summary_lines(plans) == [
        f"- **qtl dev**: {APP_ACTION}, then {DATA_ACTION} {MANUAL_RUN_REASON}"
    ]


@pytest.mark.parametrize(
    "target,ref,app,data,message",
    [
        (TARGET, "refs/heads/feature", True, False, MAIN_ONLY_MESSAGE),
        (TARGET, MAIN_REF, False, False, NOTHING_SELECTED_MESSAGE),
        ("qtl/prod", MAIN_REF, True, False, not_set_up_message("qtl/prod")),
    ],
)
def test_manual_run_refuses_what_it_cant_do(repo, target, ref, app, data, message):
    head = commit_config(repo, VALID_CONFIG, "config")
    with pytest.raises(RequestError) as error:
        plan_manual_run(target, head, repo, ref=ref, app=app, data=data)
    assert str(error.value) == message


def test_manual_run_reports_every_problem_at_once(repo):
    head = commit_config(repo, VALID_CONFIG, "config")
    with pytest.raises(RequestError) as error:
        plan_manual_run(
            "qtl/prod", head, repo, ref="refs/heads/x", app=False, data=False
        )
    assert str(error.value) == " ".join(
        [MAIN_ONLY_MESSAGE, NOTHING_SELECTED_MESSAGE, not_set_up_message("qtl/prod")]
    )


def test_not_set_up_names_the_targets_people_can_choose():
    assert not_set_up_message("qtl/prod") == (
        "qtl prod isn't set up yet. You can deploy to: "
        + ", ".join(display_target(target) for target in DEPLOYABLE_TARGETS)
        + "."
    )


def test_manual_run_needs_the_targets_config(repo):
    head = commit_config(repo, {}, "no target config", "README.yaml")
    with pytest.raises(
        ConfigError,
        match=f"Can't deploy qtl dev. {target_config_path(TARGET)} is missing on main",
    ):
        plan_manual_run(TARGET, head, repo, ref=MAIN_REF, app=True, data=False)


def test_a_refused_run_shows_why_on_the_run_page(repo, monkeypatch, capsys):
    from tools.deploy_plan import main

    head = commit_config(repo, VALID_CONFIG, "config")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(
        "sys.argv",
        ["deploy_plan", "--head", head, "--ref", "refs/heads/x", "--target", TARGET]
        + ["--app", "true", "--data", "false"],
    )
    with pytest.raises(SystemExit, match="Can't deploy from this branch"):
        main()
    assert capsys.readouterr().out == (
        f"::error title={CANT_DEPLOY_TITLE}::{MAIN_ONLY_MESSAGE}\n"
    )
