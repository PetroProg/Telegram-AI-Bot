import base64
import logging
from typing import Any, Dict, List, Optional
import httpx

from app.core.config import settings
from app.core.text_utils import clean_model_response
from app.providers.base import BaseLLMProvider, ChatTurn, GenerationResult

logger = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB


class OpenRouterProvider(BaseLLMProvider):
    provider_name: str = "openrouter"

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or settings.OPENROUTER_API_KEY
        self.base_url = "https://openrouter.ai/api/v1"

    def _is_safe_free_model(self, model_id: str) -> bool:
        """Enforces 100% free constraint: model must end with :free or be openrouter/free."""
        mid = model_id.lower().strip()
        return mid == "openrouter/free" or mid.endswith(":free")

    @staticmethod
    def _detect_image_mime(image_bytes: bytes) -> str:
        """Validates image size and detects MIME type by magic bytes."""
        if not image_bytes:
            raise ValueError("Image payload is empty.")
        if len(image_bytes) > MAX_IMAGE_BYTES:
            raise ValueError(f"Image exceeds maximum allowed size ({MAX_IMAGE_BYTES // (1024 * 1024)} MB).")

        if image_bytes.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if len(image_bytes) >= 12 and image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
            return "image/webp"

        raise ValueError("Unsupported image format (expected JPEG, PNG, or WebP).")

    def _format_message(self, msg: ChatTurn) -> Dict[str, Any]:
        role = "user" if msg.role == "user" else "assistant"
        if msg.image_bytes is not None:
            mime_type = self._detect_image_mime(msg.image_bytes)
            b64_img = base64.b64encode(msg.image_bytes).decode("ascii")
            content: Any = [
                {"type": "text", "text": msg.content},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime_type};base64,{b64_img}"},
                },
            ]
            return {"role": role, "content": content}
        return {"role": role, "content": msg.content}

    async def generate_with_meta(
        self,
        model_id: str,
        messages: List[ChatTurn],
        system_prompt: Optional[str] = None,
        *,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        reasoning: Optional[Dict[str, Any]] = None,
    ) -> GenerationResult:
        if not self.api_key:
            raise ValueError("OPENROUTER_API_KEY is not configured in .env")

        # Strip internal prefix if present
        clean_model = model_id.replace("openrouter/", "") if model_id != "openrouter/free" else model_id

        # Safety check: prevent any paid models from ever being called
        if not self._is_safe_free_model(clean_model):
            raise ValueError(f"Blocked non-free model '{clean_model}'. Strict 100% free policy enforced.")

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "HTTP-Referer": "https://github.com/PetroProg/Telegram-AI-Bot",
            "X-Title": "Telegram AI Bot",
            "Content-Type": "application/json",
        }

        formatted_messages: List[Dict[str, Any]] = []
        if system_prompt:
            formatted_messages.append({"role": "system", "content": system_prompt})

        for msg in messages:
            formatted_messages.append(self._format_message(msg))

        payload: Dict[str, Any] = {
            "model": clean_model,
            "messages": formatted_messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if reasoning is not None:
            payload["reasoning"] = reasoning

        timeout = httpx.Timeout(connect=10.0, read=75.0, write=30.0, pool=10.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(f"{self.base_url}/chat/completions", headers=headers, json=payload)
            if resp.status_code != 200:
                err_snippet = resp.text[:500]
                logger.error("OpenRouter API error %s: %s", resp.status_code, err_snippet)
                raise RuntimeError(f"OpenRouter error {resp.status_code}: {err_snippet}")

            data = resp.json()
            choices = data.get("choices", [])
            if not choices:
                raise RuntimeError("OpenRouter returned empty choices")

            raw_content = choices[0].get("message", {}).get("content", "")
            if isinstance(raw_content, list):
                raw_content = "".join(
                    part.get("text", "") for part in raw_content if isinstance(part, dict)
                )

            actual_model = str(data.get("model") or clean_model)
            reply = clean_model_response(raw_content or "")
            if not reply:
                finish_reason = choices[0].get("finish_reason")
                rtok = (
                    (data.get("usage") or {})
                    .get("completion_tokens_details", {})
                    .get("reasoning_tokens")
                )
                has_refusal = bool(choices[0].get("message", {}).get("refusal"))
                logger.warning(
                    "OpenRouter returned empty content: model='%s', finish_reason=%s, reasoning_tokens=%s, has_refusal=%s",
                    actual_model,
                    finish_reason,
                    rtok,
                    has_refusal,
                )
            return GenerationResult(
                text=reply,
                actual_model=actual_model,
                provider=self.provider_name,
            )

    async def generate_response(
        self,
        model_id: str,
        messages: List[ChatTurn],
        system_prompt: Optional[str] = None,
    ) -> str:
        result = await self.generate_with_meta(
            model_id=model_id,
            messages=messages,
            system_prompt=system_prompt,
        )
        return result.text