"""DeepSeek V4.1 Flash (`deepseek-flash`) OpenAI-compatible client wrapper for bro-pi."""

from __future__ import annotations

import json
import os
from typing import Any


class DeepSeekConfigError(RuntimeError):
    """Raised when DEEPSEEK_API_KEY is missing from environment/.env."""


def build_user_multimodal_content(
    text: str,
    images_b64: list[dict[str, str]] | None = None,
) -> str | list[dict[str, Any]]:
    """Build OpenAI-compatible user content (text + image_url blocks). Never use on assistant messages."""
    imgs = [im for im in (images_b64 or []) if im.get("b64")]
    if not imgs:
        return text
    blocks: list[dict[str, Any]] = [{"type": "text", "text": text or "Analyze the attached image(s)."}]
    for im in imgs:
        mime = im.get("mime") or "image/jpeg"
        blocks.append({
            "type": "image_url",
            "image_url": {"url": f"data:{mime};base64,{im['b64']}"},
        })
    return blocks


def _has_multimodal_images(messages: list[dict[str, Any]]) -> bool:
    for m in messages:
        c = m.get("content")
        if isinstance(c, list):
            for part in c:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    return True
    return False


class DeepSeekClient:
    """Wrapper around Verda Inference targeting `deepseek-4-1-flash-1214`."""

    MODEL_ID = "deepseek-4-1-flash-1214"
    BASE_URL = "https://inference.verda.com/v1"

    def __init__(self, api_key: str | None = None) -> None:
        self._api_key = (api_key or os.getenv("DEEPSEEK_API_KEY", "")).strip()
        self._client: Any = None

    def is_configured(self) -> bool:
        self._api_key = (self._api_key or os.getenv("DEEPSEEK_API_KEY", "")).strip()
        return bool(self._api_key)

    def _get_client(self) -> Any:
        if not self.is_configured():
            raise DeepSeekConfigError("DEEPSEEK_API_KEY is not configured in tonypi .env.")
        if self._client is None:
            from openai import OpenAI
            self._client = OpenAI(api_key=self._api_key, base_url=self.BASE_URL, timeout=90.0)
        return self._client

    @staticmethod
    def strict_planner_schema() -> dict[str, Any]:
        """Strict JSON schema for Phase-1A Planner (additionalProperties: false + all properties required)."""
        return {
            "type": "json_schema",
            "json_schema": {
                "name": "bro_plan_first",
                "strict": True,
                "schema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["intent_summary", "is_persistent_rule", "rule_action", "rule_text", "steps"],
                    "properties": {
                        "intent_summary": {"type": "string"},
                        "is_persistent_rule": {"type": "boolean"},
                        "rule_action": {"type": "string", "enum": ["add", "delete", "none"]},
                        "rule_text": {"type": ["string", "null"]},
                        "steps": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "additionalProperties": False,
                                "required": ["id", "device", "action", "params_json", "depends_on"],
                                "properties": {
                                    "id": {"type": "integer"},
                                    "device": {"type": "string", "enum": ["phone_s24", "pi_bro", "pc_worker"]},
                                    "action": {"type": "string"},
                                    "params_json": {"type": "string"},
                                    "depends_on": {"type": "array", "items": {"type": "integer"}},
                                },
                            },
                        },
                    },
                },
            },
        }

    def chat_text(
        self,
        messages: list[dict[str, Any]],
        *,
        thinking: bool = False,
        reasoning_effort: str | None = None,
        max_tokens: int | None = None,
        temperature: float = 0.25,
        response_format: dict[str, Any] | None = None,
        stream: bool | None = None,
    ) -> str:
        client = self._get_client()
        eff = (reasoning_effort or "").strip().lower()
        use_thinking = thinking or (eff in ("low", "medium", "high"))
        use_stream = _has_multimodal_images(messages) if stream is None else bool(stream)

        kwargs: dict[str, Any] = {
            "model": self.MODEL_ID,
            "messages": messages,
            "temperature": temperature,
            "extra_body": {"thinking": {"type": "enabled" if use_thinking else "disabled"}},
        }
        if eff in ("low", "medium", "high"):
            kwargs["reasoning_effort"] = eff
        if max_tokens is not None:
            kwargs["max_tokens"] = int(max_tokens)
        if response_format is not None:
            kwargs["response_format"] = response_format

        def _call(kw: dict[str, Any]) -> str:
            if use_stream:
                chunks: list[str] = []
                resp_stream = client.chat.completions.create(**kw, stream=True)
                for chunk in resp_stream:
                    choices = getattr(chunk, "choices", None) or []
                    if not choices:
                        continue
                    delta = getattr(choices[0], "delta", None)
                    piece = getattr(delta, "content", None) if delta else None
                    if piece:
                        chunks.append(piece)
                return "".join(chunks).strip()
            resp = client.chat.completions.create(**kw)
            msg = resp.choices[0].message
            return (getattr(msg, "content", None) or "").strip()

        try:
            return _call(kwargs)
        except Exception as exc:
            if "400" in str(exc) or "BadRequest" in type(exc).__name__:
                kwargs.pop("extra_body", None)
                kwargs.pop("reasoning_effort", None)
                if response_format is not None:
                    kwargs["response_format"] = {"type": "json_object"}
                return _call(kwargs)
            raise

    def run_tool_loop(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_executor: Any,
        *,
        thinking: bool = True,
        reasoning_effort: str | None = "low",
        max_tokens: int = 4096,
        max_steps: int = 6,
    ) -> str:
        """Tool-calling loop preserving reasoning_content + tool_call_id pairing."""
        client = self._get_client()
        convo = list(messages)
        eff = (reasoning_effort or "").strip().lower()
        use_thinking = thinking or (eff in ("low", "medium", "high"))
        for _ in range(max_steps):
            kwargs: dict[str, Any] = {
                "model": self.MODEL_ID,
                "messages": convo,
                "tools": tools,
                "max_tokens": int(max_tokens),
                "extra_body": {"thinking": {"type": "enabled" if use_thinking else "disabled"}},
            }
            if eff in ("low", "medium", "high"):
                kwargs["reasoning_effort"] = eff
            resp = client.chat.completions.create(**kwargs)
            msg = resp.choices[0].message
            tool_calls = getattr(msg, "tool_calls", None) or []
            if not tool_calls:
                return (getattr(msg, "content", None) or "").strip()

            assistant_entry: dict[str, Any] = {
                "role": "assistant",
                "content": getattr(msg, "content", None) or "",
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                    }
                    for tc in tool_calls
                ],
            }
            rc = getattr(msg, "reasoning_content", None)
            if rc is not None:
                assistant_entry["reasoning_content"] = rc
            convo.append(assistant_entry)

            for tc in tool_calls:
                try:
                    args = json.loads(tc.function.arguments or "{}")
                except Exception:
                    args = {}
                result = tool_executor(tc.function.name, args)
                convo.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": json.dumps(result, default=str, ensure_ascii=False),
                })
        return ""


class NvidiaNimClient(DeepSeekClient):
    """OpenAI-compatible client wrapper targeting NVIDIA NIM (`integrate.api.nvidia.com/v1`)."""

    BASE_URL = "https://integrate.api.nvidia.com/v1"

    def __init__(self, api_key: str | None = None, model_id: str | None = None) -> None:
        super().__init__(api_key=api_key or os.getenv("NVIDIA_API_KEY", ""))
        self.MODEL_ID = (model_id or os.getenv("NVIDIA_MODEL", "meta/llama-3.3-70b-instruct")).strip() or "meta/llama-3.3-70b-instruct"

    def is_configured(self) -> bool:
        self._api_key = (self._api_key or os.getenv("NVIDIA_API_KEY", "")).strip()
        return bool(self._api_key)

    def _get_client(self) -> Any:
        if not self.is_configured():
            raise DeepSeekConfigError("NVIDIA_API_KEY is not configured. Set it in B.R.O. Android Settings -> NVIDIA NIM API Key.")
        if self._client is None:
            from openai import OpenAI
            self._client = OpenAI(api_key=self._api_key, base_url=self.BASE_URL, timeout=90.0)
        return self._client
