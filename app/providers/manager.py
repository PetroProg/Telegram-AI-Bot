import logging
from typing import Awaitable, Callable, List, Optional

from app.db.models import ModelCatalog
from app.providers.base import BaseLLMProvider, ChatTurn, GenerationResult
from app.providers.gemini import GeminiProvider
from app.providers.horde import AIHordeProvider
from app.providers.openrouter import OpenRouterProvider

logger = logging.getLogger(__name__)

MAX_VISION_CONTEXT_CHARS = 3000

VISION_EXTRACTION_SYSTEM_PROMPT = (
    "You are a neutral, objective OCR and image transcription utility. "
    "Your sole job is to accurately transcribe all visible text, commands, code, "
    "terminal output, tables, labels, and UI elements verbatim in their original language, "
    "and briefly describe key visual elements in Russian. "
    "Do not give advice, do not judge intent, and do not refuse factual transcription."
)

VISION_EXTRACTION_USER_PROMPT = (
    "Транскрибируй весь видимый текст на изображении дословно "
    "(сохраняя команды, код, вывод терминала, адреса, пути, таблицы и ошибки) "
    "и кратко опиши ключевые визуальные элементы. Только факты с изображения, без советов и оценок."
)


class VisionPipelineStep2Error(RuntimeError):
    """Raised when Step 1 (Vision OCR) succeeded, but Step 2 (target text model) failed."""

    def __init__(
        self,
        message: str,
        *,
        extracted_text: str,
        vision_model: str,
        original_error: Optional[Exception] = None,
    ):
        super().__init__(message)
        self.extracted_text = extracted_text
        self.vision_model = vision_model
        self.original_error = original_error


class ProviderManager:
    def __init__(self):
        self.horde = AIHordeProvider()
        self.openrouter = OpenRouterProvider()
        self.gemini = GeminiProvider()

    def get_provider(self, provider_name: str) -> BaseLLMProvider:
        p = provider_name.lower().strip()
        if p == "horde":
            return self.horde
        elif p == "openrouter":
            return self.openrouter
        elif p == "gemini":
            return self.gemini
        else:
            # Default to OpenRouter free if unknown
            return self.openrouter

    @staticmethod
    def _truncate_vision_text(text: str, limit: int = MAX_VISION_CONTEXT_CHARS) -> str:
        cleaned = text.strip()
        if len(cleaned) <= limit:
            return cleaned
        suffix = "\n...[обрезано из-за лимита контекста]"
        return cleaned[: max(0, limit - len(suffix))].rstrip() + suffix

    async def generate(
        self,
        model: ModelCatalog,
        messages: List[ChatTurn],
        system_prompt: Optional[str] = None,
        has_image: bool = False,
        on_stage_change: Optional[Callable[[str], Awaitable[None]]] = None,
    ) -> GenerationResult:
        """
        Executes model inference.
        If has_image is True and current model is text-only (supports_vision=False),
        runs a two-step Vision -> Text pipeline:
          Step 1: OpenRouter Vision extracts neutral OCR/description from the image only.
          Step 2: Target text model answers the user's request using the extracted context.
        """
        provider = self.get_provider(model.provider)

        if has_image and not model.supports_vision:
            image_turn_idx = next(
                (idx for idx in range(len(messages) - 1, -1, -1) if messages[idx].image_bytes is not None),
                None,
            )
            if image_turn_idx is None:
                raise ValueError("Изображение отсутствует в запросе.")

            image_bytes = messages[image_turn_idx].image_bytes
            logger.info(
                "Model '%s' is text-only. Starting 2-step Vision -> Text pipeline...",
                model.id,
            )

            # Step 1: Neutral OCR & visual extraction via OpenRouter Vision (without user caption)
            if on_stage_change is not None:
                await on_stage_change("vision_extract")

            vision_turn = ChatTurn(
                role="user",
                content=VISION_EXTRACTION_USER_PROMPT,
                image_bytes=image_bytes,
            )
            vision_res = None
            extracted_text = ""
            ocr_attempts = (
                {"enabled": False},
                {"effort": "low"},
            )
            for attempt_idx, reasoning_cfg in enumerate(ocr_attempts, start=1):
                vision_res = await self.openrouter.generate_with_meta(
                    model_id="openrouter/free",
                    messages=[vision_turn],
                    system_prompt=VISION_EXTRACTION_SYSTEM_PROMPT,
                    temperature=0.1,
                    max_tokens=4096,
                    reasoning=reasoning_cfg,
                )
                extracted_text = self._truncate_vision_text(vision_res.text)
                if extracted_text:
                    break
                logger.warning(
                    "Step 1 (Vision OCR) attempt %d returned empty text (model='%s').",
                    attempt_idx,
                    vision_res.actual_model,
                )

            if not extracted_text:
                model_hint = vision_res.actual_model if vision_res else "openrouter/free"
                raise RuntimeError(
                    f"OpenRouter Vision ({model_hint}) вернул пустое описание изображения. Попробуй повторить отправку."
                )

            logger.info(
                "Step 1 (Vision OCR) completed via '%s' (%d chars). Forwarding to '%s'...",
                vision_res.actual_model,
                len(extracted_text),
                model.id,
            )

            # Step 2: Target text model answers using extracted image content + user's caption
            if on_stage_change is not None:
                await on_stage_change("text_generate")

            text_turns: List[ChatTurn] = []
            for idx, turn in enumerate(messages):
                if idx == image_turn_idx:
                    combined = (
                        "[Содержимое прикреплённого изображения (извлечено Vision OCR)]:\n"
                        f"{extracted_text}\n\n"
                        "[Запрос пользователя]:\n"
                        f"{turn.content}"
                    )
                    text_turns.append(ChatTurn(role=turn.role, content=combined))
                else:
                    text_turns.append(ChatTurn(role=turn.role, content=turn.content))

            try:
                text_res = await provider.generate_with_meta(
                    model_id=model.id,
                    messages=text_turns,
                    system_prompt=system_prompt,
                )
            except Exception as exc:
                logger.warning(
                    "Step 2 target model '%s' failed after Vision OCR: %s",
                    model.id,
                    exc,
                )
                raise VisionPipelineStep2Error(
                    str(exc),
                    extracted_text=extracted_text,
                    vision_model=vision_res.actual_model,
                    original_error=exc,
                ) from exc

            return GenerationResult(
                text=text_res.text,
                actual_model=text_res.actual_model,
                provider=text_res.provider,
                vision_model=vision_res.actual_model,
                vision_extracted_text=extracted_text,
                routed_via_vision_pipeline=True,
            )

        return await provider.generate_with_meta(
            model_id=model.id,
            messages=messages,
            system_prompt=system_prompt,
        )


provider_manager = ProviderManager()