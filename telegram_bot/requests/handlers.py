import logging
import sys
from pathlib import Path
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)
from telegram_bot.auth.decorators import auth_required

project_root = Path(__file__).parent.parent.parent
sys.path.append(str(project_root))

from agents import (
    conversation,
    analyze,
    pass_a_verdict_with_sources,
    risk_estimate_and_forecast,
    review_func,
    format_sources,
    clean_text,
    DATA_DIR,
    LEGAL_DOCS,
)
from ai_conversations import save_conversation

logger = logging.getLogger(__name__)


WAITING_TEXT = 0
DOC_CALLBACK_PREFIX = "doc:"


def sources_keyboard(sources: list[dict]) -> InlineKeyboardMarkup | None:
    """Кнопка «скачать» для каждого кодекса из источников."""
    buttons = [
        [InlineKeyboardButton(f"📥 {src['title']}", callback_data=DOC_CALLBACK_PREFIX + src["doc_key"])]
        for src in sources
        if src.get("doc_key")
    ]
    return InlineKeyboardMarkup(buttons) if buttons else None


def split_message(text: str, max_length: int = 4096) -> list[str]:
    return [text[i:i + max_length] for i in range(0, len(text), max_length)]


class RequestHandlers:
    @auth_required
    async def request_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        if not update.message:
            return ConversationHandler.END

        if not context.args:
            await update.message.reply_text(
                "Опишите вашу ситуацию одним сообщением (или /cancel для отмены):"
            )
            return WAITING_TEXT

        self._start_processing(update, context, " ".join(context.args))
        return ConversationHandler.END

    async def receive_text(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        self._start_processing(update, context, update.message.text.strip())
        return ConversationHandler.END

    def _start_processing(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE, text: str
    ) -> None:
        # Обработка занимает минуты. Запускаем её фоновой задачей, иначе бот
        # не принимает никакие другие сообщения (апдейты обрабатываются по очереди).
        account = context.user_data.get("auth_user")  # кладёт @auth_required при /ask_AI
        context.application.create_task(self._process(update, text, account), update=update)

    async def cancel(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        await update.message.reply_text("Запрос отменён")
        return ConversationHandler.END

    async def _process(self, update: Update, user_request_text: str, account=None) -> None:
        processing_message = await update.message.reply_text(
            "Обработка запроса...\n\n"
            "ℹ️ Ваш вопрос и ответ ИИ могут просматривать юристы сервиса."
        )

        try:
            conv = await conversation(user_request_text)

            summarize_conv = await analyze(conv)

            attempt = 0
            max_attempts = 3
            passed = False
            verdict = ""
            risks = ""
            sources = []

            while not passed and attempt < max_attempts:
                attempt += 1
                verdict, sources = await pass_a_verdict_with_sources(summarize_conv)

                risks = await risk_estimate_and_forecast(summarize_conv, verdict)

                _, passed = await review_func(verdict, risks)

            # Выжимка — внутренний шаг для агентов, пользователю показываем только итог
            verdict, risks = clean_text(verdict), clean_text(risks)
            sources_text = format_sources(sources)
            response = (
                f"⚖️ Юридический вердикт:\n{verdict}\n\n"
                f"⚠️ Оценка рисков:\n{risks}"
            )
            if sources:
                response += f"\n\n📚 Источники:\n{sources_text}"

            # Сохраняем разговор, чтобы юристы видели его в своём боте (/aichats).
            # Ошибка записи не должна мешать пользователю получить ответ.
            try:
                await save_conversation(
                    user_telegram_id=update.effective_user.id,
                    telegram_username=update.effective_user.username,
                    account_username=getattr(account, "username", None),
                    question=user_request_text,
                    verdict=verdict,
                    risks=risks,
                    sources=sources_text,
                )
            except Exception:
                logger.exception("Не удалось сохранить разговор с ИИ")

            await processing_message.delete()

            parts = split_message(response)
            keyboard = sources_keyboard(sources)
            for i, part in enumerate(parts):
                # Кнопки скачивания — под последним сообщением
                await update.message.reply_text(
                    part, reply_markup=keyboard if i == len(parts) - 1 else None
                )

        except Exception as e:
            await processing_message.edit_text(f"Ошибка при обработке: {e}")
            raise

    async def send_document(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        query = update.callback_query
        await query.answer()
        doc_key = query.data.removeprefix(DOC_CALLBACK_PREFIX)
        if doc_key not in LEGAL_DOCS:
            await query.message.reply_text("Документ не найден.")
            return

        file_name, title = LEGAL_DOCS[doc_key]
        # После первой отправки Telegram выдаёт file_id — дальше шлём по нему, без повторной загрузки
        file_ids = context.bot_data.setdefault("doc_file_ids", {})
        if doc_key in file_ids:
            await query.message.reply_document(file_ids[doc_key], caption=title)
            return

        path = DATA_DIR / file_name
        if not path.exists():
            await query.message.reply_text(f"Файл «{title}» сейчас недоступен для скачивания.")
            return
        with path.open("rb") as f:
            msg = await query.message.reply_document(f, filename=file_name, caption=title)
        file_ids[doc_key] = msg.document.file_id

    def get_handlers(self) -> list:
        return [
            CallbackQueryHandler(self.send_document, pattern=f"^{DOC_CALLBACK_PREFIX}"),
            ConversationHandler(
                entry_points=[CommandHandler("ask_AI", self.request_command)],
                states={
                    WAITING_TEXT: [
                        MessageHandler(filters.TEXT & ~filters.COMMAND, self.receive_text)
                    ],
                },
                fallbacks=[CommandHandler("cancel", self.cancel)],
                allow_reentry=True,
            )
        ]