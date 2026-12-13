import base64
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from app.bot.handlers.messages import edit_or_send_response, format_routing_footer
from app.providers.base import ChatTurn, GenerationResult
from app.providers.manager import (
    MAX_VISION_CONTEXT_CHARS,
    ProviderManager,
    VISION_EXTRACTION_USER_PROMPT,
    VisionPipelineStep2Error,
)
from app.providers.openrouter import MAX_IMAGE_BYTES, OpenRouterProvider


JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 16
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
WEBP_BYTES = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 16


class OpenRouterVisionTests(unittest.IsolatedAsyncioTestCase):
    def test_detect_image_mime_valid_formats(self):
        self.assertEqual(OpenRouterProvider._detect_image_mime(JPEG_BYTES), "image/jpeg")
        self.assertEqual(OpenRouterProvider._detect_image_mime(PNG_BYTES), "image/png")
        self.assertEqual(OpenRouterProvider._detect_image_mime(WEBP_BYTES), "image/webp")

    def test_detect_image_mime_rejects_invalid_and_oversized(self):
        with self.assertRaises(ValueError):
            OpenRouterProvider._detect_image_mime(b"")
        with self.assertRaises(ValueError):
            OpenRouterProvider._detect_image_mime(b"not-an-image")
        with self.assertRaises(ValueError):
            OpenRouterProvider._detect_image_mime(b"\xff\xd8\xff" + b"a" * MAX_IMAGE_BYTES)

    def test_format_message_encodes_multimodal_image_url(self):
        provider = OpenRouterProvider(api_key="test-key")
        turn = ChatTurn(role="user", content="Analyze this", image_bytes=PNG_BYTES)
        formatted = provider._format_message(turn)

        self.assertEqual(formatted["role"], "user")
        self.assertIsInstance(formatted["content"], list)
        self.assertEqual(formatted["content"][0], {"type": "text", "text": "Analyze this"})
        expected_url = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode("ascii")
        self.assertEqual(
            formatted["content"][1],
            {"type": "image_url", "image_url": {"url": expected_url}},
        )

    async def test_generate_with_meta_returns_actual_model_and_blocks_paid(self):
        provider = OpenRouterProvider(api_key="test-key")

        with self.assertRaises(ValueError):
            await provider.generate_with_meta(
                model_id="openai/gpt-4o",
                messages=[ChatTurn(role="user", content="hi")],
            )

        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.json.return_value = {
            "model": "qwen/qwen2.5-vl-32b-instruct:free",
            "choices": [{"message": {"content": "nmap -sV 10.0.0.1"}}],
        }

        mock_client = AsyncMock()
        mock_client.post.return_value = fake_resp
        mock_cm = AsyncMock()
        mock_cm.__aenter__.return_value = mock_client
        mock_cm.__aexit__.return_value = False

        with patch("app.providers.openrouter.httpx.AsyncClient", return_value=mock_cm):
            result = await provider.generate_with_meta(
                model_id="openrouter/free",
                messages=[ChatTurn(role="user", content="OCR", image_bytes=JPEG_BYTES)],
                temperature=0.1,
                max_tokens=1024,
            )

        self.assertEqual(result.text, "nmap -sV 10.0.0.1")
        self.assertEqual(result.actual_model, "qwen/qwen2.5-vl-32b-instruct:free")
        self.assertEqual(result.provider, "openrouter")

        sent_payload = mock_client.post.call_args.kwargs["json"]
        self.assertEqual(sent_payload["temperature"], 0.1)
        self.assertEqual(sent_payload["max_tokens"], 1024)
        self.assertIsInstance(sent_payload["messages"][0]["content"], list)


class VisionPipelineManagerTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_step_pipeline_for_text_only_model(self):
        mgr = ProviderManager()
        mgr.openrouter.generate_with_meta = AsyncMock(
            return_value=GenerationResult(
                text="PORT 22/tcp open ssh OpenSSH 8.2",
                actual_model="google/gemma-3-27b-it:free",
                provider="openrouter",
            )
        )
        mgr.horde.generate_with_meta = AsyncMock(
            return_value=GenerationResult(
                text="На скриншоте открыт SSH-порт 22 (OpenSSH 8.2).",
                actual_model="huihui-qwen3.8-27b-abliterated",
                provider="horde",
            )
        )

        model = SimpleNamespace(
            id="horde/qwen-2.5-72b-uncensored",
            provider="horde",
            supports_vision=False,
        )
        stages = []

        async def on_stage(stage: str):
            stages.append(stage)

        turns = [
            ChatTurn(role="user", content="Предыдущий вопрос"),
            ChatTurn(role="assistant", content="Предыдущий ответ"),
            ChatTurn(role="user", content="Что делать с этим выводом nmap?", image_bytes=JPEG_BYTES),
        ]

        res = await mgr.generate(
            model=model,
            messages=turns,
            system_prompt="Be concise",
            has_image=True,
            on_stage_change=on_stage,
        )

        self.assertEqual(stages, ["vision_extract", "text_generate"])
        self.assertTrue(res.routed_via_vision_pipeline)
        self.assertEqual(res.vision_model, "google/gemma-3-27b-it:free")
        self.assertEqual(res.actual_model, "huihui-qwen3.8-27b-abliterated")
        self.assertEqual(res.vision_extracted_text, "PORT 22/tcp open ssh OpenSSH 8.2")

        # Step 1 must NOT receive the user's caption, only the neutral OCR prompt + image
        step1_kwargs = mgr.openrouter.generate_with_meta.call_args.kwargs
        self.assertEqual(len(step1_kwargs["messages"]), 1)
        self.assertEqual(step1_kwargs["messages"][0].content, VISION_EXTRACTION_USER_PROMPT)
        self.assertEqual(step1_kwargs["messages"][0].image_bytes, JPEG_BYTES)

        # Step 2 must receive extracted text + user caption, with NO image_bytes
        step2_kwargs = mgr.horde.generate_with_meta.call_args.kwargs
        self.assertEqual(step2_kwargs["system_prompt"], "Be concise")
        self.assertEqual(len(step2_kwargs["messages"]), 3)
        self.assertIsNone(step2_kwargs["messages"][-1].image_bytes)
        self.assertIn("PORT 22/tcp open ssh OpenSSH 8.2", step2_kwargs["messages"][-1].content)
        self.assertIn("Что делать с этим выводом nmap?", step2_kwargs["messages"][-1].content)

    async def test_vision_text_is_truncated_to_limit(self):
        mgr = ProviderManager()
        long_ocr = "X" * (MAX_VISION_CONTEXT_CHARS + 500)
        mgr.openrouter.generate_with_meta = AsyncMock(
            return_value=GenerationResult(
                text=long_ocr,
                actual_model="vision-model:free",
                provider="openrouter",
            )
        )
        mgr.horde.generate_with_meta = AsyncMock(
            return_value=GenerationResult(
                text="ok",
                actual_model="qwen-uncensored",
                provider="horde",
            )
        )
        model = SimpleNamespace(id="horde/qwen", provider="horde", supports_vision=False)
        res = await mgr.generate(
            model=model,
            messages=[ChatTurn(role="user", content="check", image_bytes=JPEG_BYTES)],
            has_image=True,
        )
        self.assertLessEqual(len(res.vision_extracted_text), MAX_VISION_CONTEXT_CHARS)
        self.assertIn("обрезано", res.vision_extracted_text)

    async def test_direct_single_step_when_model_supports_vision(self):
        mgr = ProviderManager()
        mgr.openrouter.generate_with_meta = AsyncMock(
            return_value=GenerationResult(
                text="На фото кот.",
                actual_model="qwen/qwen2.5-vl-32b-instruct:free",
                provider="openrouter",
            )
        )
        model = SimpleNamespace(
            id="openrouter/free",
            provider="openrouter",
            supports_vision=True,
        )
        res = await mgr.generate(
            model=model,
            messages=[ChatTurn(role="user", content="Кто тут?", image_bytes=JPEG_BYTES)],
            has_image=True,
        )
        self.assertFalse(res.routed_via_vision_pipeline)
        self.assertEqual(mgr.openrouter.generate_with_meta.await_count, 1)
        self.assertEqual(res.actual_model, "qwen/qwen2.5-vl-32b-instruct:free")

    async def test_step2_failure_does_not_silently_fallback_to_openrouter(self):
        mgr = ProviderManager()
        mgr.openrouter.generate_with_meta = AsyncMock(
            return_value=GenerationResult(
                text="extracted terminal text",
                actual_model="vision-model:free",
                provider="openrouter",
            )
        )
        mgr.horde.generate_with_meta = AsyncMock(side_effect=RuntimeError("AI Horde overloaded"))
        model = SimpleNamespace(id="horde/qwen", provider="horde", supports_vision=False)

        with self.assertRaises(VisionPipelineStep2Error) as ctx:
            await mgr.generate(
                model=model,
                messages=[ChatTurn(role="user", content="explain", image_bytes=JPEG_BYTES)],
                has_image=True,
            )

        self.assertEqual(ctx.exception.extracted_text, "extracted terminal text")
        self.assertEqual(ctx.exception.vision_model, "vision-model:free")
        # OpenRouter must only have been called once (for Step 1 OCR), never as silent Step 2 fallback
        self.assertEqual(mgr.openrouter.generate_with_meta.await_count, 1)

    async def test_step1_retries_once_on_empty_vision_response(self):
        mgr = ProviderManager()
        mgr.openrouter.generate_with_meta = AsyncMock(
            side_effect=[
                GenerationResult(text="", actual_model="meta/muse-ember-1.1:free", provider="openrouter"),
                GenerationResult(
                    text="Recovered OCR text",
                    actual_model="nvidia/nemotron-3.5-super-vl:free",
                    provider="openrouter",
                ),
            ]
        )
        mgr.horde.generate_with_meta = AsyncMock(
            return_value=GenerationResult(text="Final Qwen answer", actual_model="qwen-uncensored", provider="horde")
        )
        model = SimpleNamespace(id="horde/qwen", provider="horde", supports_vision=False)
        res = await mgr.generate(
            model=model,
            messages=[ChatTurn(role="user", content="explain", image_bytes=JPEG_BYTES)],
            has_image=True,
        )
        self.assertEqual(mgr.openrouter.generate_with_meta.await_count, 2)
        first_call = mgr.openrouter.generate_with_meta.call_args_list[0].kwargs
        second_call = mgr.openrouter.generate_with_meta.call_args_list[1].kwargs
        self.assertEqual(first_call["reasoning"], {"enabled": False})
        self.assertEqual(second_call["reasoning"], {"effort": "low"})
        self.assertEqual(first_call["max_tokens"], 4096)
        self.assertEqual(res.vision_model, "nvidia/nemotron-3.5-super-vl:free")
        self.assertEqual(res.text, "Final Qwen answer")


class TelegramFooterFormattingTests(unittest.IsolatedAsyncioTestCase):
    def test_format_routing_footer_variants(self):
        two_step = GenerationResult(
            text="answer",
            actual_model="huihui-qwen<test>",
            provider="horde",
            vision_model="openrouter/vl:free",
            routed_via_vision_pipeline=True,
        )
        footer = format_routing_footer(two_step, has_image=True)
        self.assertIn("OpenRouter Vision", footer)
        self.assertIn("openrouter/vl:free", footer)
        self.assertIn("huihui-qwen&lt;test&gt;", footer)

        direct_photo = GenerationResult(
            text="answer",
            actual_model="qwen-vl:free",
            provider="openrouter",
        )
        self.assertIn("qwen-vl:free", format_routing_footer(direct_photo, has_image=True))

        plain_text = GenerationResult(
            text="answer",
            actual_model="huihui-qwen",
            provider="horde",
        )
        self.assertIsNone(format_routing_footer(plain_text, has_image=False))

    async def test_edit_or_send_response_accounts_for_footer_length(self):
        status_msg = AsyncMock()
        status_msg.edit_text = AsyncMock(return_value=MagicMock(message_id=42))
        status_msg.answer_document = AsyncMock(return_value=MagicMock(message_id=43))

        # Body alone <= 4096, but body + footer > 4096 -> must switch to .md document
        body = "A" * 4070
        footer = "📸 <i>Фото: OpenRouter Vision (<code>m1</code>) → Ответ: <code>m2</code></i>"
        await edit_or_send_response(status_msg, body, footer_html=footer)

        status_msg.answer_document.assert_awaited_once()
        preview_arg = status_msg.edit_text.call_args.args[0]
        self.assertIn("OpenRouter Vision", preview_arg)



class AIHordeSelectionTests(unittest.IsolatedAsyncioTestCase):
    def test_exclude_tiny_models_keeps_moe_and_large(self):
        from app.providers.horde import AIHordeProvider

        self.assertTrue(AIHordeProvider._is_excluded_model("koboldcpp/debug-Gemma-4-E2B-it-ARA-Abliterated.i1"))
        self.assertTrue(AIHordeProvider._is_excluded_model("Qwen3-4B-abliterated"))
        self.assertFalse(AIHordeProvider._is_excluded_model("koboldcpp/Qwen3.5-35B-A3B-heretic-v2"))
        self.assertFalse(AIHordeProvider._is_excluded_model("koboldcpp/G4-MeroMero-26B-A4B-it-uncensored-heretic"))
        self.assertFalse(AIHordeProvider._is_excluded_model("koboldcpp/Rocinante-X-12B"))

    def test_score_prefers_capable_qwen_over_low_limit_stheno(self):
        from app.providers.horde import AIHordeProvider

        horde = AIHordeProvider(api_key="0000000000")
        horde._model_caps = {
            "koboldcpp/L3-8B-Stheno-v3.2-Q8_0": (240, 8192),
            "koboldcpp/Qwen3.5-35B-A3B-heretic-v2": (3072, 32768),
            "koboldcpp/Rocinante-X-12B": (1024, 32768),
        }
        candidates = [
            {"name": "koboldcpp/L3-8B-Stheno-v3.2-Q8_0", "count": 1, "eta": 4},
            {"name": "koboldcpp/Rocinante-X-12B", "count": 2, "eta": 8},
            {"name": "koboldcpp/Qwen3.5-35B-A3B-heretic-v2", "count": 2, "eta": 29},
        ]
        candidates.sort(key=horde._score_model, reverse=True)
        self.assertEqual(candidates[0]["name"], "koboldcpp/Qwen3.5-35B-A3B-heretic-v2")

    async def test_failover_to_next_family_group_on_no_eligible_worker(self):
        from app.providers.horde import AIHordeProvider

        horde = AIHordeProvider(api_key="0000000000")
        horde._get_active_models = AsyncMock(
            return_value=[
                "koboldcpp/L3-8B-Stheno-v3.2",
                "koboldcpp/Qwen3.5-35B-A3B-heretic-v2",
            ]
        )
        horde._submit_and_poll = AsyncMock(
            side_effect=[
                RuntimeError('AI Horde submit error: {"rc":"NoEligibleWorker"}'),
                ("Ответ от Qwen 3.5", "koboldcpp/Qwen3.5-35B-A3B-heretic-v2"),
            ]
        )
        res = await horde.generate_with_meta(
            model_id="horde/qwen-2.5-72b-uncensored",
            messages=[ChatTurn(role="user", content="ping 10.30.1.1")],
        )
        self.assertEqual(res.text, "Ответ от Qwen 3.5")
        self.assertEqual(res.actual_model, "koboldcpp/Qwen3.5-35B-A3B-heretic-v2")
        self.assertEqual(horde._submit_and_poll.await_count, 2)


if __name__ == "__main__":
    unittest.main()