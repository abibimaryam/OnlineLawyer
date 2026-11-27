import os
import asyncio
import logging
from dotenv import load_dotenv
from llama_index.llms.google_genai import GoogleGenAI
from llama_index.core.agent.workflow import AgentWorkflow
from duckduckgo_search import DDGS
from llama_index.core.workflow import Context
from llama_parse import LlamaParse
from llama_index.core import (
    VectorStoreIndex,
    SimpleDirectoryReader,
    StorageContext,
    load_index_from_storage
)
from llama_index.core.embeddings import resolve_embed_model
from llama_index.core.tools import QueryEngineTool, ToolMetadata
from llama_index.embeddings.huggingface import HuggingFaceEmbedding
from llama_index.core import Settings
from pathlib import Path
from functools import lru_cache
import re

# Настройка логгирования
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Загрузка .env
load_dotenv()

# Инициализация LLM с использованием Gemini API.
# Создаётся лениво при первом обращении: конструктор GoogleGenAI делает запрос к API,
# поэтому импорт модуля (бот, тесты) не должен требовать сети и валидного ключа.
@lru_cache(maxsize=1)
def get_llm() -> GoogleGenAI:
    return GoogleGenAI(
        model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
        api_key=os.getenv("GEMINI_API_KEY"),
    )

# Поисковый инструмент
def _ddgs_text(query: str) -> list[dict]:
    with DDGS(timeout=5) as ddgs:
        return list(ddgs.text(query, max_results=3))


async def _web_search(query: str) -> list[dict]:
    # DDGS синхронный: запускаем в отдельном потоке, чтобы не блокировать бота,
    # а при недоступности DuckDuckGo возвращаем пустой результат вместо исключения.
    try:
        return await asyncio.to_thread(_ddgs_text, query)
    except Exception as e:
        logger.warning("Поиск в интернете недоступен: %s", e)
        return []


def _format_web_results(results: list[dict]) -> str:
    if not results:
        return "Поиск в интернете сейчас недоступен. Отвечай на основе правовой базы и своих знаний."
    return "\n".join(f"{r['body']}\nИсточник: {r['href']}" for r in results)


async def search_tool(query: str) -> str:
    """Поиск информации в интернете."""
    return _format_web_results(await _web_search(query))


# Документы векторной базы: короткий ключ -> (PDF-файл в ./data, название для пользователя).
# Ключ короткий и латиницей, потому что идёт в callback_data кнопки (лимит Telegram — 64 байта).
DATA_DIR = Path(__file__).parent / "data"
LEGAL_DOCS = {
    "const": ("constitution_uz.pdf", "Конституция Республики Узбекистан"),
    "nk": ("НАЛОГОВЫЙ КОДЕКС.pdf", "Налоговый кодекс РУз"),
    "uk": ("УГОЛОВНЫЙ КОДЕКС.pdf", "Уголовный кодекс РУз"),
    "koao": ("КОДЕКС ОБ АДМИНИСТРАТИВНОЙ ОТВЕТСТВЕННОСТИ.pdf",
             "Кодекс РУз об административной ответственности"),
    "gpk": ("ГРАЖДАНСКИЙ ПРОЦЕССУАЛЬНЫЙ КОДЕКС.pdf", "Гражданский процессуальный кодекс РУз"),
    "tk": ("ТАМОЖЕННЫЙ КОДЕКС.pdf", "Таможенный кодекс РУз"),
    "gk1": ("ГРАЖДАНСКИЙ КОДЕКС часть 1.pdf", "Гражданский кодекс РУз (часть первая)"),
    "uik": ("УГОЛОВНО-ИСПОЛНИТЕЛЬНЫЙ КОДЕКС.pdf", "Уголовно-исполнительный кодекс РУз"),
    "zk": ("ЗЕМЕЛЬНЫЙ КОДЕКС.pdf", "Земельный кодекс РУз"),
    "vk": ("ВОЗДУШНЫЙ КОДЕКС.pdf", "Воздушный кодекс РУз"),
}
_DOC_KEY_BY_FILE = {file_name: key for key, (file_name, _) in LEGAL_DOCS.items()}

PLAIN_TEXT_RULES = (
    "Пиши простым текстом для Telegram, без Markdown: не используй символы * # _ `, "
    "таблицы и горизонтальные линии. Списки оформляй через «• »."
)


def clean_text(text: str) -> str:
    """Убирает Markdown, если модель всё-таки его вставила: **, ##, таблицы, ---."""
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if re.fullmatch(r"[-*_=]{3,}", stripped):                 # горизонтальные линии
            continue
        if re.fullmatch(r"\|?[\s:|-]+\|?", stripped) and "-" in stripped:  # разделитель таблицы
            continue
        if stripped.startswith("|") and stripped.endswith("|"):   # строка таблицы -> «a — b — c»
            cells = [c.strip() for c in stripped.strip("|").split("|") if c.strip()]
            line = "• " + " — ".join(cells)
        line = re.sub(r"^\s*#{1,6}\s*", "", line)                 # заголовки
        line = re.sub(r"^(\s*)[*-]\s+", r"\1• ", line)            # маркеры списков
        line = re.sub(r"\*\*|__|`", "", line)                     # жирный, код
        line = re.sub(r"(?<!\w)\*(\S[^*]*?)\*(?!\w)", r"\1", line)  # курсив *текст*
        lines.append(line.rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


_ARTICLE_RE = re.compile(r"Статья\s+(\d+(?:[-–]\d+)?)")


def format_sources(sources: list[dict], limit: int = 8) -> str:
    """Список источников: кодексы — название и статьи, интернет — название и ссылка."""
    lines = []
    for src in sources[:limit]:
        title = src["title"]
        if src.get("articles"):
            title += ", ст. " + ", ".join(src["articles"])
        lines.append(f"• {title} — {src['url']}" if src.get("url") else f"• {title}")
    return "\n".join(lines)

# Агент-интервьюер
def create_interviewer():
    interviewer = AgentWorkflow.from_tools_or_functions(
        tools_or_functions=[search_tool],
        llm=get_llm(),
        system_prompt=(
            "Ты — профессиональный юрист. Твоя задача — оказывать первичную юридическую консультацию пользователю, "
            "задавая уточняющие вопросы, чтобы понять суть ситуации. Общайся кратко, по существу, без эмоций. "
            "Если нужны сведения, которых нет, используй поисковик. Не давай медицинских или психологических советов."
        ),
    )
    return interviewer, Context(interviewer)

# Инициализация или загрузка векторной базы.
# Кэшируется: модель эмбеддингов (~1.6 ГБ) и индекс (~95 МБ) грузятся один раз за запуск бота,
# а не при каждом вызове pass_a_verdict.
@lru_cache(maxsize=1)
def init_query_engine():
    persist_dir = "./vector_index"
    MODEL_CACHE_DIR = Path.home() / ".my_models" / "sbert_large_mt_nlu_ru"
    MODEL_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    Settings.embed_model = HuggingFaceEmbedding(
        model_name="sberbank-ai/sbert_large_mt_nlu_ru",
        cache_folder=str(MODEL_CACHE_DIR),  # явно указываем путь для кэширования
        device="cpu"
    )
    if os.path.exists(persist_dir):
        logger.info("Загружаем существующий индекс...")
        storage_context = StorageContext.from_defaults(persist_dir=persist_dir)
        vector_index = load_index_from_storage(storage_context)
    else:
        logger.info("Создаём новый индекс...")

        parser = LlamaParse(result_type="markdown") # type: ignore
        file_extractor = {".pdf": parser}
        documents = SimpleDirectoryReader(
            input_dir="./data",
            file_extractor={".pdf": LlamaParse()}
        ).load_data()
        vector_index = VectorStoreIndex.from_documents(documents, embed_model=Settings.embed_model)
        vector_index.storage_context.persist(persist_dir=persist_dir)
    return vector_index.as_query_engine(llm=get_llm())

# === НОВАЯ ФУНКЦИЯ: conversation() для Telegram ===
async def conversation(user_input: str):
    """
    Принимает текст от пользователя из Telegram и возвращает историю диалога.
    """
    history = []
    hello = "Здравствуйте, расскажите о своей проблеме"
    history.append({"role": "assistant", "content": hello})
    history.append({"role": "user", "content": user_input})
    return history

# Анализ истории
async def analyze(conv):
    analyzer = AgentWorkflow.from_tools_or_functions(
        tools_or_functions=[search_tool],
        llm=get_llm(),
        system_prompt=(
            "Ты — умный помощник, который анализирует историю переписки пользователя с ИИ. "
            "На основе диалога ты должен сделать краткую выжимку основных тем, вопросов и выводов. "
            "Если были даны советы или действия, кратко опиши их."
        )
    )
    prompt = f"Проанализируй следующую историю переписки и сделай краткое содержание:\n{conv}"
    try:
        summarize_conv = await analyzer.run(prompt)
    except Exception as e:
        summarize_conv = f"Ошибка при создании краткой выжимки: {e}"
    return str(summarize_conv)

# Вынесение юридического вердикта
async def pass_a_verdict(summarize_conv):
    verdict, _ = await pass_a_verdict_with_sources(summarize_conv)
    return verdict


async def pass_a_verdict_with_sources(summarize_conv) -> tuple[str, list[dict]]:
    """Возвращает вердикт и список источников, которыми реально пользовался агент."""
    # Первая загрузка модели и индекса долгая и синхронная — в отдельном потоке, чтобы не вешать бота
    query_engine = await asyncio.to_thread(init_query_engine)
    sources: list[dict] = []
    by_doc: dict[str, dict] = {}
    seen_urls: set[str] = set()

    async def legal_documents_search(query: str) -> str:
        """Поиск и извлечение информации из Конституции, кодексов и других правовых документов Узбекистана."""
        response = await query_engine.aquery(query)
        for node in getattr(response, "source_nodes", []):
            file_name = node.metadata.get("file_name", "")
            doc_key = _DOC_KEY_BY_FILE.get(file_name)
            title = LEGAL_DOCS[doc_key][1] if doc_key else (file_name or "Правовая база")
            src = by_doc.get(title)
            if src is None:
                src = by_doc[title] = {"title": title, "doc_key": doc_key, "articles": []}
                sources.append(src)
            for art in _ARTICLE_RE.findall(node.get_content())[:3]:
                if art not in src["articles"]:
                    src["articles"].append(art)
        return str(response)

    async def web_search(query: str) -> str:
        """Поиск информации в интернете."""
        results = await _web_search(query)
        for r in results:
            if r["href"] not in seen_urls:
                seen_urls.add(r["href"])
                sources.append({"title": r.get("title") or r["href"], "url": r["href"]})
        return _format_web_results(results)

    query_engine_agent = AgentWorkflow.from_tools_or_functions(
        tools_or_functions=[legal_documents_search, web_search],
        llm=get_llm(),
        system_prompt=(
            "Ты — юридический ИИ-агент. У тебя есть доступ к базе правовых документов (Конституция, кодексы и т.д.) "
            "Республики Узбекистан. Используй эти документы, чтобы выносить юридически обоснованный вердикт по входящему вопросу. "
            "Твой ответ должен быть кратким, чётким и ссылаться на релевантные статьи при необходимости. "
            "Всегда отвечай на русском языке. Используй только правовой стиль из Узбекистана.\n"
            "Объём: не более 120 слов — суть и 2–4 практических совета. Без вступлений и повторов.\n"
            + PLAIN_TEXT_RULES
        ),
    )
    prompt = f"На основании следующего описания ситуации вынеси юридический вердикт:\n{summarize_conv}"
    try:
        verdict = await query_engine_agent.run(prompt)
    except Exception as e:
        verdict = f"Ошибка при вынесении вердикта: {e}"
    return str(verdict), sources

# Оценка рисков
async def risk_estimate_and_forecast(summarize_conv, verdict):
    estimater = AgentWorkflow.from_tools_or_functions(
        tools_or_functions=[search_tool],
        llm=get_llm(),
        system_prompt=(
            "Ты — юридический аналитик, специализирующийся на оценке правовых и репутационных рисков. "
            "На основе краткой выжимки диалога и юридического вердикта ты должен:\n"
            "- проанализировать ситуацию и определить потенциальные юридические, регуляторные и деловые риски,\n"
            "- оценить вероятность наступления последствий,\n"
            "- определить степень серьёзности риска (низкий, средний, высокий),\n"
            "- а также сделать прогноз дальнейшего развития ситуации с обоснованием.\n"
            "Если риски отсутствуют — сообщи об этом обоснованно.\n"
            "Всегда отвечай на русском языке, структурированно, с четкими пунктами.\n"
            "Объём: не более 80 слов. 2–3 главных риска, каждый одной строкой в виде "
            "«• Риск — вероятность, серьёзность», затем прогноз одним предложением.\n"
            + PLAIN_TEXT_RULES
        ),
    )
    prompt = (
        f"На основе следующей информации оцени возможные риски и сделай прогноз дальнейшего развития:\n"
        f"Краткая выжимка диалога:\n{summarize_conv}\n"
        f"Юридический вердикт:\n{verdict}\n"
        "Выведи список рисков с пояснениями и прогноз ситуации."
    )
    try:
        result = await estimater.run(prompt)
    except Exception as e:
        result = f"Ошибка при оценке рисков и прогнозе: {e}"
    return str(result)

# Проверка
async def review_func(verdict, risks):
    reviewer = AgentWorkflow.from_tools_or_functions(
        tools_or_functions=[search_tool],
        llm=get_llm(),
        system_prompt=(
            "Ты — юридический рецензент. Проверь корректность юридического вердикта и оценки рисков.\n"
            "- Убедись, что вердикт содержит юридически обоснованные выводы и при необходимости ссылается на нормы законодательства Узбекистана.\n"
            "- Проверь, насколько логична и обоснованна оценка рисков, есть ли в ней структура, прогноз, степень серьёзности.\n"
            "- Укажи, есть ли ошибки, недостатки, противоречия или упущения.\n"
            "- Если всё корректно, напиши обоснованное подтверждение этого.\n"
            "- Ответы намеренно короткие и без Markdown — краткость и простой текст не считаются недостатком.\n"
            "‼️ В конце своего ответа обязательно укажи одну из строк:\n"
            "[ПРОВЕРКА: ПРОЙДЕНА] — если всё корректно\n"
            "[ПРОВЕРКА: НЕ ПРОЙДЕНА] — если есть ошибки\n"
            "Ответ структурируй по пунктам, на русском языке."
        ),
    )
    prompt = (
        f"Вот юридический вердикт:\n{verdict}\n"
        f"Вот анализ рисков:\n{risks}\n"
        "Проверь оба документа и напиши развернутую юридическую рецензию."
    )
    try:
        review = await reviewer.run(prompt)
        review_text = str(review).strip()
        passed = "проверка: пройдена" in review_text.lower()
    except Exception as e:
        review_text = f"Ошибка при проверке: {e}"
        passed = False
    return review_text, passed