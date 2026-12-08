"""Run one data load as a Fargate task and follow it until it stops.

Usage (in CI, with AWS credentials for the target's account):
    python -m tools.data_load --explorer qtl --environment dev

Reads the task, network and log settings from the `<explorer>-<env>-data-load`
stack's outputs, refuses to start while another data load of that environment is
running, then starts the task, prints its log, and exits with 0 only if the
loader succeeded. The task ARN goes to $GITHUB_OUTPUT as soon as the task
starts, so a cancelled run can still stop it.
"""

import argparse
import json
import logging
import os
import signal
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from src.data_load_stack import LOG_STREAM_PREFIX, OUTPUT_KEYS, data_load_name
from tools.deploy_plan import APP_LABEL, display_target
from tools.github_actions import (
    error_annotation,
    log_to_run_page,
    workflow_commands_paused,
)

logger = logging.getLogger(__name__)

DEFAULT_REGION = "us-east-1"
POLL_SECONDS = 15
STOPPED = "STOPPED"
CANCEL_REASON = "Stopped: the GitHub run that started this data load was cancelled"
LOST_TRACK_REASON = (
    "Stopped: the GitHub run that started this data load stopped following it"
)
RERUN_LABEL = "Re-run failed jobs"
DIDNT_START_TITLE = "Data load didn't start"
FAILED_TITLE = "Data load failed"
LOST_TRACK_TITLE = "Lost track of the data load"
# The loader's live_release values for a failed data load.
PREVIOUS_RELEASE = "previous"
MIXED_RELEASE = "mixed"
# ECS can take a moment to show a task it just started; give it about a minute.
MISSING_TASK_POLLS = 4
# The loader's last record, and the fields that tell where the release stands after it.
RUN_COMPLETED_EVENT = "run_completed"
RUN_COMPLETED_FIELDS = (
    "outcome",
    "live_release",
    "failed_step",
    "error",
    "collections_swapped",
    "collections_not_swapped",
)
# Every loader record has these; the rest of a record are its event's own fields.
RECORD_KEYS = ["time", "level", "event", "message", "exception"]
RUN_CONTEXT_KEYS = ["run_id", "product", "data_file", "data_version"]
DETAILED_LEVELS = ("WARNING", "ERROR", "CRITICAL")
# The last lines reach CloudWatch a few seconds after the task stops; wait up to 30 seconds.
FINAL_LOG_POLLS = 6
FINAL_LOG_POLL_SECONDS = 5
# ECS rejects a longer startedBy value.
STARTED_BY_MAX_LENGTH = 36


class DataLoadError(RuntimeError):
    pass


@dataclass(frozen=True)
class DataLoadStackOutputs:
    cluster: str
    family: str
    subnet_ids: list[str]
    security_group_id: str
    log_group: str
    container: str


@dataclass(frozen=True)
class LoadResult:
    exit_code: int | None
    stopped_reason: str
    container_reason: str | None
    live_release: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.exit_code == 0


def task_id(task_arn: str) -> str:
    return task_arn.rsplit("/", 1)[-1]


def read_stack_outputs(
    cloudformation: Any, name: str, target: str
) -> DataLoadStackOutputs:
    try:
        stack = cloudformation.describe_stacks(StackName=name)["Stacks"][0]
    except ClientError as error:
        if "does not exist" not in str(error):
            raise
        raise DataLoadError(
            f"Can't load data into {display_target(target)} yet. Its stack {name} "
            f"doesn't exist. Run Deploy with '{APP_LABEL}' ticked, then load the "
            "data release again."
        ) from error
    outputs = {
        output["OutputKey"]: output["OutputValue"]
        for output in stack.get("Outputs", [])
    }
    missing = [key for key in OUTPUT_KEYS if not outputs.get(key)]
    if missing:
        raise DataLoadError(
            f"Can't load data into {display_target(target)} yet. Its stack {name} is "
            f"out of date (missing {', '.join(missing)}). Run Deploy with "
            f"'{APP_LABEL}' ticked, then try again."
        )
    return DataLoadStackOutputs(
        cluster=outputs["ClusterName"],
        family=outputs["TaskDefinitionFamily"],
        subnet_ids=outputs["SubnetIds"].split(","),
        security_group_id=outputs["SecurityGroupId"],
        log_group=outputs["LogGroupName"],
        container=outputs["ContainerName"],
    )


def running_load_tasks(ecs: Any, stack: DataLoadStackOutputs) -> list[str]:
    """Data load tasks that are running, or were asked to stop but haven't yet"""
    running = ecs.list_tasks(
        cluster=stack.cluster, family=stack.family, desiredStatus="RUNNING"
    )["taskArns"]
    stopping = ecs.list_tasks(
        cluster=stack.cluster, family=stack.family, desiredStatus=STOPPED
    )["taskArns"]
    if stopping:
        tasks = ecs.describe_tasks(cluster=stack.cluster, tasks=stopping)["tasks"]
        running += [
            task["taskArn"] for task in tasks if task.get("lastStatus") != STOPPED
        ]
    return running


def start_load(ecs: Any, stack: DataLoadStackOutputs, started_by: str) -> str:
    response = ecs.run_task(
        cluster=stack.cluster,
        taskDefinition=stack.family,
        launchType="FARGATE",
        count=1,
        startedBy=started_by[:STARTED_BY_MAX_LENGTH],
        networkConfiguration={
            "awsvpcConfiguration": {
                "subnets": stack.subnet_ids,
                "securityGroups": [stack.security_group_id],
                "assignPublicIp": "DISABLED",
            }
        },
    )
    if response.get("failures") or not response.get("tasks"):
        reasons = "; ".join(
            f"{failure.get('reason')}: {failure.get('detail', '')}".strip(": ")
            for failure in response.get("failures", [])
        )
        raise DataLoadError(
            f"The data load didn't start ({reasons or 'no task returned'}). The "
            "current data wasn't changed. Run it again; if it fails the same way, "
            "ask a developer."
        )
    return response["tasks"][0]["taskArn"]


def log_stream_name(stack: DataLoadStackOutputs, task_arn: str) -> str:
    return f"{LOG_STREAM_PREFIX}/{stack.container}/{task_id(task_arn)}"


def parse_record(message: str) -> dict | None:
    """The loader's JSON record in a log line, or None for a plain line"""
    try:
        record = json.loads(message)
    except json.JSONDecodeError:
        return None
    return record if isinstance(record, dict) else None


def format_detail(key: str, value: object) -> str:
    text = ", ".join(map(str, value)) if isinstance(value, list) else str(value)
    return f"{key}={text}".replace("\n", "\n    ")


def format_log_line(message: str) -> str:
    """Show the loader's JSON records as short readable lines"""
    record = parse_record(message)
    if record is None:
        return message
    clock = str(record.get("time", ""))[11:19]
    line = f"{clock} {record.get('level', '')} {record.get('event') or '-'}: {record.get('message', '')}"
    if record.get("event") == RUN_COMPLETED_EVENT:
        keys: list[str] = list(RUN_COMPLETED_FIELDS)
    elif record.get("level") in DETAILED_LEVELS:
        # Their cause, e.g. mongoimport's stderr, is in the event's own fields.
        keys = [key for key in record if key not in RECORD_KEYS + RUN_CONTEXT_KEYS]
    else:
        keys = []
    details = [
        format_detail(key, value)
        for key in keys
        if (value := record.get(key)) not in (None, [], "")
    ]
    line += "".join(f"\n  {detail}" for detail in details)
    if record.get("exception"):
        line += f"\n{record['exception']}"
    return line


class LogFollower:
    """Reads a task's log stream from where the last read stopped"""

    def __init__(self, logs: Any, log_group: str, log_stream: str) -> None:
        self.logs = logs
        self.log_group = log_group
        self.log_stream = log_stream
        self.next_token: str | None = None

    def read_new_lines(self) -> list[str]:
        lines: list[str] = []
        while True:
            request = {
                "logGroupName": self.log_group,
                "logStreamName": self.log_stream,
                "startFromHead": True,
            }
            if self.next_token:
                request["nextToken"] = self.next_token
            try:
                response = self.logs.get_log_events(**request)
            except self.logs.exceptions.ResourceNotFoundException:
                # The stream appears once the container has started.
                return lines
            lines += [event["message"] for event in response["events"]]
            token = response["nextForwardToken"]
            if token == self.next_token:
                return lines
            self.next_token = token


def describe_task(ecs: Any, cluster: str, task_arn: str) -> dict | None:
    tasks = ecs.describe_tasks(cluster=cluster, tasks=[task_arn])["tasks"]
    return tasks[0] if tasks else None


def load_result(
    task: dict, container: str, live_release: str | None = None
) -> LoadResult:
    details = next(
        (item for item in task.get("containers", []) if item["name"] == container),
        {},
    )
    return LoadResult(
        exit_code=details.get("exitCode"),
        stopped_reason=task.get("stoppedReason", ""),
        container_reason=details.get("reason"),
        live_release=live_release,
    )


def follow_load(
    ecs: Any,
    follower: LogFollower,
    stack: DataLoadStackOutputs,
    task_arn: str,
    sleep: Callable[[float], None] = time.sleep,
    poll_seconds: float = POLL_SECONDS,
) -> LoadResult:
    """Print the task's log until it stops, then return how it ended"""
    missing_polls = 0
    seen = False
    last_record = None
    while True:
        last_record = print_new_lines(follower) or last_record
        task = describe_task(ecs, stack.cluster, task_arn)
        if task is None:
            # Once ECS has shown the task, a miss can't mean it never started, and
            # stopping it could cut off the swap.
            if not seen:
                missing_polls += 1
                if missing_polls > MISSING_TASK_POLLS:
                    raise DataLoadError(
                        f"ECS still doesn't show the task after {missing_polls} checks"
                    )
        elif task.get("lastStatus") == STOPPED:
            if last_record is None:
                last_record = print_final_lines(follower, sleep)
            live_release = last_record.get("live_release") if last_record else None
            return load_result(task, stack.container, live_release)
        else:
            seen = True
        sleep(poll_seconds)


def print_new_lines(follower: LogFollower) -> dict | None:
    """Print the lines that arrived since the last read; return the loader's last record if it came"""
    last_record = None
    for line in follower.read_new_lines():
        print(format_log_line(line), flush=True)
        record = parse_record(line)
        if record is not None and record.get("event") == RUN_COMPLETED_EVENT:
            last_record = record
    return last_record


def print_final_lines(
    follower: LogFollower, sleep: Callable[[float], None]
) -> dict | None:
    """Keep reading after the task stops until the loader's last record arrives, or give up"""
    for attempt in range(FINAL_LOG_POLLS):
        if attempt:
            sleep(FINAL_LOG_POLL_SECONDS)
        if last_record := print_new_lines(follower):
            return last_record
    return None


def stop_load(
    ecs: Any, cluster: str, task_arn: str, reason: str = CANCEL_REASON
) -> None:
    ecs.stop_task(cluster=cluster, task=task_arn, reason=reason)


def stop_after_losing_track(
    ecs: Any, cluster: str, task_arn: str, error: Exception
) -> str:
    """Stop a task ECS never showed, so a late start can't run unwatched"""
    try:
        stop_load(ecs, cluster, task_arn, reason=LOST_TRACK_REASON)
    except (BotoCoreError, ClientError) as stop_error:
        return (
            "Stopped following the data load, and it may still be running "
            f"(task {task_id(task_arn)}: {error}). Stopping it also failed: "
            f"{stop_error}. Ask a developer to stop it in the AWS console before you "
            "run it again."
        )
    return (
        f"Stopped following the data load (task {task_id(task_arn)}: {error}). "
        f"Asked AWS to stop it. Once it has stopped, choose '{RERUN_LABEL}'."
    )


def left_running_message(
    task_arn: str, error: Exception, stack: DataLoadStackOutputs
) -> str:
    return (
        f"This run lost contact with the data load (task {task_id(task_arn)}: "
        f"{error}), so it can't tell how it ends. The data load was left running, "
        "because stopping it partway could leave the site with mixed data. Its log "
        f"is in CloudWatch under {stack.log_group}. A new data load can't start "
        f"until this one finishes; if it failed, choose '{RERUN_LABEL}'."
    )


def failure_message(target: str, result: LoadResult) -> str:
    reasons = [
        (
            f"loader exit code {result.exit_code}"
            if result.exit_code is not None
            else "the loader never started or was killed"
        )
    ]
    reasons += [
        reason for reason in (result.stopped_reason, result.container_reason) if reason
    ]
    details = "; ".join(reasons)
    details = details[0].upper() + details[1:]
    load = f"The data load into {display_target(target)}"
    if result.live_release == PREVIOUS_RELEASE:
        outcome = (
            f"{load} failed. The site still shows the previous data release, "
            f"unchanged. Check the log for why, then choose '{RERUN_LABEL}'."
        )
    elif result.live_release == MIXED_RELEASE:
        outcome = (
            f"{load} failed partway through switching to the new release, so the "
            "site shows a mix of old and new data. Run the data load again soon."
        )
    else:
        outcome = (
            f"{load} failed before it reported where the data stands. Check the "
            "site before you run it again."
        )
    return f"{outcome} ({details}.)"


# TODO(EX-335): add the task's image and digest, since the data image's edge tag moves
def summary_lines(target: str, task_arn: str, result: LoadResult) -> list[str]:
    outcome = "data release loaded" if result.succeeded else "data load failed"
    lines = [f"- **{display_target(target)}**: {outcome}", f"- Task: `{task_arn}`"]
    if result.exit_code is None:
        lines.append("- The loader never started or was killed, so it has no exit code")
    else:
        lines.append(f"- Loader exit code: {result.exit_code}")
    if result.stopped_reason:
        lines.append(f"- Stopped reason: {result.stopped_reason}")
    if result.container_reason:
        lines.append(f"- Container reason: {result.container_reason}")
    return lines


def write_github_file(variable: str, text: str) -> None:
    path = os.getenv(variable)
    if path:
        with open(path, "a") as github_file:
            github_file.write(text)


def raise_keyboard_interrupt(signum: int, frame: Any) -> None:
    raise KeyboardInterrupt


def main() -> None:
    log_to_run_page()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--explorer", required=True)
    parser.add_argument("--environment", required=True)
    args = parser.parse_args()
    target = f"{args.explorer}/{args.environment}"

    region = os.getenv("AWS_REGION") or DEFAULT_REGION
    ecs = boto3.client("ecs", region_name=region)
    try:
        stack = read_stack_outputs(
            boto3.client("cloudformation", region_name=region),
            data_load_name(args.explorer, args.environment),
            target,
        )
        running = running_load_tasks(ecs, stack)
        if running:
            logger.info("Running data load tasks: %s", ", ".join(running))
            raise DataLoadError(
                f"Another data load for {display_target(target)} is still running "
                f"(task {', '.join(task_id(arn) for arn in running)}). The site's "
                "data wasn't changed. Run this again once that one finishes."
            )
        task_arn = start_load(
            ecs, stack, started_by=f"github-{os.getenv('GITHUB_RUN_ID', 'manual')}"
        )
    except (DataLoadError, BotoCoreError, ClientError) as error:
        print(error_annotation(DIDNT_START_TITLE, str(error)))
        raise SystemExit(str(error)) from error
    # A cancel before this line can't stop the task, but the next data load still won't start
    # while it runs.
    write_github_file("GITHUB_OUTPUT", f"task_arn={task_arn}\n")
    logger.info("Started %s", task_arn)

    # GitHub cancels a step with SIGINT, then SIGTERM.
    signal.signal(signal.SIGTERM, raise_keyboard_interrupt)
    follower = LogFollower(
        boto3.client("logs", region_name=region),
        stack.log_group,
        log_stream_name(stack, task_arn),
    )
    try:
        with workflow_commands_paused():
            result = follow_load(ecs, follower, stack, task_arn)
    except KeyboardInterrupt:
        stop_load(ecs, stack.cluster, task_arn)
        logger.warning(
            "Run cancelled. Asked AWS to stop the data load (task %s).",
            task_id(task_arn),
        )
        sys.exit(130)
    except DataLoadError as error:
        message = stop_after_losing_track(ecs, stack.cluster, task_arn, error)
        print(error_annotation(FAILED_TITLE, message))
        raise SystemExit(message) from error
    except (BotoCoreError, ClientError) as error:
        message = left_running_message(task_arn, error, stack)
        print(error_annotation(LOST_TRACK_TITLE, message))
        raise SystemExit(message) from error

    lines = summary_lines(target, task_arn, result)
    for line in lines:
        logger.info(line)
    write_github_file("GITHUB_STEP_SUMMARY", "\n".join(lines) + "\n")
    if not result.succeeded:
        print(error_annotation(FAILED_TITLE, failure_message(target, result)))
        sys.exit(1)


if __name__ == "__main__":
    main()
