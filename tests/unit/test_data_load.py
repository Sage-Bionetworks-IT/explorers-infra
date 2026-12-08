import json
import re
from pathlib import Path
from unittest.mock import Mock

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber

from src.data_load_stack import LOG_STREAM_PREFIX
from tools.data_load import (
    CANCEL_REASON,
    FINAL_LOG_POLL_SECONDS,
    FINAL_LOG_POLLS,
    LOST_TRACK_REASON,
    MISSING_TASK_POLLS,
    RERUN_LABEL,
    SUMMARY_HEADING,
    DataLoadError,
    LoadResult,
    DataLoadStackOutputs,
    LogFollower,
    follow_load,
    format_log_line,
    load_result,
    log_stream_name,
    read_stack_outputs,
    running_load_tasks,
    start_load,
    stop_load,
    summary_lines,
    task_id,
)
from tools.deploy_plan import APP_LABEL

REGION = "us-east-1"
TASK_ARN = "arn:aws:ecs:us-east-1:123456789012:task/example-cluster/abc123"
STACK = DataLoadStackOutputs(
    cluster="example-cluster",
    family="example-dev-data-load",
    subnet_ids=["subnet-1", "subnet-2"],
    security_group_id="sg-1",
    log_group="/example/dev/data-load",
    container="example-data",
)
OUTPUTS = {
    "ClusterName": STACK.cluster,
    "TaskDefinitionFamily": STACK.family,
    "SubnetIds": "subnet-1,subnet-2",
    "SecurityGroupId": STACK.security_group_id,
    "LogGroupName": STACK.log_group,
    "ContainerName": STACK.container,
}
STREAM = f"{LOG_STREAM_PREFIX}/example-data/abc123"
RUN_COMPLETED = json.dumps(
    {
        "time": "2026-11-24T05:06:07.890+00:00",
        "level": "INFO",
        "event": "run_completed",
        "message": "Data load completed",
    }
)


def client(service: str):
    return boto3.client(
        service,
        region_name=REGION,
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )


@pytest.fixture
def ecs():
    ecs = client("ecs")
    with Stubber(ecs) as stubber:
        yield ecs, stubber
        stubber.assert_no_pending_responses()


@pytest.fixture
def logs():
    logs = client("logs")
    with Stubber(logs) as stubber:
        yield logs, stubber
        stubber.assert_no_pending_responses()


def stopped_task(exit_code: int | None, stopped_reason: str = "") -> dict:
    container = {"name": STACK.container}
    if exit_code is not None:
        container["exitCode"] = exit_code
    return {
        "taskArn": TASK_ARN,
        "lastStatus": "STOPPED",
        "stoppedReason": stopped_reason,
        "containers": [container],
    }


def test_reads_the_stack_outputs():
    cloudformation = client("cloudformation")
    with Stubber(cloudformation) as stubber:
        stubber.add_response(
            "describe_stacks",
            {
                "Stacks": [
                    {
                        "StackName": "example-dev-data-load",
                        "CreationTime": "2026-11-24T00:00:00Z",
                        "StackStatus": "CREATE_COMPLETE",
                        "Outputs": [
                            {"OutputKey": key, "OutputValue": value}
                            for key, value in OUTPUTS.items()
                        ],
                    }
                ]
            },
            {"StackName": "example-dev-data-load"},
        )
        assert (
            read_stack_outputs(cloudformation, "example-dev-data-load", "example/dev")
            == STACK
        )


def test_missing_outputs_stop_with_a_message():
    cloudformation = client("cloudformation")
    with Stubber(cloudformation) as stubber:
        stubber.add_response(
            "describe_stacks",
            {
                "Stacks": [
                    {
                        "StackName": "example-dev-data-load",
                        "CreationTime": "2026-11-24T00:00:00Z",
                        "StackStatus": "CREATE_COMPLETE",
                    }
                ]
            },
        )
        with pytest.raises(
            DataLoadError,
            match=r"example dev yet\. .* out of date \(missing ClusterName",
        ):
            read_stack_outputs(cloudformation, "example-dev-data-load", "example/dev")


def test_a_missing_stack_asks_to_deploy_first():
    cloudformation = client("cloudformation")
    with Stubber(cloudformation) as stubber:
        stubber.add_client_error(
            "describe_stacks",
            service_error_code="ValidationError",
            service_message="Stack with id example-dev-data-load does not exist",
        )
        with pytest.raises(
            DataLoadError, match=f"doesn't exist. Run Deploy with '{APP_LABEL}' ticked"
        ):
            read_stack_outputs(cloudformation, "example-dev-data-load", "example/dev")


def test_lists_running_loads_of_the_family(ecs):
    ecs, stubber = ecs
    stubber.add_response(
        "list_tasks",
        {"taskArns": [TASK_ARN]},
        {
            "cluster": STACK.cluster,
            "family": STACK.family,
            "desiredStatus": "RUNNING",
        },
    )
    stubber.add_response(
        "list_tasks",
        {"taskArns": []},
        {"cluster": STACK.cluster, "family": STACK.family, "desiredStatus": "STOPPED"},
    )
    assert running_load_tasks(ecs, STACK) == [TASK_ARN]


@pytest.mark.parametrize(
    ("last_status", "counted"), [("DEPROVISIONING", True), ("STOPPED", False)]
)
def test_counts_a_stopped_load_until_its_task_has_stopped(ecs, last_status, counted):
    ecs, stubber = ecs
    stubber.add_response("list_tasks", {"taskArns": []})
    stubber.add_response("list_tasks", {"taskArns": [TASK_ARN]})
    stubber.add_response(
        "describe_tasks",
        {"tasks": [{"taskArn": TASK_ARN, "lastStatus": last_status}]},
        {"cluster": STACK.cluster, "tasks": [TASK_ARN]},
    )
    assert running_load_tasks(ecs, STACK) == ([TASK_ARN] if counted else [])


def test_starts_the_task_in_the_private_subnets(ecs):
    ecs, stubber = ecs
    stubber.add_response(
        "run_task",
        {"tasks": [{"taskArn": TASK_ARN}], "failures": []},
        {
            "cluster": STACK.cluster,
            "taskDefinition": STACK.family,
            "launchType": "FARGATE",
            "count": 1,
            "startedBy": "github-123",
            "networkConfiguration": {
                "awsvpcConfiguration": {
                    "subnets": STACK.subnet_ids,
                    "securityGroups": [STACK.security_group_id],
                    "assignPublicIp": "DISABLED",
                }
            },
        },
    )
    assert start_load(ecs, STACK, started_by="github-123") == TASK_ARN


def test_a_task_that_aws_refuses_stops_with_its_reason(ecs):
    ecs, stubber = ecs
    stubber.add_response(
        "run_task",
        {"tasks": [], "failures": [{"reason": "RESOURCE:MEMORY"}]},
    )
    with pytest.raises(DataLoadError, match="RESOURCE:MEMORY"):
        start_load(ecs, STACK, started_by="github-123")


def test_log_stream_follows_the_task_id():
    assert log_stream_name(STACK, TASK_ARN) == STREAM


def test_loader_records_become_short_lines():
    record = {
        "time": "2026-11-24T05:06:07.890+00:00",
        "level": "INFO",
        "event": "collection_imported",
        "message": "Imported eqtl_results",
    }
    assert (
        format_log_line(json.dumps(record))
        == "05:06:07 INFO collection_imported: Imported eqtl_results"
    )
    assert format_log_line("plain text") == "plain text"


def test_the_last_record_says_where_the_release_stands():
    record = {
        "time": "2026-11-24T05:06:07.890+00:00",
        "level": "ERROR",
        "event": "run_completed",
        "message": "Data load failed during step 'swap'",
        "run_id": "abc",
        "outcome": "failed",
        "live_release": "mixed",
        "failed_step": "swap",
        "collections_swapped": ["eqtl_results", "genes"],
        "collections_not_swapped": ["dataversion"],
    }
    assert format_log_line(json.dumps(record)).splitlines() == [
        "05:06:07 ERROR run_completed: Data load failed during step 'swap'",
        "  outcome=failed",
        "  live_release=mixed",
        "  failed_step=swap",
        "  collections_swapped=eqtl_results, genes",
        "  collections_not_swapped=dataversion",
    ]


def test_a_successful_last_record_skips_empty_fields():
    record = {
        "time": "2026-11-24T05:06:07.890+00:00",
        "level": "INFO",
        "event": "run_completed",
        "message": "Data load completed for qtl v6",
        "outcome": "succeeded",
        "live_release": "new",
        "failed_step": None,
        "collections_swapped": ["eqtl_results"],
        "collections_not_swapped": [],
    }
    assert format_log_line(json.dumps(record)).splitlines() == [
        "05:06:07 INFO run_completed: Data load completed for qtl v6",
        "  outcome=succeeded",
        "  live_release=new",
        "  collections_swapped=eqtl_results",
    ]


def test_follower_reads_each_line_once(logs):
    logs, stubber = logs
    stubber.add_client_error("get_log_events", "ResourceNotFoundException")
    stubber.add_response(
        "get_log_events",
        {"events": [{"message": "one"}, {"message": "two"}], "nextForwardToken": "t1"},
    )
    stubber.add_response("get_log_events", {"events": [], "nextForwardToken": "t1"})
    stubber.add_response(
        "get_log_events",
        {"events": [{"message": "three"}], "nextForwardToken": "t2"},
        {
            "logGroupName": STACK.log_group,
            "logStreamName": STREAM,
            "startFromHead": True,
            "nextToken": "t1",
        },
    )
    stubber.add_response("get_log_events", {"events": [], "nextForwardToken": "t2"})
    follower = LogFollower(logs, STACK.log_group, STREAM)
    assert follower.read_new_lines() == []
    assert follower.read_new_lines() == ["one", "two"]
    assert follower.read_new_lines() == ["three"]


def test_follow_waits_until_the_task_stops(ecs, logs, capsys):
    ecs, ecs_stubber = ecs
    logs, logs_stubber = logs
    running = {"taskArn": TASK_ARN, "lastStatus": "RUNNING", "containers": []}
    logs_stubber.add_response(
        "get_log_events", {"events": [{"message": "loading"}], "nextForwardToken": "a"}
    )
    logs_stubber.add_response("get_log_events", {"events": [], "nextForwardToken": "a"})
    ecs_stubber.add_response("describe_tasks", {"tasks": [running]})
    logs_stubber.add_response("get_log_events", {"events": [], "nextForwardToken": "a"})
    ecs_stubber.add_response("describe_tasks", {"tasks": [stopped_task(0)]})
    logs_stubber.add_response(
        "get_log_events",
        {"events": [{"message": RUN_COMPLETED}], "nextForwardToken": "b"},
    )
    logs_stubber.add_response("get_log_events", {"events": [], "nextForwardToken": "b"})
    sleeps = []

    result = follow_load(
        ecs, LogFollower(logs, STACK.log_group, STREAM), STACK, TASK_ARN, sleeps.append
    )

    assert result.succeeded
    assert sleeps == [15]
    assert capsys.readouterr().out.splitlines() == [
        "loading",
        "05:06:07 INFO run_completed: Data load completed",
    ]


def test_follow_keeps_reading_until_the_last_record_arrives(ecs):
    ecs, stubber = ecs
    stubber.add_response("describe_tasks", {"tasks": [stopped_task(0)]})
    follower = Mock()
    follower.read_new_lines.side_effect = [[], [], [RUN_COMPLETED]]
    sleeps = []

    follow_load(ecs, follower, STACK, TASK_ARN, sleeps.append)

    assert sleeps == [FINAL_LOG_POLL_SECONDS]
    assert follower.read_new_lines.call_count == 3


def test_follow_gives_up_on_a_last_record_that_never_arrives(ecs):
    ecs, stubber = ecs
    stubber.add_response("describe_tasks", {"tasks": [stopped_task(1)]})
    sleeps = []

    result = follow_load(ecs, quiet_follower(), STACK, TASK_ARN, sleeps.append)

    assert not result.succeeded
    assert sleeps == [FINAL_LOG_POLL_SECONDS] * (FINAL_LOG_POLLS - 1)


def test_follow_doesnt_wait_once_the_last_record_is_in(ecs):
    ecs, stubber = ecs
    stubber.add_response("describe_tasks", {"tasks": [stopped_task(0)]})
    follower = Mock()
    follower.read_new_lines.return_value = [RUN_COMPLETED]
    sleeps = []

    follow_load(ecs, follower, STACK, TASK_ARN, sleeps.append)

    assert sleeps == []
    assert follower.read_new_lines.call_count == 1


def quiet_follower() -> Mock:
    follower = Mock()
    follower.read_new_lines.return_value = []
    return follower


def test_follow_waits_for_a_task_ecs_doesnt_show_yet(ecs):
    ecs, stubber = ecs
    not_yet_visible = {
        "tasks": [],
        "failures": [{"arn": TASK_ARN, "reason": "MISSING"}],
    }
    stubber.add_response("describe_tasks", not_yet_visible)
    stubber.add_response("describe_tasks", {"tasks": [stopped_task(0)]})
    follower = Mock()
    follower.read_new_lines.side_effect = [[], [RUN_COMPLETED]]
    sleeps = []

    result = follow_load(ecs, follower, STACK, TASK_ARN, sleeps.append)

    assert result.succeeded
    assert sleeps == [15]


def test_follow_gives_up_on_a_task_ecs_never_shows(ecs):
    ecs, stubber = ecs
    not_yet_visible = {
        "tasks": [],
        "failures": [{"arn": TASK_ARN, "reason": "MISSING"}],
    }
    for _ in range(MISSING_TASK_POLLS + 1):
        stubber.add_response("describe_tasks", not_yet_visible)

    with pytest.raises(DataLoadError, match="still doesn't show"):
        follow_load(ecs, quiet_follower(), STACK, TASK_ARN, lambda seconds: None)


@pytest.mark.parametrize(
    ("task", "exit_code", "succeeded"),
    [
        (stopped_task(0), 0, True),
        (stopped_task(1, "Essential container in task exited"), 1, False),
        (stopped_task(None, "CannotPullContainerError: not found"), None, False),
    ],
)
def test_result_comes_from_the_loader_exit_code(task, exit_code, succeeded):
    result = load_result(task, STACK.container)
    assert result.exit_code == exit_code
    assert result.succeeded is succeeded


def test_summary_explains_a_task_that_never_ran():
    result = LoadResult(
        exit_code=None,
        stopped_reason="CannotPullContainerError: not found",
        container_reason=None,
    )
    lines = summary_lines("example/dev", TASK_ARN, result)
    assert lines[0] == "- **example dev**: data load failed"
    assert "never started or was killed" in lines[2]
    assert "CannotPullContainerError" in lines[3]


def test_cancel_stops_the_task(ecs):
    ecs, stubber = ecs
    stubber.add_response(
        "stop_task",
        {},
        {"cluster": STACK.cluster, "task": TASK_ARN, "reason": CANCEL_REASON},
    )
    stop_load(ecs, STACK.cluster, TASK_ARN)


def stub_clients(monkeypatch, ecs, logs):
    cloudformation = client("cloudformation")
    stubber = Stubber(cloudformation)
    stubber.add_response(
        "describe_stacks",
        {
            "Stacks": [
                {
                    "StackName": "example-dev-data-load",
                    "CreationTime": "2026-11-24T00:00:00Z",
                    "StackStatus": "CREATE_COMPLETE",
                    "Outputs": [
                        {"OutputKey": key, "OutputValue": value}
                        for key, value in OUTPUTS.items()
                    ],
                }
            ]
        },
    )
    stubber.activate()
    clients = {"ecs": ecs, "logs": logs, "cloudformation": cloudformation}
    monkeypatch.setattr(
        "tools.data_load.boto3.client", lambda service, **_: clients[service]
    )
    monkeypatch.setattr(
        "sys.argv",
        ["data_load", "--explorer", "example", "--environment", "dev"],
    )


def test_main_refuses_while_another_load_runs(monkeypatch, ecs, logs):
    from tools.data_load import main

    ecs, stubber = ecs
    stub_clients(monkeypatch, ecs, logs[0])
    stubber.add_response("list_tasks", {"taskArns": [TASK_ARN]})
    stubber.add_response("list_tasks", {"taskArns": []})
    with pytest.raises(
        SystemExit,
        match=rf"Another data load for example dev is still running \(task {task_id(TASK_ARN)}\)",
    ):
        main()


def test_main_ends_an_aws_error_with_its_message(monkeypatch, ecs, logs):
    from tools.data_load import main

    ecs, stubber = ecs
    stub_clients(monkeypatch, ecs, logs[0])
    stubber.add_client_error(
        "list_tasks",
        service_error_code="AccessDeniedException",
        service_message="not authorized to perform ecs:ListTasks",
    )
    with pytest.raises(SystemExit, match="not authorized to perform ecs:ListTasks"):
        main()


def lose_track(*args, **kwargs):
    raise ClientError(
        {"Error": {"Code": "ThrottlingException", "Message": "Rate exceeded"}},
        "DescribeTasks",
    )


def test_main_stops_the_task_when_it_loses_track_of_it(monkeypatch, ecs, logs):
    from tools.data_load import main

    ecs, stubber = ecs
    stub_clients(monkeypatch, ecs, logs[0])
    stubber.add_response("list_tasks", {"taskArns": []})
    stubber.add_response("list_tasks", {"taskArns": []})
    stubber.add_response("run_task", {"tasks": [{"taskArn": TASK_ARN}], "failures": []})
    stubber.add_response(
        "stop_task",
        {},
        {"cluster": STACK.cluster, "task": TASK_ARN, "reason": LOST_TRACK_REASON},
    )
    monkeypatch.setattr("tools.data_load.follow_load", lose_track)
    with pytest.raises(
        SystemExit, match=f"Asked AWS to stop it. .*choose '{re.escape(RERUN_LABEL)}'"
    ):
        main()


def test_main_says_the_task_may_still_run_when_stopping_it_fails(
    monkeypatch, ecs, logs
):
    from tools.data_load import main

    ecs, stubber = ecs
    stub_clients(monkeypatch, ecs, logs[0])
    stubber.add_response("list_tasks", {"taskArns": []})
    stubber.add_response("list_tasks", {"taskArns": []})
    stubber.add_response("run_task", {"tasks": [{"taskArn": TASK_ARN}], "failures": []})
    stubber.add_client_error("stop_task", service_error_code="ThrottlingException")
    monkeypatch.setattr("tools.data_load.follow_load", lose_track)
    with pytest.raises(SystemExit, match="may still be running"):
        main()


def test_main_stops_the_task_when_the_run_is_cancelled(
    monkeypatch, ecs, logs, tmp_path
):
    from tools.data_load import main

    ecs, stubber = ecs
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    stub_clients(monkeypatch, ecs, logs[0])
    stubber.add_response("list_tasks", {"taskArns": []})
    stubber.add_response("list_tasks", {"taskArns": []})
    stubber.add_response("run_task", {"tasks": [{"taskArn": TASK_ARN}], "failures": []})
    stubber.add_response(
        "stop_task",
        {},
        {"cluster": STACK.cluster, "task": TASK_ARN, "reason": CANCEL_REASON},
    )

    def cancelled(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr("tools.data_load.follow_load", cancelled)
    with pytest.raises(SystemExit) as exit_info:
        main()
    assert exit_info.value.code == 130
    assert output.read_text() == f"task_arn={TASK_ARN}\n"


def test_the_workflow_stops_a_cancelled_task_with_the_same_reason():
    workflow = Path(__file__).parents[2] / ".github/workflows/aws-data-load.yaml"
    assert f'--reason "{CANCEL_REASON}"' in workflow.read_text()


def test_the_summary_heading_and_success_line_use_the_form_terms():
    result = LoadResult(exit_code=0, stopped_reason=None, container_reason=None)
    assert summary_lines("example/dev", TASK_ARN, result)[0] == (
        "- **example dev**: data release loaded"
    )
    assert SUMMARY_HEADING == "### Load data release"
