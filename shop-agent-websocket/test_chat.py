import json
from queue import Empty, Queue
from tempfile import TemporaryDirectory
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from receiver import OwnerChat, PUBLIC_APP_ID, Status
from chat import digest

CODE = "a" * 32


def event(sender, content, identifier, *, app_id=PUBLIC_APP_ID,
          kind="message_from_bot_subscriber", message_fields=None, email=None):
    return SimpleNamespace(app_id=app_id, callback_id="", data={
        "event_type": kind, "event_id": identifier,
        "event": {"employee_code": sender, "email": email, "message": {
            "tag": "text", "text": {"plain_text": content},
            **(message_fields or {}),
        }},
    })


class FakeSeaTalk:
    def __init__(self):
        self.sent = Queue()

    def send_text(self, employee, reply):
        self.sent.put((employee, reply))


class OwnerChatTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.status = Status(Path(directory.name))
        self.api = FakeSeaTalk()
        self.histories = []
        self.contexts = []
        self.agent = OwnerChat(PUBLIC_APP_ID, "synthetic-secret", self.status, digest(CODE),
                               api=self.api, model=self.respond)
        self.agent.start()
        self.addCleanup(self.agent.close)

    def respond(self, history, context):
        self.histories.append(history)
        self.contexts.append(context)
        return "模拟 AI 回复"

    def bind(self):
        self.agent.event(event("owner", f"绑定 {CODE}", "bind"))
        return self.api.sent.get(timeout=2)

    def allow_guests(self, *emails):
        path = self.status.directory / "chat-allowlist.json"
        path.write_text(json.dumps([digest(email) for email in emails]), encoding="utf-8")
        path.chmod(0o600)
        return path

    def test_unbound_and_wrong_app_messages_cannot_bind(self):
        self.agent.event(event("other", "普通消息", "ordinary"))
        self.agent.event(event("other", f"绑定 {CODE}", "wrong-app", app_id="different"))
        self.agent.event(event("other", f"绑定 {CODE}", "group", kind="group-mention"))
        self.agent.event(event("other", "绑定 " + "b" * 32, "wrong-code"))
        self.assertFalse(self.status.data["owner_bound"])
        self.assertTrue(self.api.sent.empty())
        self.assertEqual(self.histories, [])

    def test_owner_binding_and_followup_only(self):
        peer, notice = self.bind()
        self.assertEqual(peer, "owner")
        self.assertIn("已绑定", notice)
        self.agent.event(event("other", f"绑定 {CODE}", "rebind"))
        self.agent.event(event("other", "另一位用户", "other"))
        self.agent.event(event("owner", "一号问题", "first"))
        self.agent.event(event("owner", "一号问题", "first"))
        self.assertEqual(self.api.sent.get(timeout=2), ("owner", "模拟 AI 回复"))
        self.agent.event(event("owner", "继续追问", "second"))
        self.assertEqual(self.api.sent.get(timeout=2), ("owner", "模拟 AI 回复"))
        with self.assertRaises(Empty):
            self.api.sent.get(timeout=0.1)
        self.assertEqual(self.histories[-1], [
            {"role": "user", "content": "一号问题"},
            {"role": "assistant", "content": "模拟 AI 回复"},
            {"role": "user", "content": "继续追问"},
        ])
        self.assertEqual(self.status.data["ai_replies"], 2)
        self.assertEqual(self.agent.owner_file.read_text().strip(), digest("owner"))
        self.assertNotIn("一号问题", (self.status.directory / "status.json").read_text())

    def test_expired_code_cannot_bind(self):
        self.agent.binding_deadline = 0
        self.agent.event(event("owner", f"绑定 {CODE}", "late"))
        self.assertFalse(self.status.data["owner_bound"])
        self.assertTrue(self.api.sent.empty())

    def test_restart_reuses_owner_without_another_binding_code(self):
        self.bind()
        self.agent.close()
        restarted = OwnerChat(PUBLIC_APP_ID, "synthetic-secret", self.status, None,
                              api=self.api, model=self.respond)
        restarted.start()
        self.addCleanup(restarted.close)
        restarted.event(event("owner", "再次问候", "following-restart"))
        self.assertEqual(self.api.sent.get(timeout=2), ("owner", "模拟 AI 回复"))

    def test_zoom_link_only_uses_the_owner_meeting_route(self):
        self.bind()
        url = "https://example.zoom.us/j/12345678901?pwd=synthetic"
        self.agent.zoom_jobs.poll = lambda: None
        with patch.object(self.agent.zoom_jobs, "handle", wraps=self.agent.zoom_jobs.handle) as handler:
            with patch.object(self.agent.zoom_jobs, "bridge") as bridge:
                bridge.return_value = {
                    "reply": "模拟受理",
                    "meeting_id": "link-" + digest("link")[:20],
                    "accepted": True,
                }
                self.agent.event(event("other", url, "other-owner"))
                self.agent.event(event("owner", url, "group", kind="group-mention"))
                self.agent.event(event("owner", url, "link"))
                self.agent.event(event("owner", url, "link"))
                self.assertEqual(self.api.sent.get(timeout=2), ("owner", "模拟受理"))
                handler.assert_called_once_with("owner", url, digest("link"), direct=True)
                bridge.assert_called_once()
        self.assertEqual(self.histories, [])

    def test_quoted_link_and_invite_text_do_not_trigger_a_zoom_join(self):
        self.bind()
        url = "https://example.zoom.us/j/12345678901?pwd=synthetic"
        self.agent.zoom_jobs.poll = lambda: None
        with patch.object(self.agent.zoom_jobs, "bridge") as bridge:
            self.agent.event(event("owner", url, "quote", message_fields={"quoted_message_id": "other"}))
            self.assertEqual(self.api.sent.get(timeout=2)[0], "owner")
            self.agent.event(event("owner", f"请整理链接 {url}", "copy"))
            self.assertEqual(self.api.sent.get(timeout=2)[0], "owner")
            bridge.assert_not_called()
        self.assertFalse(any("synthetic" in turn["content"]
                             for history in self.histories for turn in history))

    def test_authorized_guests_have_separate_chat_contexts(self):
        self.bind()
        first, second = "alice@example.test", "bea@example.test"
        self.allow_guests(first, second)
        for message in (
            event("owner", "机主消息", "owner-first"),
            event("guest-1", "甲的问题", "first", email=" ALICE@EXAMPLE.TEST "),
            event("guest-2", "乙的问题", "first", email=second),
            event("guest-1", "甲继续追问", "second", email=first),
            event("owner", "机主继续追问", "owner-second"),
        ):
            self.agent.event(message)
            self.assertEqual(self.api.sent.get(timeout=2)[0], message.data["event"]["employee_code"])
        turns = [[turn["content"] for turn in history if turn["role"] == "user"]
                 for history in self.histories]
        self.assertEqual(turns, [["机主消息"], ["甲的问题"], ["乙的问题"],
                                 ["甲的问题", "甲继续追问"], ["机主消息", "机主继续追问"]])
        self.assertEqual(self.contexts[0], self.contexts[-1])
        self.assertEqual(len(set(self.contexts[1:4])), 3)
        self.assertTrue(all(path != self.contexts[0] and not path.exists() for path in self.contexts[1:4]))

    def test_guest_requires_authenticated_email_and_a_direct_app_event(self):
        self.bind()
        allowed = "alice@example.test"
        path = self.allow_guests(allowed)
        for message in (
            event("guest", allowed, "body-claim", email="other@example.test"),
            event("guest", allowed, "missing-email"),
            event("guest", "消息", "invalid-email", email=[allowed]),
            event("guest", "消息", "wrong-app", email=allowed, app_id=""),
            event("guest", "消息", "group", email=allowed, message_fields={"group_id": "a-group"}),
            event("guest", "消息", "quote", email=allowed, message_fields={"quoted_message_id": "quote-1"}),
        ):
            self.agent.event(message)
        path.write_text(json.dumps([digest(allowed), "invalid-hash"]), encoding="utf-8")
        self.agent.event(event("guest", "消息", "corrupt-allowlist", email=allowed))
        path.unlink()
        self.agent.event(event("guest", "消息", "missing-allowlist", email=allowed))
        self.allow_guests(allowed)
        self.agent.event(event("guest", "有效私聊", "valid", email=allowed))
        self.assertEqual(self.api.sent.get(timeout=2), ("guest", "模拟 AI 回复"))
        self.assertEqual(self.histories, [[{"role": "user", "content": "有效私聊"}]])

    def test_guest_cannot_trigger_meeting_handlers_or_submit_zoom_links(self):
        self.bind()
        email = "alice@example.test"
        self.allow_guests(email)
        with patch.object(self.agent.zoom_jobs, "handle") as handler:
            self.agent.event(event("guest", "https://example.zoom.us/j/12345678901?pwd=secret", "join", email=email))
            self.agent.event(event("guest", "/会议 纪要 dummy", "minutes", email=email))
            for _ in range(2):
                recipient, reply = self.api.sent.get(timeout=2)
                self.assertEqual(recipient, "guest")
                self.assertIn("已绑定账号", reply)
            handler.assert_not_called()
        self.assertEqual(self.histories, [])


if __name__ == "__main__":
    unittest.main()
