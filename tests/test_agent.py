import json
import unittest
import uuid

from pydantic import ValidationError

from nimbusdesk.agent.contracts import AgentState, MessageBody, ToolCall
from nimbusdesk.agent.provider import ModelResponse, Usage, response_text
from nimbusdesk.agent.tools import SCHEMAS, definitions


class AgentContractTests(unittest.TestCase):
    def test_messages_cannot_override_trusted_context_or_graph_state(self) -> None:
        for field in (
            "user_id",
            "tenant_id",
            "namespace",
            "thread_id",
            "checkpoint_id",
            "expected_answer",
            "tools",
            "model",
        ):
            with self.subTest(field=field), self.assertRaises(ValidationError):
                MessageBody.model_validate({"text": "New message", field: "forged"})
        for value in (True, None, [], {}, " "):
            with self.assertRaises(ValidationError):
                MessageBody.model_validate({"text": value})

    def test_tool_schemas_are_strict_and_catalog_is_data_driven(self) -> None:
        service = uuid.uuid4().hex
        schema = definitions([service])
        self.assertEqual({tool["name"] for tool in schema}, set(SCHEMAS))
        for tool in schema:
            parameters = tool["parameters"]
            self.assertFalse(parameters["additionalProperties"])
            self.assertNotIn("tenant_id", parameters.get("properties", {}))
        status = next(tool for tool in schema if tool["name"] == "get_service_status")
        self.assertEqual(status["parameters"]["properties"]["service_id"]["enum"], [service])

    def test_provider_usage_does_not_double_count_reasoning_or_cache(self) -> None:
        usage = Usage(
            input_tokens=100,
            output_tokens=30,
            input_tokens_details={"cached_tokens": 40},
            output_tokens_details={"reasoning_tokens": 20},
        )
        self.assertEqual(usage.output_tokens, 30)
        with self.assertRaises(ValidationError):
            Usage(input_tokens=10, output_tokens=2, input_tokens_details={"cached_tokens": 11})
        with self.assertRaises(ValidationError):
            Usage(input_tokens=10, output_tokens=True)

    def test_refusal_and_reasoning_are_not_mistaken_for_tool_arguments(self) -> None:
        response = ModelResponse.model_validate(
            {
                "id": "r",
                "model": "m",
                "status": "completed",
                "output": [
                    {"type": "reasoning", "summary": [{"text": "Not user output"}]},
                    {"type": "message", "content": [{"type": "refusal", "refusal": "A refusal"}]},
                ],
            }
        )
        self.assertEqual(response_text(response), "A refusal")

    def test_checkpoint_state_contains_no_runtime_credentials(self) -> None:
        state = AgentState()
        self.assertNotIn("token", AgentState.model_fields)
        self.assertNotIn("client", AgentState.model_fields)
        self.assertNotIn("config", AgentState.model_fields)
        self.assertEqual(json.loads(state.model_dump_json())["protocol"], [])

    def test_malformed_tool_envelope_is_rejected(self) -> None:
        for value in (
            {"type": "shell", "call_id": "c", "name": "get_account", "arguments": "{}"},
            {"call_id": "", "name": "get_account", "arguments": "{}"},
            {"call_id": "c", "name": "get_account", "arguments": {}},
            {"call_id": "c", "name": "get_account", "arguments": "{}", "tenant_id": "forged"},
        ):
            with self.assertRaises(ValidationError):
                ToolCall.model_validate(value)
