from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import List, Optional
from pydantic import BaseModel


class ChatTurn(BaseModel):
    role: str  # 'user', 'assistant', 'system'
    content: str
    image_bytes: Optional[bytes] = None


@dataclass
class GenerationResult:
    text: str
    actual_model: str
    provider: str
    vision_model: Optional[str] = None
    vision_extracted_text: Optional[str] = None
    routed_via_vision_pipeline: bool = False
    fallback_used: bool = False
    fallback_reason: Optional[str] = None


class BaseLLMProvider(ABC):
    provider_name: str = "unknown"

    @abstractmethod
    async def generate_response(
        self,
        model_id: str,
        messages: List[ChatTurn],
        system_prompt: Optional[str] = None
    ) -> str:
        """Generate full text response from LLM."""
        pass

    async def generate_with_meta(
        self,
        model_id: str,
        messages: List[ChatTurn],
        system_prompt: Optional[str] = None
    ) -> GenerationResult:
        """Generate response along with metadata about the model that answered."""
        text = await self.generate_response(
            model_id=model_id,
            messages=messages,
            system_prompt=system_prompt,
        )
        return GenerationResult(
            text=text,
            actual_model=model_id,
            provider=self.provider_name,
        )