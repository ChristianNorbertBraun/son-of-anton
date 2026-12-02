"""Telegram messages for the moments of a flow that need the owner: a gate, a block, the end. Nothing in between."""
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from anton.flow import Action, Event
from anton.telegram import TelegramNotifier
from flow_rig import OWNER, Rig
from test_steps import write

URL = "https://github.com/example/repo/pull/{}"


class NoticeTests(Rig):
    def new_conductor(self):
        self.sent = getattr(self, "sent", [])
        conductor = super().new_conductor()
        conductor.notify = self.sent.append
        return conductor

    def report(self, state, text=None, flow=None):
        """One report action in the outbox of a flow at the merge gate, then the outbox runs."""
        flow = flow or self.quick_to_merge_gate()
        self.sent.clear()
        self.db.commit(flow, flow, [Action("report", {"state": state, "text": text})], Event("start"))
        self.conductor.run_outbox()
        return flow

    def test_the_merge_gate_sends_one_message(self):
        flow = self.quick_to_merge_gate()
        self.assertEqual(self.sent, [f"Ready to merge: example/repo#7 {URL.format(flow.pr)}"])

    def test_the_plan_gate_sends_one_message(self):
        flow = self.standard_to_plan_gate()
        self.assertEqual(self.sent, [f"Plan ready for review: example/repo#7 {URL.format(flow.pr)}\n"
                                     "Request changes to revise, Ready for review to start."])

    def test_done_sends_one_message(self):
        flow = self.quick_to_merge_gate()
        self.sent.clear()
        self.host.owner_merge(self.pr_ref())
        self.conductor.tick()
        self.assertEqual(self.flow().state, "done")
        self.assertEqual(self.sent, [f"Flow done: example/repo#7 {URL.format(flow.pr)}"])

    def test_cancelled_sends_one_message(self):
        flow = self.quick_to_merge_gate()
        self.sent.clear()
        self.db.add_command(flow.id, "cancel")
        self.settle()
        self.assertEqual(self.flow().state, "cancelled")
        self.assertEqual(self.sent, [f"Flow cancelled: example/repo#7 {URL.format(flow.pr)}"])

    def test_blocked_sends_the_reason_and_no_link_without_a_pull_request(self):
        self.tracker.owner_add("7")
        broken = [lambda work, n=n: write("broken", f"{n}\n")(work) for n in range(4)]
        self.settle(*broken)
        self.assertEqual(self.flow().state, "blocked")
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.sent[0].startswith("Flow blocked: example/repo#7: "), self.sent[0])
        self.assertIn("gates-failed", self.sent[0])
        self.assertNotIn("https://", self.sent[0])

    def test_blocked_with_a_pull_request_links_it(self):
        flow = self.report("blocked", "Blocked: the tests time out")
        self.assertEqual(self.sent, [f"Flow blocked: example/repo#7: the tests time out {URL.format(flow.pr)}"])

    def test_running_and_other_states_send_nothing(self):
        flow = self.report("running")
        self.report("approved", flow=flow)
        self.assertEqual(self.sent, [])

    def test_a_long_reason_is_cut_and_flattened(self):
        self.report("blocked", "Blocked: " + "line\n" * 500)
        self.assertNotIn("\n", self.sent[0])
        self.assertLess(len(self.sent[0]), 400)

    def test_a_reason_with_a_secret_is_withheld(self):
        (self.conf / "some-token").write_text("a-very-long-stored-secret-value\n")
        flow = self.report("blocked", "Blocked: it printed a-very-long-stored-secret-value")
        self.assertEqual(self.sent, [f"Flow blocked: example/repo#7: reason withheld {URL.format(flow.pr)}"])

    def test_a_reason_with_a_private_string_is_withheld(self):
        self.repo = replace(self.repo, private_check=True)
        self.settings.repos["example/repo"] = self.repo
        (self.conf / "private-strings").write_text("owner@example.org\n")
        self.report("blocked", "Blocked: mail owner@example.org")
        self.assertEqual(len(self.sent), 1)
        self.assertIn("reason withheld", self.sent[0])
        self.assertNotIn("owner@example.org", self.sent[0])

    def test_mentions_in_a_reason_are_neutralised(self):
        self.report("blocked", "Blocked: ask @someone about #12")
        self.assertNotIn("@someone", self.sent[0])
        self.assertNotIn("#12", self.sent[0])

    def test_a_replayed_action_sends_once(self):
        flow = self.quick_to_merge_gate()
        self.sent.clear()
        self.db.commit(flow, flow, [Action("report", {"state": "done"})], Event("start"))
        action = self.db.due()[0]
        with mock.patch.object(self.db, "finish"):  # a crash before the action was marked finished
            self.conductor.run_outbox()
        self.assertEqual(self.db.due()[0].id, action.id)
        self.conductor = self.new_conductor()
        self.conductor.run_outbox()
        self.assertEqual(self.db.due(), [])
        self.assertEqual(len(self.sent), 1)

    def test_a_failing_report_on_github_does_not_send_again_on_retry(self):
        flow = self.quick_to_merge_gate()
        self.sent.clear()
        self.db.commit(flow, flow, [Action("report", {"state": "done"})], Event("start"))
        with mock.patch.object(self.tracker, "report", side_effect=RuntimeError("GitHub API: 422 no")):
            self.conductor.run_outbox()
        self.now += 10_000
        self.conductor.run_outbox()
        self.assertEqual(self.db.due(), [])
        self.assertEqual(len(self.sent), 1)

    def test_a_send_error_changes_nothing_and_is_not_retried(self):
        calls = []

        def boom(text):
            calls.append(text)
            raise RuntimeError("telegram send failed: HTTP 500")

        self.conductor.notify = boom
        self.tracker.owner_add("7")
        self.settle(write("new.txt"), '{"findings": []}')
        self.assertEqual(self.flow().state, "awaiting-gate:merge")
        self.assertEqual(self.tracker.state_of("7"), "pr")
        self.assertEqual(len(calls), 1)
        self.assertTrue(any("chat message failed" in line and "HTTP 500" in line for line in self.logged))
        self.host.owner_merge(self.pr_ref())
        self.conductor.tick()
        self.assertEqual(self.flow().state, "done")
        self.assertEqual(len(calls), 2)

    def test_without_a_notifier_the_report_works_as_before(self):
        self.conductor.notify = None
        flow = self.report("blocked", "Blocked: x")
        self.assertEqual(self.sent, [])
        self.assertEqual(self.tracker.state_of("7"), "blocked")
        self.assertIn("Blocked: x", self.tracker.comments("7")[-1])
        self.assertIsNotNone(flow)


class MessageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conf, self.sent = Path(tmp.name), []
        self.notifier = TelegramNotifier(self.conf, send=lambda *args: self.sent.append(args))

    def test_no_files_no_send(self):
        self.notifier.message("Ready to merge: x")
        self.assertEqual(self.sent, [])

    def test_one_file_no_send(self):
        (self.conf / "telegram-token").write_text("123:abc\n")
        self.notifier.message("Ready to merge: x")
        self.assertEqual(self.sent, [])

    def test_with_both_files_it_sends_to_the_chat(self):
        (self.conf / "telegram-token").write_text("123:abc\n")
        (self.conf / "telegram-chat").write_text("42\n")
        self.notifier.message("Ready to merge: x")
        self.assertEqual(self.sent, [("123:abc", "42", "Ready to merge: x")])


if __name__ == "__main__":
    unittest.main()
