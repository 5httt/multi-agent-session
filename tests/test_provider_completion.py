import io
import json
import threading
import unittest
from email.message import Message
from unittest.mock import patch

from backend.agents import model_providers


class ProviderCompletionTests(unittest.TestCase):
    def generate(self, events, *, stream, protocol="anthropic"):
        payload = ("".join("data: " + json.dumps(e) + "\n\n" for e in events)
                   if stream else json.dumps(events[0]))
        response = io.BytesIO(payload.encode())
        response.headers = Message()
        response.headers["Content-Type"] = "text/event-stream" if stream else "application/json"
        notices = []
        with patch.object(model_providers, "http", return_value=response):
            result = model_providers.generate(
                {"protocol": protocol, "base_url": "https://provider.invalid"},
                {"model": "fixture", "stream": stream}, "test", lambda *e: notices.append(e),
                threading.Event())
        return result, notices

    def anthropic(self, reason, stream):
        if not stream:
            return [{"type": "message", "model": "fixture", "stop_reason": reason,
                     "content": [{"type": "text", "text": "answer"}],
                     "usage": {"input_tokens": 7, "output_tokens": 3}}]
        return [
            {"type": "message_start", "message": {"model": "fixture", "usage": {"input_tokens": 7}}},
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "answer"}},
            {"type": "message_delta", "delta": {"stop_reason": reason}, "usage": {"output_tokens": 3}},
            {"type": "message_stop"},
        ]

    def test_anthropic_incomplete_reason_cannot_complete(self):
        for stream in (False, True):
            for reason in ("max_tokens", "tool_use", "pause_turn"):
                with self.subTest(stream=stream, reason=reason):
                    with self.assertRaisesRegex(ValueError, reason):
                        self.generate(self.anthropic(reason, stream), stream=stream)

    def test_anthropic_success_keeps_text_and_final_usage(self):
        for stream in (False, True):
            for reason in ("end_turn", "stop_sequence"):
                with self.subTest(stream=stream, reason=reason):
                    result, notices = self.generate(self.anthropic(reason, stream), stream=stream)
                    self.assertEqual(result, ("answer", None))
                    self.assertIn(("model", "fixture"), notices)
                    self.assertIn(("usage", {"input_tokens": 7, "output_tokens": 3}), notices)

    def test_anthropic_stream_needs_reason_and_terminal_event(self):
        events = self.anthropic("end_turn", True)
        for incomplete in (events[:-1], events[:2] + events[-1:]):
            with self.subTest(events=incomplete):
                with self.assertRaisesRegex(ValueError, "完整结束"):
                    self.generate(incomplete, stream=True)

    def test_other_providers_still_reject_truncation(self):
        for protocol, event in (
            ("openai_compatible", {"choices": [{"message": {"content": "partial"}, "finish_reason": "length"}]}),
            ("gemini_api", {"candidates": [{"content": {"parts": [{"text": "partial"}]}, "finishReason": "MAX_TOKENS"}]}),
            ("ollama", {"message": {"content": "partial"}, "done": True, "done_reason": "length"}),
        ):
            with self.subTest(protocol=protocol):
                with self.assertRaisesRegex(ValueError, "完整结束"):
                    self.generate([event], stream=False, protocol=protocol)

    def test_json_sse_event_can_span_multiple_data_lines(self):
        response = io.BytesIO(b': heartbeat\r\nevent: message\r\ndata: {"choices": [\r\n'
                              b'data: {"delta": {"content":"answer"}, "finish_reason":"stop"}]}\r\n\r\n'
                              b'data: [DONE]\r\n\r\n')
        response.headers = Message()
        response.headers["Content-Type"] = "text/event-stream"
        with patch.object(model_providers, "http", return_value=response):
            self.assertEqual(model_providers.generate(
                {"protocol": "openai_compatible", "base_url": "https://provider.invalid"},
                {}, "test", lambda *_: None, threading.Event()), ("answer", None))

    def test_webhook_forwards_custom_body_and_preserves_delivery_fields(self):
        provider = {"protocol": "webhook", "extra_body": {"mode": "base", "locale": "en"}}
        _, body = model_providers.request_body(provider, {"extra_body": {"locale": "zh"}}, "task")
        self.assertEqual((body["prompt"], body.get("mode"), body.get("locale")), ("task", "base", "zh"))
        for field in ("prompt", "session_id", "effort", "model"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                model_providers.request_body(provider, {"extra_body": {field: "replacement"}}, "task")
