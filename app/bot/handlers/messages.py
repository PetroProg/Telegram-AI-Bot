import asyncio
import html
import io
import logging
from typing import Optional
from aiogram import Router, F, Bot
from aiogram.types import Message, BufferedInputFile
from aiogram.enums import ChatAction

from app.core.config import settings
from app.core.logger import sanitize_secrets
from app.core.text_utils import clean_model_response, markdown_to_html
from app.db.session import async_session_factory
from app.db import repository
from app.providers.base import ChatTurn, GenerationResult
from app.providers.manager import VisionPipelineStep2Error, provider_manager

logger = logging.getLogger(__name__)
router = Router(name="messages")

MAX_STORED_OCR_CHARS = 1500
MAX_ERROR_OCR_PREVIEW_CHARS = 2500


async def keep_typing(bot: Bot, chat_id: int, stop_event: asyncio.Event):
    """Periodically sends typing chat action every 4 seconds until stop_event is set."""
    while not stop_event.is_set():
        try:
            await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        except Exception:
            pass
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=4.0)
        except asyncio.TimeoutError:
            pass


def format_routing_footer(result: GenerationResult, has_image: bool) -> Optional[str]:
    """
    Returns an HTML footer line indicating which model(s) handled the request
    when Vision routing, image handling, or a fallback occurred.
    """
    if result.routed_via_vision_pipeline:
        vision_name = html.escape(result.vision_model or "openrouter/free")
        actual_name = html.escape(result.actual_model)
        return (
            f"📸 <i>Фото: OpenRouter Vision (<code>{vision_name}</code>) "
            f"→ Ответ: <code>{actual_name}</code></i>"
        )
    if result.fallback_used:
        reason = html.escape(result.fallback_reason or "fallback")
        actual_name = html.escape(result.actual_model)
        return f"⚠️ <i>Фолбэк ({reason}): <code>{actual_name}</code></i>"
    if has_image:
        actual_name = html.escape(result.actual_model)
        return f"📸 <i>Модель: <code>{actual_name}</code></i>"
    return None


async def edit_or_send_response(
    status_msg: Message,
    response_text: str,
    footer_html: Optional[str] = None,
) -> Optional[Message]:
    """
    Edits the temporary status message with the HTML-formatted response.
    If longer than 4096 characters, edits status_msg into a preview and attaches
    the full response as a .md document.
    """
    cleaned = clean_model_response(response_text)
    if not cleaned:
        cleaned = "(Пустой ответ от модели)"

    body_html = markdown_to_html(cleaned)
    full_html = f"{body_html}\n\n{footer_html}" if footer_html else body_html

    if len(full_html) <= 4096:
        try:
            return await status_msg.edit_text(
                full_html,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception:
            try:
                return await status_msg.edit_text(cleaned[:4096])
            except Exception:
                return await status_msg.answer(cleaned[:4096])
    else:
        footer_block = f"\n\n{footer_html}" if footer_html else ""
        preview_html = (
            markdown_to_html(cleaned[:300] + "...")
            + footer_block
            + "\n\n📄 <i>Полный ответ превысил лимит Telegram (4096 симв.) и прикреплен в файле ниже:</i>"
        )
        try:
            await status_msg.edit_text(
                preview_html,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception:
            try:
                await status_msg.edit_text(cleaned[:300] + "...")
            except Exception:
                pass

        file_bytes = cleaned.encode("utf-8")
        doc = BufferedInputFile(file=file_bytes, filename="response.md")
        return await status_msg.answer_document(document=doc, caption="💾 Полный ответ в формате Markdown")


@router.message(F.text & ~F.text.startswith("/"))
async def handle_user_text(message: Message, bot: Bot):
    user_id = message.from_user.id
    user_text = message.text.strip()

    async with async_session_factory() as session:
        active_chat = await repository.get_active_chat(session, user_id)
        if not active_chat:
            await message.answer(
                "⚠️ У тебя нет активного диалога.\n"
                "Нажми <b>💬 Мои чаты</b> или <b>➕ Новый чат</b>, чтобы начать общение!",
                parse_mode="HTML"
            )
            return

        chat_id = active_chat.id
        model = active_chat.model
        sys_prompt = active_chat.system_prompt

        # 1. Save user message with telegram_message_id
        await repository.add_message(
            session, chat_id, role="user", content=user_text, telegram_message_id=message.message_id
        )
        try:
            await repository.log_prompt(
                session=session,
                user_id=user_id,
                username=message.from_user.username,
                first_name=message.from_user.first_name,
                chat_id=chat_id,
                model_id=model.id if model else active_chat.model_id,
                has_image=False,
            )
        except Exception:
            await session.rollback()
            logger.exception("Failed to log text prompt for user_id=%s", user_id)

        # 2. Fetch context (sliding window of last 10 messages)
        history = await repository.get_chat_context(session, chat_id, limit=settings.DEFAULT_CONTEXT_LIMIT)

    # Format history turns
    turns = [ChatTurn(role=m.role, content=m.content) for m in history]

    # 3. Send live status message + start typing indicator loop
    status_msg = await message.answer("⏳ <i>Генерирую ответ...</i>", parse_mode="HTML")
    stop_event = asyncio.Event()
    typing_task = asyncio.create_task(keep_typing(bot, message.chat.id, stop_event))

    try:
        # 4. Generate response
        result = await provider_manager.generate(
            model=model,
            messages=turns,
            system_prompt=sys_prompt,
            has_image=False
        )

        # 5. Edit status message into formatted response
        footer_html = format_routing_footer(result, has_image=False)
        sent_msg = await edit_or_send_response(status_msg, result.text, footer_html=footer_html)

        # 6. Save assistant response (clean text without UI footer)
        bot_msg_id = sent_msg.message_id if sent_msg else status_msg.message_id
        async with async_session_factory() as session:
            await repository.add_message(
                session, chat_id, role="assistant", content=result.text, telegram_message_id=bot_msg_id
            )

    except Exception as e:
        logger.exception("Error generating response")
        err_html = f"❌ <b>Ошибка при обращении к нейросети:</b>\n<code>{html.escape(sanitize_secrets(str(e)))}</code>"
        try:
            await status_msg.edit_text(err_html, parse_mode="HTML")
        except Exception:
            await message.answer(f"❌ Ошибка при обращении к нейросети:\n{sanitize_secrets(str(e))}")
    finally:
        stop_event.set()
        await typing_task


@router.message(F.photo)
async def handle_user_photo(message: Message, bot: Bot):
    user_id = message.from_user.id
    caption = message.caption or "Опиши и проанализируй это изображение."

    async with async_session_factory() as session:
        active_chat = await repository.get_active_chat(session, user_id)
        if not active_chat:
            await message.answer(
                "⚠️ У тебя нет активного диалога.\n"
                "Создай чат через <b>➕ Новый чат</b>, чтобы отправить фото!",
                parse_mode="HTML"
            )
            return

        chat_id = active_chat.id
        model = active_chat.model
        sys_prompt = active_chat.system_prompt

        # Save user message with telegram_message_id
        user_msg = await repository.add_message(
            session, chat_id, role="user", content=caption, has_image=True, telegram_message_id=message.message_id
        )
        try:
            await repository.log_prompt(
                session=session,
                user_id=user_id,
                username=message.from_user.username,
                first_name=message.from_user.first_name,
                chat_id=chat_id,
                model_id=model.id if model else active_chat.model_id,
                has_image=True,
            )
        except Exception:
            await session.rollback()
            logger.exception("Failed to log photo prompt for user_id=%s", user_id)

        history = await repository.get_chat_context(session, chat_id, limit=settings.DEFAULT_CONTEXT_LIMIT)

    # Download largest photo from Telegram
    photo_file = await bot.get_file(message.photo[-1].file_id)
    photo_bytes_io = io.BytesIO()
    await bot.download_file(photo_file.file_path, destination=photo_bytes_io)
    image_bytes = photo_bytes_io.getvalue()

    # Build turns
    turns = []
    for m in history[:-1]:
        turns.append(ChatTurn(role=m.role, content=m.content))
    # Last turn has the image
    turns.append(ChatTurn(role="user", content=caption, image_bytes=image_bytes))

    status_msg = await message.answer("⏳ <i>Анализирую изображение...</i>", parse_mode="HTML")
    stop_event = asyncio.Event()
    typing_task = asyncio.create_task(keep_typing(bot, message.chat.id, stop_event))

    model_label = html.escape(model.display_name if model else "выбранная модель")

    async def on_stage_change(stage: str) -> None:
        stage_texts = {
            "vision_extract": "⏳ <i>Шаг 1/2: Распознаю изображение (OpenRouter Vision)...</i>",
            "text_generate": f"⏳ <i>Шаг 2/2: Генерирую ответ ({model_label})...</i>",
        }
        next_text = stage_texts.get(stage)
        if not next_text:
            return
        try:
            await status_msg.edit_text(next_text, parse_mode="HTML")
        except Exception:
            pass

    try:
        result = await provider_manager.generate(
            model=model,
            messages=turns,
            system_prompt=sys_prompt,
            has_image=True,
            on_stage_change=on_stage_change,
        )

        # Persist compact OCR context onto the user message so follow-up text turns keep image context
        if result.vision_extracted_text:
            snippet = result.vision_extracted_text[:MAX_STORED_OCR_CHARS]
            if len(result.vision_extracted_text) > MAX_STORED_OCR_CHARS:
                snippet = snippet.rstrip() + "..."
            enriched_content = f"{caption}\n\n[Изображение]:\n{snippet}"
            try:
                async with async_session_factory() as session:
                    await repository.update_message_content(session, user_msg.id, enriched_content)
            except Exception:
                logger.exception("Failed to enrich user photo message with OCR context")

        footer_html = format_routing_footer(result, has_image=True)
        sent_msg = await edit_or_send_response(status_msg, result.text, footer_html=footer_html)
        bot_msg_id = sent_msg.message_id if sent_msg else status_msg.message_id

        async with async_session_factory() as session:
            await repository.add_message(
                session, chat_id, role="assistant", content=result.text, telegram_message_id=bot_msg_id
            )

    except VisionPipelineStep2Error as e:
        logger.exception("Step 2 text model failed after Vision OCR")
        ocr_preview = e.extracted_text[:MAX_ERROR_OCR_PREVIEW_CHARS]
        if len(e.extracted_text) > MAX_ERROR_OCR_PREVIEW_CHARS:
            ocr_preview = ocr_preview.rstrip() + "..."
        err_html = (
            f"❌ <b>Шаг 2 не удался ({model_label}):</b>\n"
            f"<code>{html.escape(sanitize_secrets(str(e)))}</code>\n\n"
            f"📸 <i>Распознанный текст с фото (OpenRouter Vision: "
            f"<code>{html.escape(e.vision_model)}</code>):</i>\n"
            f"<pre>{html.escape(ocr_preview)}</pre>"
        )
        try:
            await status_msg.edit_text(err_html[:4096], parse_mode="HTML")
        except Exception:
            await message.answer(
                f"❌ Шаг 2 не удался: {sanitize_secrets(str(e))}\n\nРаспознанный текст:\n{ocr_preview}"[:4096]
            )
    except Exception as e:
        logger.exception("Error processing photo with model")
        err_html = f"❌ <b>Ошибка при обработке фото:</b>\n<code>{html.escape(sanitize_secrets(str(e)))}</code>"
        try:
            await status_msg.edit_text(err_html, parse_mode="HTML")
        except Exception:
            await message.answer(f"❌ Ошибка при обработке фото:\n{sanitize_secrets(str(e))}")
    finally:
        stop_event.set()
        await typing_task