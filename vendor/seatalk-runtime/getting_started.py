"""Bounded Hello World check using the official Getting Started API contracts."""

import hashlib
import json
import time
import urllib.request


class SeaTalkAPIError(ValueError):
    def __init__(self, code):
        super().__init__("SeaTalk did not confirm success")
        self.code = code


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


class GettingStartedReply:
    def __init__(self, app_id, app_secret, status):
        self.app_id = app_id
        self.app_secret = app_secret
        self.status = status
        self._token = ""
        self._expire = 0
        self._seen = set()
        self._http = urllib.request.build_opener(NoRedirect())

    def _request(self, path, body, token=""):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        request = urllib.request.Request("https://openapi.seatalk.io" + path,
                                         data=json.dumps(body).encode(), headers=headers, method="POST")
        with self._http.open(request, timeout=12) as response:
            payload = response.read(1024 * 1024 + 1)
        if len(payload) > 1024 * 1024:
            raise ValueError("response too large")
        result = json.loads(payload)
        if not isinstance(result, dict) or type(result.get("code")) is not int:
            raise ValueError("SeaTalk did not confirm success")
        if result["code"] != 0:
            raise SeaTalkAPIError(result["code"])
        return result

    def _access_token(self):
        if not self._token or self._expire <= time.time() + 60:
            result = self._request("/auth/app_access_token", {
                "app_id": self.app_id, "app_secret": self.app_secret,
            })
            token, expire = result.get("app_access_token"), result.get("expire")
            if not isinstance(token, str) or not token or not isinstance(expire, (int, float)):
                raise ValueError("invalid authentication response")
            self._token, self._expire = token, expire
        return self._token

    def send_text(self, employee_code, text):
        token = self._access_token()
        self._request("/messaging/v2/single_chat", {
            "employee_code": employee_code,
            "message": {"tag": "text", "text": {"format": 2, "content": text}},
        }, token)

    def send_group_text(self, group_id, text, *, quoted_message_id=None, thread_id=None, markdown=False):
        message = {"tag": "text", "text": {"format": 1 if markdown else 2, "content": text}}
        if quoted_message_id:
            message["quoted_message_id"] = quoted_message_id
        if thread_id:
            message["thread_id"] = thread_id
        receipt = self._request("/messaging/v2/group_chat", {"group_id": group_id, "message": message},
                                self._access_token())
        if not isinstance(receipt.get("message_id"), str) or not receipt["message_id"].strip():
            raise ValueError("SeaTalk did not return a message ID")

    def handle(self, event):
        data = event.data if isinstance(event.data, dict) else {}
        if data.get("event_type") != "message_from_bot_subscriber":
            return
        if event.app_id and event.app_id != self.app_id:
            return
        details = data.get("event", {})
        message = details.get("message", {}) if isinstance(details, dict) else {}
        text = message.get("text", {}) if isinstance(message, dict) else {}
        content = text.get("content", "") if isinstance(text, dict) else ""
        sender = details.get("employee_code") if isinstance(details, dict) else None
        if message.get("tag") != "text" or not isinstance(content, str):
            return
        if content.strip().lower() not in ("websocket-test", "连接测试") or not isinstance(sender, str) or not sender:
            return
        identifier = data.get("event_id") or event.callback_id
        if not identifier:
            return
        key = hashlib.sha256(str(identifier).encode()).hexdigest()
        if key in self._seen:
            return
        # Record an attempt before sending; an uncertain send is not retried automatically.
        self._seen.add(key)
        self.send_text(sender, "Hello World")
        self.status.update(hello_world_replies=self.status.data.get("hello_world_replies", 0) + 1,
                           test_reply_error=None)
