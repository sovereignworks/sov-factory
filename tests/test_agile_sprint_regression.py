"""Run with python3 -W error -m unittest discover -s tests -p test_agile_sprint_regression.py.

Findings: updated listing shapes, link evidence, status attribution, and goal
precedence have offline regression coverage below. Tests, scrub_gate, and
size_gate were not executed in this read lane; no live services were contacted.
"""

from __future__ import annotations

import dataclasses
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sov_factory.agile_sprint import (
    AgileClient,
    AgileError,
    load_sprint_plans,
    make_agile_story_runner,
    run_agile_sprints,
)
from sov_factory.sprint_chain import SprintHealthGate


def healthy(_sprint_id):
    return {
        "critical_alerts": 0,
        "ratchet_regressed": False,
        "unverified_rollback": False,
    }


def completed(story_id):
    return {
        "status": "completed",
        "pr_url": f"https://code.invalid/pulls/{story_id}",
        "merged_sha": "a" * 40,
    }


@dataclasses.dataclass(frozen=True)
class ProgramStub:
    label: str = "test-program"


class FakeAgileClient(AgileClient):
    def __init__(self, sprints=None):
        self.sprints = sprints if sprints is not None else {
            "sprint-a": {
                "sprint_id": "sprint-a",
                "goal": "First sprint",
                "status": "running",
                "story_ids": ["story-a", "story-b"],
            },
            "sprint-b": {
                "id": "sprint-b",
                "title": "Second sprint",
                "status": "planned",
                "stories": [{"id": "story-c"}],
            },
        }
        self.calls = []
        self.transitions = {}
        self.links = {}

    def call(self, tool, args):
        self.calls.append((tool, dict(args)))
        if tool == "agile_list_sprints":
            assert args == {}
            return [dict(sprint) for sprint in self.sprints.values()]
        if tool == "agile_view_sprint":
            return dict(self.sprints[args["sprint_id"]])
        if tool == "agile_view_story":
            return {"story_id": args["story_id"], "description": "Story context"}
        if tool == "agile_set_story_status":
            assert set(args) == {"story_id", "status", "by", "reason"}
            self.transitions.setdefault(args["story_id"], []).append(args["status"])
            return {"ok": True}
        if tool == "agile_link_story":
            assert {"story_id", "call_id", "note"} <= set(args)
            assert set(args) <= {"story_id", "call_id", "note", "candidate_branch"}
            self.links.setdefault(args["story_id"], []).append(dict(args))
            return {"ok": True}
        raise AssertionError(f"Unexpected tool: {tool}")


class AgileClientTests(unittest.TestCase):
    def child_command(self, source, captured=None):
        real_popen = subprocess.Popen

        def launch(argv, **options):
            if captured is not None:
                captured.append((list(argv), dict(options)))
            return real_popen([sys.executable, "-c", source, *argv[1:]], **options)

        return mock.patch(
            "sov_factory.agile_sprint.subprocess.Popen", side_effect=launch,
        )

    def test_environment_is_scrubbed_and_arguments_are_json(self):
        source = (
            "import json, os, sys\n"
            "print(json.dumps({'env': dict(os.environ), 'argv': sys.argv[1:]}))\n"
        )
        captured = []
        injected = {
            "SOV_ENV": "test-only",
            "SOV_TEST_SECRET": "dummy",
            "OTHER_TEST_VALUE": "dummy",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
        }
        allowed = {
            "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL",
            "XDG_RUNTIME_DIR", "TMPDIR",
        }
        with mock.patch.dict(os.environ, injected):
            expected = {key: os.environ[key] for key in allowed if key in os.environ}
            with self.child_command(source, captured):
                result = AgileClient(Path("agile-test")).call(
                    "agile_view_story", {"story_id": "story-a"},
                )
        self.assertEqual(result["env"], expected)
        self.assertNotIn("SOV_ENV", result["env"])
        self.assertFalse(any(key.startswith("SOV_") for key in result["env"]))
        self.assertEqual(result["argv"][0], "agile_view_story")
        self.assertEqual(json.loads(result["argv"][1]), {"story_id": "story-a"})
        self.assertEqual(captured[0][1]["env"], expected)
        self.assertIs(captured[0][1]["shell"], False)

    def test_nonzero_exit_raises_agile_error(self):
        with self.child_command("import sys\nsys.exit(7)\n"):
            with self.assertRaisesRegex(AgileError, "code 7"):
                AgileClient("agile-test").call("test", {})

    def test_invalid_json_raises_agile_error(self):
        with self.child_command("print('invalid JSON')\n"):
            with self.assertRaises(AgileError):
                AgileClient("agile-test").call("test", {})

    def test_timeout_kills_and_reaps_child(self):
        with self.child_command("import time\ntime.sleep(30)\n"):
            with self.assertRaisesRegex(AgileError, "TimeoutExpired"):
                AgileClient("agile-test", timeout_s=0.1).call("test", {})

    def test_stdout_limit(self):
        source = "import sys\nsys.stdout.write('x' * (2 * 1024 * 1024 + 1))\n"
        with self.child_command(source):
            with self.assertRaisesRegex(AgileError, "exceeded 2 MiB"):
                AgileClient("agile-test").call("test", {})

    def test_exact_stdout_limit_is_allowed(self):
        source = (
            "import json, sys\n"
            "sys.stdout.write(json.dumps('x' * (2 * 1024 * 1024 - 2)))\n"
        )
        with self.child_command(source):
            result = AgileClient("agile-test").call("test", {})
        self.assertEqual(len(result), 2 * 1024 * 1024 - 2)

    def test_accepted_is_rejected_without_invoking_command(self):
        client = AgileClient("agile-test")
        with mock.patch.object(client, "call") as call:
            for status in ("accepted", " ACCEPTED "):
                with self.subTest(status=status):
                    with self.assertRaises(ValueError):
                        client.set_story_status("story-a", status, "Forbidden")
            call.assert_not_called()

    def test_invalid_timeouts(self):
        for value in (0, -1, float("inf"), float("nan")):
            with self.subTest(timeout=value):
                with self.assertRaises(ValueError):
                    AgileClient("agile-test", timeout_s=value)

    def test_listing_shapes_and_client_side_status_filter(self):
        client = AgileClient("agile-test")
        sprints = [
            {"sprint_id": "a", "status": "running"},
            {"sprint_id": "b", "status": "finished"},
            {"sprint_id": "c", "status": "planned"},
        ]
        for response in (sprints, {"sprints": sprints}):
            with self.subTest(response=response):
                with mock.patch.object(client, "call", return_value=response) as call:
                    self.assertEqual(client.list_sprints(), sprints)
                    self.assertEqual(client.list_sprints("running"), sprints[:1])
                    self.assertEqual(client.list_sprints("missing"), [])
                self.assertEqual(call.call_args_list, [
                    mock.call("agile_list_sprints", {}) for _ in range(3)
                ])

    def test_tool_names_and_argument_shapes(self):
        client = AgileClient("agile-test")
        with mock.patch.object(client, "call", return_value={}) as call:
            client.list_sprints()
            client.list_sprints("running")
            client.view_sprint("sprint-a")
            client.view_story("story-a")
            client.set_story_status("story-a", "review", "Ready")
            client.set_story_status("story-a", "blocked", "Waiting", by="tester")
            client.link_story("story-a", "Evidence")
            client.link_story(
                "story-a", "Merged", call_id="factory-run",
                candidate_branch="candidate/a", pr_url="/pull/1", sha="a" * 40,
            )
        self.assertEqual(call.call_args_list, [
            mock.call("agile_list_sprints", {}),
            mock.call("agile_list_sprints", {}),
            mock.call("agile_view_sprint", {"sprint_id": "sprint-a"}),
            mock.call("agile_view_story", {"story_id": "story-a"}),
            mock.call("agile_set_story_status", {
                "story_id": "story-a", "status": "review",
                "by": "sov-factory", "reason": "Ready",
            }),
            mock.call("agile_set_story_status", {
                "story_id": "story-a", "status": "blocked",
                "by": "tester", "reason": "Waiting",
            }),
            mock.call("agile_link_story", {
                "story_id": "story-a", "call_id": "sov-factory", "note": "Evidence",
            }),
            mock.call("agile_link_story", {
                "story_id": "story-a", "call_id": "factory-run",
                "candidate_branch": "candidate/a",
                "note": "Merged\nPR: /pull/1\nSHA: " + "a" * 40,
            }),
        ])

    def test_link_evidence_is_appended_once_without_blank_prefix(self):
        client = AgileClient("agile-test")
        url, sha = "/pull/1", "a" * 40
        cases = [
            ("", f"PR: {url}\nSHA: {sha}"),
            (f"PR: {url}", f"PR: {url}\nSHA: {sha}"),
            (f"SHA: {sha}", f"SHA: {sha}\nPR: {url}"),
            (f"PR: {url}. Merged SHA: {sha}.",
             f"PR: {url}. Merged SHA: {sha}."),
            ("Evidence   \n", f"Evidence\nPR: {url}\nSHA: {sha}"),
        ]
        for note, expected in cases:
            with self.subTest(note=note):
                with mock.patch.object(client, "call") as call:
                    client.link_story("story-a", note, pr_url=url, sha=sha)
                call.assert_called_once_with("agile_link_story", {
                    "story_id": "story-a", "call_id": "sov-factory",
                    "note": expected,
                })


class SprintPlanTests(unittest.TestCase):
    def client(self):
        return FakeAgileClient({
            "planned": {
                "id": "planned", "status": "planned", "title": "Planned",
                "stories": [
                    {"id": "story-c"}, {"story_id": "story-d"}, "story-e",
                    {"id": "archived-a", "archived": True},
                    {"id": "archived-b", "status": "archived"},
                    {"id": "archived-c", "is_archived": True},
                    {"id": "archived-d", "archived_at": "2026-01-01"},
                    None, {}, "story-c",
                ],
            },
            "finished": {
                "id": "finished", "status": "finished", "story_ids": ["story-f"],
            },
            "running": {
                "sprint_id": "running", "status": "running", "title": "Running",
                "story_ids": ["story-b", "", None, "story-a", "gone", "story-b"],
                "stories": [{"id": "gone", "archived": True}],
            },
            "empty": {"id": "empty", "status": "running", "stories": []},
        })

    def test_shapes_status_filtering_and_order(self):
        client = self.client()
        plans = load_sprint_plans(client)
        self.assertEqual([plan.sprint_id for plan in plans], ["running", "planned"])
        self.assertEqual(plans[0].story_ids, ("story-b", "story-a"))
        self.assertEqual(plans[1].story_ids, ("story-c", "story-d", "story-e"))
        self.assertEqual([plan.title for plan in plans], ["Running", "Planned"])
        listed = [
            args for tool, args in client.calls if tool == "agile_list_sprints"
        ]
        self.assertEqual(listed, [{}, {}])

    def test_requested_ids_preserve_order_and_skip_empty_sprints(self):
        client = self.client()
        plans = load_sprint_plans(
            client, sprint_ids=["planned", "empty", "finished", "planned"],
        )
        self.assertEqual([plan.sprint_id for plan in plans], ["planned", "finished"])
        self.assertEqual(plans[1].story_ids, ("story-f",))
        self.assertFalse(any(
            tool == "agile_list_sprints" for tool, _args in client.calls
        ))

    def test_goal_title_name_and_identifier_precedence(self):
        for fields, expected in [
            ({"goal": "Goal", "title": "Title", "name": "Name"}, "Goal"),
            ({"goal": "", "title": "Title", "name": "Name"}, "Title"),
            ({"goal": None, "title": "", "name": "Name"}, "Name"),
            ({"goal": "", "title": None, "name": ""}, "sprint-a"),
        ]:
            with self.subTest(fields=fields):
                client = FakeAgileClient({"sprint-a": {
                    **fields, "story_ids": ["story-a"],
                }})
                plans = load_sprint_plans(client, sprint_ids=["sprint-a"])
                self.assertEqual(plans[0].title, expected)
                self.assertEqual(plans[0].story_ids, ("story-a",))

    def test_custom_statuses(self):
        plans = load_sprint_plans(self.client(), statuses=("finished",))
        self.assertEqual([plan.sprint_id for plan in plans], ["finished"])

    def test_status_filter_is_enforced_if_listing_ignores_filter(self):
        client = self.client()
        with mock.patch.object(
            client, "list_sprints", return_value=list(client.sprints.values()),
        ):
            plans = load_sprint_plans(client)
        self.assertEqual([plan.sprint_id for plan in plans], ["planned", "running"])

    def test_empty_selection_does_not_list_sprints(self):
        client = self.client()
        self.assertEqual(load_sprint_plans(client, sprint_ids=[]), [])
        self.assertEqual(client.calls, [])


class StoryRunnerTests(unittest.TestCase):
    def test_context_and_status_precede_inner_call(self):
        client = FakeAgileClient()
        config = ProgramStub()

        def inner(sprint_id, story_id, *, story, rotation_index, program_config):
            self.assertEqual(client.transitions[story_id], ["in_progress"])
            self.assertEqual(story["story_id"], story_id)
            self.assertEqual(sprint_id, "sprint-a")
            self.assertEqual(rotation_index, 4)
            self.assertIs(program_config, config)
            return completed(story_id)

        result = make_agile_story_runner(client, inner)(
            "sprint-a", "story-a", rotation_index=4, program_config=config,
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(client.transitions["story-a"], ["in_progress", "review"])
        self.assertEqual(client.calls[0][0], "agile_view_story")
        self.assertEqual(client.calls[1][0], "agile_set_story_status")

    def test_optional_keywords_are_only_passed_when_bindable(self):
        client = FakeAgileClient()
        observed = []
        config = ProgramStub()

        def inner(sprint_id, story_id, /, *, rotation_index, program_config):
            observed.append((sprint_id, story_id, rotation_index, program_config))
            return {"status": "ok"}

        result = make_agile_story_runner(client, inner)(
            "sprint-a", "story-a", rotation_index=2,
            program_config=config, op_key="test-operation",
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(observed, [("sprint-a", "story-a", 2, config)])

    def test_positional_only_story_is_not_supplied_as_keyword(self):
        client = FakeAgileClient()
        observed = []

        def inner(sprint_id, story_id, story=None, /, **kwargs):
            observed.append((story, kwargs))
            return {"ok": True}

        result = make_agile_story_runner(client, inner)(
            "sprint-a", "story-a", rotation_index=3, op_key="test-operation",
        )
        self.assertTrue(result["ok"])
        self.assertEqual(observed, [
            (None, {"rotation_index": 3, "op_key": "test-operation"}),
        ])

    def test_minimal_inner_signature(self):
        client = FakeAgileClient()

        def inner(sprint_id, story_id):
            return completed(story_id)

        result = make_agile_story_runner(client, inner)(
            "sprint-a", "story-a", rotation_index=3, program_config=ProgramStub(),
        )
        self.assertEqual(result["status"], "completed")

    def test_inner_exception_is_not_retried(self):
        client = FakeAgileClient()
        inner = mock.Mock(side_effect=TypeError("Runner failed"))
        result = make_agile_story_runner(client, inner)("sprint-a", "story-a")
        self.assertEqual(inner.call_count, 1)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "Runner failed")
        self.assertEqual(client.transitions["story-a"], ["in_progress", "blocked"])
        self.assertIn("Runner failed", client.links["story-a"][0]["note"])

    def test_tracking_failure_returns_failed_and_attempts_blocked_status(self):
        client = FakeAgileClient()
        inner = mock.Mock(return_value=completed("story-a"))
        with mock.patch.object(
            client, "link_story", side_effect=AgileError("Tracking unavailable"),
        ):
            result = make_agile_story_runner(client, inner)("sprint-a", "story-a")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["tracking_error"], "Tracking unavailable")
        self.assertEqual(client.transitions["story-a"], ["in_progress", "blocked"])

    def test_blocked_update_failure_does_not_escape(self):
        client = FakeAgileClient()
        inner = mock.Mock(return_value={"status": "blocked", "reason": "Needs input"})
        with mock.patch.object(
            client, "set_story_status",
            side_effect=[{"ok": True}, AgileError("Update unavailable")],
        ):
            result = make_agile_story_runner(client, inner)("sprint-a", "story-a")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["tracking_error"], "Update unavailable")
        self.assertIn("Needs input", client.links["story-a"][0]["note"])


class SprintChainIntegrationTests(unittest.TestCase):
    def assert_real_sqlite_database(self, db_path):
        self.assertTrue(db_path.is_file())
        connection = sqlite3.connect(db_path)
        try:
            tables = connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'",
            ).fetchall()
        finally:
            connection.close()
        self.assertTrue(tables)

    def test_two_sprints_link_evidence_and_advance_rotation(self):
        client = FakeAgileClient()
        config = ProgramStub()
        observed, health_calls = [], []

        def inner(sprint_id, story_id, *, story, rotation_index, program_config):
            self.assertEqual(client.transitions[story_id], ["in_progress"])
            self.assertEqual(story["story_id"], story_id)
            self.assertIs(program_config, config)
            observed.append((sprint_id, story_id, rotation_index))
            return completed(story_id)

        def health(sprint_id):
            health_calls.append(sprint_id)
            return healthy(sprint_id)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db_path = root / "chain.sqlite3"
            with mock.patch(
                "sov_factory.sprint_chain.program_config.load_program_config",
                return_value=config,
            ) as load_config:
                result = run_agile_sprints(
                    client, db_path=db_path, run_id="successful-chain",
                    inner_run_story=inner, health_check=health,
                    gate=SprintHealthGate(), program_root=root,
                )
            self.assert_real_sqlite_database(db_path)
            load_config.assert_called_once_with(root)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["completed_sprints"], ["sprint-a", "sprint-b"])
        self.assertEqual(observed, [
            ("sprint-a", "story-a", 0),
            ("sprint-a", "story-b", 1),
            ("sprint-b", "story-c", 2),
        ])
        self.assertEqual(health_calls, ["sprint-a", "sprint-b"])
        for story_id in ("story-a", "story-b", "story-c"):
            self.assertEqual(client.transitions[story_id], ["in_progress", "review"])
            link = client.links[story_id][0]
            evidence = completed(story_id)
            self.assertEqual(set(link), {"story_id", "call_id", "note"})
            self.assertEqual(link["call_id"], "sov-factory")
            self.assertEqual(link["note"].count(evidence["pr_url"]), 1)
            self.assertEqual(link["note"].count(evidence["merged_sha"]), 1)
            self.assertNotIn("accepted", client.transitions[story_id])

    def test_failure_blocks_second_sprint(self):
        for outcome in ("failed", "blocked", "exception"):
            with self.subTest(outcome=outcome):
                self.check_halted_chain(outcome)

    def check_halted_chain(self, outcome):
        client = FakeAgileClient()
        observed, health_calls = [], []

        def inner(sprint_id, story_id, *, rotation_index):
            observed.append((sprint_id, story_id, rotation_index))
            if story_id != "story-a":
                return completed(story_id)
            if outcome == "exception":
                raise RuntimeError("Synthetic story failure")
            return {"status": outcome, "reason": "Synthetic story failure"}

        def health(sprint_id):
            health_calls.append(sprint_id)
            return healthy(sprint_id)

        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "chain.sqlite3"
            result = run_agile_sprints(
                client, db_path=db_path, run_id=f"halted-{outcome}",
                inner_run_story=inner, health_check=health,
            )
            self.assert_real_sqlite_database(db_path)
        self.assertEqual(result["status"], "halted")
        self.assertEqual(result["halted_after_sprint"], "sprint-a")
        self.assertEqual(result["skipped_sprints"], ["sprint-b"])
        self.assertEqual(result["completed_sprints"], [])
        self.assertEqual(result["sprint_results"], [
            {"sprint_id": "sprint-a", "failed_stories": 1},
        ])
        self.assertIn("failed_stories exceeds gate", result["blockers"])
        self.assertEqual(observed, [
            ("sprint-a", "story-a", 0), ("sprint-a", "story-b", 1),
        ])
        self.assertEqual(health_calls, ["sprint-a"])
        self.assertEqual(client.transitions["story-a"], ["in_progress", "blocked"])
        self.assertEqual(client.transitions["story-b"], ["in_progress", "review"])
        self.assertNotIn("story-c", client.transitions)
        self.assertNotIn("story-c", client.links)
        self.assertIn("Synthetic story failure", client.links["story-a"][0]["note"])
        for transitions in client.transitions.values():
            self.assertNotIn("accepted", transitions)

    def test_empty_selection_fails_before_creating_database(self):
        client = FakeAgileClient({})
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "unused.sqlite3"
            with self.assertRaisesRegex(ValueError, "No nonempty Agile sprints"):
                run_agile_sprints(
                    client, db_path=db_path, run_id="empty-chain",
                    inner_run_story=mock.Mock(), health_check=healthy,
                )
            self.assertFalse(db_path.exists())


if __name__ == "__main__":
    unittest.main()
