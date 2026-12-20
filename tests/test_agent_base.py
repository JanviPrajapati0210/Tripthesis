import unittest
from types import SimpleNamespace
from unittest.mock import patch

from agents.base import call_agent


def response_with_content(content):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
    )


class CallAgentTests(unittest.TestCase):
    def test_uses_json_mode_and_accepts_markdown_fenced_object(self):
        with patch("agents.base.client") as mock_client:
            mock_client.chat.completions.create.return_value = response_with_content(
                '```json\n{"result": "ok"}\n```'
            )

            result = call_agent("Agent prompt", "Request", "Test")

        self.assertEqual(result, {"result": "ok"})
        kwargs = mock_client.chat.completions.create.call_args.kwargs
        self.assertEqual(kwargs["response_format"], {"type": "json_object"})
        self.assertIn("Do not include Markdown fences", kwargs["messages"][0]["content"])

    def test_extracts_object_surrounded_by_prose(self):
        with patch("agents.base.client") as mock_client:
            mock_client.chat.completions.create.return_value = response_with_content(
                'Here is the result:\n{"result": "ok"}\nDone.'
            )

            result = call_agent("Agent prompt", "Request", "Test")

        self.assertEqual(result, {"result": "ok"})
        self.assertEqual(mock_client.chat.completions.create.call_count, 1)

    def test_retries_malformed_json_once_with_more_tokens(self):
        with patch("agents.base.client") as mock_client:
            mock_client.chat.completions.create.side_effect = [
                response_with_content('{"result":'),
                response_with_content('{"result": "ok"}'),
            ]

            result = call_agent("Agent prompt", "Request", "Test")

        self.assertEqual(result, {"result": "ok"})
        self.assertEqual(mock_client.chat.completions.create.call_count, 2)
        first_call, second_call = mock_client.chat.completions.create.call_args_list
        self.assertEqual(first_call.kwargs["max_tokens"], 1024)
        self.assertEqual(second_call.kwargs["max_tokens"], 2048)
        self.assertEqual(second_call.kwargs["response_format"], {"type": "json_object"})

    def test_retries_empty_response(self):
        with patch("agents.base.client") as mock_client:
            mock_client.chat.completions.create.side_effect = [
                response_with_content(""),
                response_with_content('{"result": "ok"}'),
            ]

            result = call_agent("Agent prompt", "Request", "Test")

        self.assertEqual(result, {"result": "ok"})
        self.assertEqual(mock_client.chat.completions.create.call_count, 2)

    def test_rejects_valid_json_that_is_not_an_object(self):
        with patch("agents.base.client") as mock_client:
            mock_client.chat.completions.create.return_value = response_with_content(
                '["not", "an", "object"]'
            )

            result = call_agent("Agent prompt", "Request", "Test")

        self.assertIn("not an object", result["error"])
        self.assertEqual(mock_client.chat.completions.create.call_count, 2)
        self.assertNotIn("result", result)

    def test_reports_final_malformed_json_without_fabricating_data(self):
        with patch("agents.base.client") as mock_client:
            mock_client.chat.completions.create.return_value = response_with_content(
                '{"result":'
            )

            result = call_agent("Agent prompt", "Request", "Test")

        self.assertIn("malformed or truncated JSON", result["error"])
        self.assertEqual(mock_client.chat.completions.create.call_count, 2)
        self.assertNotIn("result", result)

    def test_handles_api_exceptions_without_exposing_provider_details(self):
        with patch("agents.base.client") as mock_client:
            mock_client.chat.completions.create.side_effect = RuntimeError("service unavailable")
            with self.assertLogs("agents.base", level="WARNING") as captured:
                result = call_agent("Agent prompt", "Request", "Test")

        self.assertEqual(result["error"], "Test agent could not reach the AI service")
        self.assertEqual(result["code"], "provider_unavailable")
        self.assertNotIn("details", result)
        self.assertNotIn("service unavailable", str(result))
        self.assertIn("agent=Test", captured.output[0])
        self.assertIn("RuntimeError", captured.output[0])
        self.assertEqual(mock_client.chat.completions.create.call_count, 1)


if __name__ == "__main__":
    unittest.main()
