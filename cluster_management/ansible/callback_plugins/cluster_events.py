"""Store the controller's Ansible host events as JSON lines."""

from __future__ import annotations

import json
import os

from ansible.executor.task_result import TaskResult
from ansible.plugins.callback import CallbackBase

CALLBACK_VERSION = 2.0
CALLBACK_TYPE = "aggregate"
CALLBACK_NAME = "cluster_events"
CALLBACK_NEEDS_ENABLED = True


class CallbackModule(CallbackBase):
    CALLBACK_VERSION = CALLBACK_VERSION
    CALLBACK_TYPE = CALLBACK_TYPE
    CALLBACK_NAME = CALLBACK_NAME
    CALLBACK_NEEDS_ENABLED = CALLBACK_NEEDS_ENABLED

    def write_event(self, result: TaskResult, status: str) -> None:
        values = result._result
        is_redacted = values.get("_ansible_no_log", False) or result._task.no_log
        stdout = "" if is_redacted else values.get("stdout", "")
        stderr = "" if is_redacted else values.get("stderr") or values.get("msg", "")
        if status == "ok" and "stderr" not in values:
            stderr = ""
        event = {
            "host": result._host.get_name(),
            "task": result._task.get_name(),
            "status": status,
            "phase": os.environ["DGX_CLUSTER_PHASE"],
            "rc": None if is_redacted else values.get("rc"),
            "stdout": str(stdout),
            "stderr": str(stderr),
        }
        with open(os.environ["DGX_CLUSTER_EVENT_FILE"], "a", encoding="utf-8") as stream:
            stream.write(json.dumps(event) + "\n")

    def v2_runner_on_ok(self, result: TaskResult) -> None:
        self.write_event(result, "ok")

    def v2_runner_on_failed(self, result: TaskResult, ignore_errors: bool = False) -> None:
        self.write_event(result, "ignored" if ignore_errors else "failed")

    def v2_runner_on_unreachable(self, result: TaskResult) -> None:
        self.write_event(result, "unreachable")

    def v2_runner_on_skipped(self, result: TaskResult) -> None:
        self.write_event(result, "skipped")

    def v2_runner_retry(self, result: TaskResult) -> None:
        self.write_event(result, "retry")
