"""Async article classifier using Claude API — batch mode with Haiku for cost efficiency."""
from __future__ import annotations

import asyncio
import json as _json
import re
from dataclasses import dataclass, field

import anthropic

import config
import stats
from feeds import Article


class CreditBalanceError(RuntimeError):
    """Raised when the Anthropic account has insufficient credits."""


class DedupCheckError(RuntimeError):
    """Raised when the duplicate check itself is broken (every call failed)."""


# ── Shared API helpers ─────────────────────────────────────────────────────

def effort_options(model: str) -> dict:
    """Low effort keeps the 5.x models' built-in thinking (billed as output)
    short. Haiku 4.5 rejects the parameter."""
    return {} if "haiku-4-5" in model else {"output_config": {"effort": "low"}}


def response_text(response) -> str:
    """The answer text. The 5.x models may put a thinking block first, so
    content[0] isn't necessarily the answer. Raises if there is no answer
    (refusal, or max_tokens used up by thinking)."""
    text = "".join(b.text for b in response.content if b.type == "text").strip()
    if not text:
        raise RuntimeError(f"Claude returned no text (stop_reason={response.stop_reason})")
    return text


# ── Result model ───────────────────────────────────────────────────────────

@dataclass
class ClassificationResult:
    article:       Article
    approved:      bool
    criteria_met:  list[int]
    reason:        str
    tag:           str         # ארה"ב | ישראל | גלובלי
    importance:    int         # 1–10
    topics:        list[str] = field(default_factory=list)  # e.g. ["פד", "ריבית"]
    message:       str = ""           # filled by composer
    humanized_msg: str = ""           # filled by humanizer
    is_duplicate:  bool = False        # set by topic_dedup_filter

    @property
    def final_message(self) -> str:
        return self.humanized_msg or self.message


# ── Shared context paragraph ───────────────────────────────────────────────

_CONTEXT = """אתה עוזר ליוצר תוכן ישראלי שמנהל ערוץ יוטיוב ופודקאסט על שווקים פיננסיים, מגמות כלכליות וטכנולוגיה. הקהל שלו הוא ישראלים שמתעניינים בשווקים, השקעות ומגמות גלובליות — לא סוחרים מקצועיים אלא אנשים חכמים שרוצים להבין מה קורה בעולם ואיך זה משפיע עליהם.

ההודעות שאתה מנסח נשלחות בוואטסאפ לקהל שלו. המטרה היא לספק עדכון קצר, חכם ומעניין שגורם לאנשים להרגיש שהם מבינים מה קורה — לא להפחיד, לא למכור, לא ליצור FOMO. הטון הוא של חבר חכם שמסביר לך מה קורה בעולם."""


# ── Batch classification system prompt ────────────────────────────────────

_BATCH_SYSTEM = _CONTEXT + "\n\n" + """אתה מסנן כתבות כלכליות-פיננסיות לניוזלטר השקעות.

כתבה עוברת אם היא עונה על לפחות 3 מתוך 15 הקריטריונים:
1. השפעה מוחשית על המציאות
2. גיבוי בנתוני מאקרו
3. שיבוש תעשיות מסורתיות
4. טריגר רגולטורי מובהק
5. השפעה רוחבית
6. תמורות בשרשראות אספקה
7. שינוי בהתנהגות צרכנים
8. השקעות עתק בתשתיות
9. מיפוי מרוויחים ומפסידים
10. פתרון צווארי בקבוק גלובליים
11. אימוץ מוסדי נרחב
12. ניסוח נטול יח"צ
13. מבנה יסודי מול טרנד חולף
14. מעקב אחר זרימת ההון
15. פוטנציאל סיפורי ברור

כתבה נדחית אם: ידיעה כללית ללא השפעה, דעה שטחית, הייפ/יח"צ, ספורט/פוליטיקה ללא קשר כלכלי, רכילות.

ענה ב-JSON בלבד (ללא טקסט נוסף לפני או אחרי):
{"results":[{"id":1,"approved":true,"criteria":[1,5,14],"reason":"משפט קצר","tag":"ארה\\"ב","importance":7,"topics":["פד","ריבית"]},{"id":2,"approved":false,"criteria":[],"reason":"ידיעה שטחית","tag":"גלובלי","importance":2,"topics":[]}]}

כללים:
- tag חייב להיות בדיוק אחד מ: ארה"ב / ישראל / גלובלי
- importance: מספר שלם 1-10
- approved חייב להיות false אם criteria מכיל פחות מ-2 פריטים
- reason: משפט אחד קצר בעברית
- topics: עד 4 תגיות נושא בעברית"""


# ── Public entry points ────────────────────────────────────────────────────

async def classify_all(articles: list[Article]) -> list[ClassificationResult]:
    """Classify articles in batches using Haiku — drastically fewer API calls."""
    if not articles:
        return []

    client     = anthropic.AsyncAnthropic(api_key=config.ANTHROPIC_API_KEY)
    batch_size = config.CLASSIFIER_BATCH_SIZE
    batches    = [articles[i:i + batch_size] for i in range(0, len(articles), batch_size)]

    print(f"  Batches: {len(batches)} × ≤{batch_size} articles → {config.NEWS_CLASSIFIER_MODEL}")

    semaphore = asyncio.Semaphore(config.MAX_CONCURRENT_CLAUDE)

    async def _run_batch(batch: list[Article]) -> list[ClassificationResult]:
        async with semaphore:
            return await _classify_batch(client, batch)

    batch_results = await asyncio.gather(*[_run_batch(b) for b in batches], return_exceptions=True)

    out: list[ClassificationResult] = []
    for res in batch_results:
        if isinstance(res, CreditBalanceError):
            raise res
        if isinstance(res, Exception):
            print(f"  [classifier] ⚠ Batch error: {res}")
        else:
            out.extend(res)
    return out


# ── Batch API call ─────────────────────────────────────────────────────────

async def _classify_batch(
    client:      anthropic.AsyncAnthropic,
    articles:    list[Article],
    attempt:     int = 1,
    max_retries: int = 3,
) -> list[ClassificationResult]:
    articles_text = "\n\n".join(
        f"[{i+1}] כותרת: {a.title}\nמקור: {a.source}\nתקציר: {a.summary[:300]}"
        for i, a in enumerate(articles)
    )

    try:
        response = await client.messages.create(
            model=config.NEWS_CLASSIFIER_MODEL,
            max_tokens=8192,   # includes thinking
            **effort_options(config.NEWS_CLASSIFIER_MODEL),
            system=_BATCH_SYSTEM,
            messages=[{
                "role": "user",
                "content": f"סנן את {len(articles)} הכתבות הבאות:\n\n{articles_text}",
            }],
        )
        stats.record(
            response.usage.input_tokens,
            response.usage.output_tokens,
            model=config.NEWS_CLASSIFIER_MODEL,
        )
        return _parse_batch(response_text(response), articles)

    except anthropic.RateLimitError:
        if attempt < max_retries:
            wait = (2 ** (attempt - 1)) * 5
            print(f"  [classifier] Rate limited — retrying batch in {wait}s…")
            await asyncio.sleep(wait)
            return await _classify_batch(client, articles, attempt + 1, max_retries)
        raise

    except anthropic.APIStatusError as exc:
        if exc.status_code == 400 and "credit balance is too low" in str(exc).lower():
            raise CreditBalanceError(
                f"Anthropic credit balance is too low — נא לטעון קרדיטים בחשבון. ({exc})"
            ) from exc
        if exc.status_code >= 500 and attempt < max_retries:
            wait = (2 ** (attempt - 1)) * 3
            await asyncio.sleep(wait)
            return await _classify_batch(client, articles, attempt + 1, max_retries)
        raise


# ── Batch response parser ──────────────────────────────────────────────────

def _parse_batch(raw: str, articles: list[Article]) -> list[ClassificationResult]:
    # Extract JSON object (Claude sometimes adds a preamble)
    json_match = re.search(r'\{.*\}', raw, re.DOTALL)
    if not json_match:
        print(f"  [classifier] ⚠ No JSON found in batch response — rejecting {len(articles)} articles")
        return _reject_all(articles)

    try:
        data        = _json.loads(json_match.group())
        results_map = {int(r["id"]): r for r in data.get("results", [])}
    except (_json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        print(f"  [classifier] ⚠ Batch JSON parse error ({exc}) — rejecting {len(articles)} articles")
        return _reject_all(articles)

    out: list[ClassificationResult] = []
    for i, article in enumerate(articles):
        r        = results_map.get(i + 1, {})
        criteria = [int(c) for c in r.get("criteria", []) if str(c).isdigit()]
        approved = bool(r.get("approved", False)) and len(criteria) >= 2
        tag_raw  = r.get("tag", "גלובלי")
        tag      = tag_raw if tag_raw in ('ארה"ב', "ישראל", "גלובלי") else "גלובלי"
        try:
            importance = min(max(int(r.get("importance", 5)), 1), 10)
        except (TypeError, ValueError):
            importance = 5
        topics = [t.strip() for t in r.get("topics", []) if isinstance(t, str) and t.strip()]

        out.append(ClassificationResult(
            article=article,
            approved=approved,
            criteria_met=criteria,
            reason=str(r.get("reason", "")).strip(),
            tag=tag,
            importance=importance,
            topics=topics[:4],
        ))
    return out


def _reject_all(articles: list[Article]) -> list[ClassificationResult]:
    return [
        ClassificationResult(
            article=a, approved=False, criteria_met=[],
            reason="batch parse error", tag="גלובלי", importance=1,
        )
        for a in articles
    ]


# ── Broad topic categories ─────────────────────────────────────────────────

# Maps a canonical category name to keywords that identify it.
# Matching is case-insensitive and substring-based.
_BROAD_CATEGORIES: dict[str, list[str]] = {
    "תשואות_אגח": [
        'אג"ח', "אגח", "תשואות", "תשואה", "bond", "bonds", "yield", "yields",
        "treasuries", "treasury", "ממשלתי", "ממשלתיות", "שוק האג",
    ],
    "נפט_אנרגיה": [
        "נפט", "איראן", 'אופ"ק', "opec", "oil", "crude", "energy", "אנרגיה",
        "גז טבעי", "natural gas",
    ],
    "ai_שבבים": [
        "ai", "בינה מלאכותית", "שבבים", "nvidia", "נבידיה", "nvda", "chips",
        "semiconductor", "מוליכים למחצה", "openai", "anthropic", "llm", "גנרטיבי",
    ],
    "ריבית_פד": [
        "פד", "ריבית", "פדרל ריזרב", "fed", "federal reserve", "fomc",
        "interest rate", "ריביות", "בנק מרכזי",
    ],
    "דולר_מטבעות": [
        "דולר", "מטבע", "שקל", "יורו", "dollar", "currency", "forex", "ין",
    ],
    "מניות_שוק": [
        "s&p", "spx", "נאסדק", "nasdaq", "דאו", "dow", "מניות", "בורסה",
        "wall street", "שוק מניות", "equity", "equities",
    ],
    "סין_סחר": [
        "סין", "סחר", "מכסים", "china", "trade", "tariffs", "customs", "יבוא",
        "יצוא", "export", "import",
    ],
    "אינפלציה_מאקרו": [
        "אינפלציה", "cpi", "pce", "מדד מחירים", "inflation", "deflation",
        "מאקרו", "gdp", "תמ\"ג",
    ],
    "קריפטו": [
        "קריפטו", "ביטקוין", "אתריום", "crypto", "bitcoin", "ethereum",
        "blockchain", "בלוקצ'יין",
    ],
    "נדלן": [
        "נדל\"ן", "נדלן", "דיור", "משכנתא", "real estate", "housing", "mortgage",
        "שכר דירה",
    ],
    "ישראל_כלכלה": [
        "ישראל", "ממשלת ישראל", "בנק ישראל", "כלכלת ישראל", "שוק ישראלי",
        "מלחמה", "ביטחון",
    ],
    "פנסיה_ביטוח_לאומי": [
        "פנסיה", "פנסיות", "ביטוח לאומי", "ביטחון סוציאלי", "סוציאל סקיוריטי",
        "סוציאל סיקיוריטי", "social security", "pension", "retirement",
        "קצבה", "קצבאות", "פרישה",
    ],
}


def _topics_to_broad_categories(topics: list[str]) -> set[str]:
    """Map article topic tags to broad canonical category names."""
    cats: set[str] = set()
    topics_lower = [t.lower() for t in topics]
    for cat, keywords in _BROAD_CATEGORIES.items():
        for kw in keywords:
            if any(kw.lower() in t for t in topics_lower):
                cats.add(cat)
                break
    return cats


# ── Topic deduplication ────────────────────────────────────────────────────

def _topic_check_system() -> str:
    window_desc = (
        f"{config.TOPIC_DEDUP_HOURS // 24} הימים" if config.TOPIC_DEDUP_HOURS % 24 == 0
        else f"{config.TOPIC_DEDUP_HOURS} השעות"
    )
    return _CONTEXT + "\n\n" + f"""אתה בודק האם כתבה חדשה היא *אותו סיפור* כמו אחת הכתבות הממוספרות שכבר נשלחו ב-{window_desc} האחרונות.

"אותו סיפור" = אותו אירוע / עסקה / הכרזה ספציפיים — גם ממקור אחר, בכותרת אחרת, כניתוח או פרשנות נוספים,
או עם עוד פרטים ומספרים על אותו אירוע (למשל ציוץ או כתבה נוספת על עסקה שכבר דווחה).
גם נושא איטי (ריבית, תשואות אג"ח, אינפלציה) שחוזר על אותה מסקנה כמה ימים אחרי — "תשואות עלו שוב",
"המחיר עלה עוד קצת" — הוא אותו סיפור.
"סיפור חדש" = כל דבר אחר — כולל אירוע חדש ספציפי באותו נושא רחב (נתון חדש שפורסם, החלטה שהתקבלה,
הכרזה רשמית, שינוי כיוון). נושא רחב משותף (למשל "AI", "נפט", "סין") לא הופך כתבה לכפילות,
וגם לא אותה חברה בלבד — שתי ידיעות שונות על Anthropic, או מתקפה בים האדום מול שחרור מלאי דיזל,
הן סיפורים שונים. כפילות רק כשזה אותו אירוע עצמו.

שלב רשמי חדש = סיפור חדש, פעם אחת בלבד: כשגוף רשמי עשה צעד נוסף בתהליך שכבר דווח (הצעת חוק עברה הצבעה
בבית הנבחרים, בסנאט או בקונגרס, נחתמה או נכנסה לתוקף; החלטת ריבית התקבלה; נתון שחיכו לו פורסם; רגולטור או בית משפט
הכריע; עסקה נחתמה או בוטלה) ואף הודעה קודמת לא דיווחה שהצעד הזה כבר קרה — ענה "חדש".
אם הודעה קודמת כבר דיווחה על הצעד, כל כתבה נוספת עליו היא אותו סיפור: תגובת המניות, פרשנות, "מה הלאה",
תגובה צפויה של מדינה אחרת. גם ציפייה לצעד שעוד לא קרה ("לקראת הנתון", "בדרך לאישור") אינה שלב חדש.
הודעה מקדימה אינה דיווח על התוצאה: אם נשלח "מה לצפות מהחלטת הריבית היום" ועכשיו ההחלטה התקבלה, או "ממתינים
לנתון" ועכשיו הנתון פורסם — זה "חדש".

פורמט תשובה — אחד משניים בלבד, בלי הסבר:
- "חדש" — אם אין כתבה ממוספרת שהיא אותו סיפור (ברירת המחדל).
- המספר של הכתבה הקודמת שהיא אותו סיפור (למשל "7") — רק אם אתה יכול להצביע על כתבה ספציפית כזו."""


async def topic_dedup_filter(
    approved: list[ClassificationResult],
    recent_sent: list[dict],
) -> list[ClassificationResult]:
    """Remove articles that are the same story as something sent in the last
    config.TOPIC_DEDUP_HOURS hours. Claude must cite the specific numbered
    sent article the new one duplicates; anything without a valid citation
    is kept.

    A failed check holds the article back for this run (it isn't logged as
    sent, so it is reconsidered next run), while a real duplicate gets
    is_duplicate=True so main.py can remember it; if every check failed, raises
    DedupCheckError so the run shows red. It used to let articles through on
    error: when anthropic 2.x dropped the `temperature` argument, every check
    failed and the bot ran with no dedup at all until 2026-12-23, sending one
    chip-export bill 6 times.

    (The earlier yes/no version — "does it bring a specific new
    event?" — answered "no" for unrelated stories too, e.g. a fresh trade
    deficit print on 2026-10-06; main.py then force-sent the top article
    anyway, which is how one Google/Constellation deal went out 3 times.
    Same fix as morning_brief_composer.cross_day_dedup_filter.)"""
    if not recent_sent or not approved:
        return approved

    # NOTE: this used to skip straight to `return r` (no Claude call at all)
    # unless the new article's topics already overlapped a recently-sent
    # article's broad category or exact topic string. That gate missed real
    # duplicates whenever the batch classifier labeled the same underlying
    # story differently across runs (e.g. "ביטחון סוציאלי" vs "סוציאל
    # סיקיוריטי" for Social Security) — topic labels aren't consistent
    # enough to safely decide "definitely not the same topic" without
    # asking Claude. So every approved article is now checked against
    # recent_sent unconditionally; the cost is one TOPIC_DEDUP_MODEL call per
    # approved article (capped at MAX_ARTICLES_PER_RUN) per run.
    # The opening of each sent message is included because titles alone are
    # often too different to match (e.g. CNBC "Google enters 3.6-GW power deal
    # with Constellation" vs a tweet "$GOOGL and $CEG signed a 20-year nuclear
    # deal") — the same story slipped through as "new" on 2026-10-06.
    recent_context = "\n".join(
        f"{i}. {m['title']} | נושאים: {', '.join(m.get('topics', ['—']))}"
        f" | {' '.join(m.get('message', '').split())[:160]}"
        for i, m in enumerate(recent_sent, 1)
    )

    client    = anthropic.AsyncAnthropic(api_key=config.ANTHROPIC_API_KEY)
    semaphore = asyncio.Semaphore(config.MAX_CONCURRENT_CLAUDE)

    async def _check_one(r: ClassificationResult) -> ClassificationResult | None:
        print(f"  [topic-dedup] 🔍 Checking '{r.article.title[:55]}'")

        async with semaphore:
            try:
                resp = await client.messages.create(
                    model=config.TOPIC_DEDUP_MODEL,
                    max_tokens=2048,   # includes thinking
                    **effort_options(config.TOPIC_DEDUP_MODEL),
                    system=_topic_check_system(),
                    messages=[{"role": "user", "content":
                        f"כתבה חדשה: {r.article.title}\n"
                        f"תקציר: {(r.article.summary or r.final_message or '—')[:300]}\n"
                        f"נושאים: {', '.join(r.topics)}\n\n"
                        f"כתבות שנשלחו ב-{config.TOPIC_DEDUP_HOURS} השעות האחרונות:\n{recent_context}\n\n"
                        'האם זה אותו סיפור כמו אחת הכתבות הממוספרות? ענה "חדש" או מספר.'
                    }],
                )
                stats.record(
                    resp.usage.input_tokens,
                    resp.usage.output_tokens,
                    model=config.TOPIC_DEDUP_MODEL,
                )
                answer = response_text(resp)
            except anthropic.APIStatusError as exc:
                if exc.status_code == 400 and "credit balance is too low" in str(exc).lower():
                    raise CreditBalanceError(
                        f"Anthropic credit balance is too low — נא לטעון קרדיטים בחשבון. ({exc})"
                    ) from exc
                raise

        m = re.match(r"\s*(\d+)", answer)
        if m and 1 <= int(m.group(1)) <= len(recent_sent):
            dup = recent_sent[int(m.group(1)) - 1]
            r.is_duplicate = True
            print(f"  [topic-dedup] ⏭ Skipping '{r.article.title[:55]}' — same as '{dup['title'][:55]}'")
            return None
        return r

    tasks   = [_check_one(r) for r in approved]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    out: list[ClassificationResult] = []
    failed = 0
    for r, item in zip(approved, results):
        if isinstance(item, CreditBalanceError):
            raise item
        if isinstance(item, Exception):
            failed += 1
            last_error = item
            print(f"  [topic-dedup] ⚠ Check failed, holding back '{r.article.title[:40]}': {item!r}")
        elif item is not None:
            out.append(item)
    if failed == len(approved):
        raise DedupCheckError(f"all {failed} duplicate check(s) failed — last error: {last_error!r}") from last_error
    return out


def within_batch_dedup(approved: list[ClassificationResult]) -> list[ClassificationResult]:
    """Remove same-topic duplicates within a single batch using broad categories.

    Assumes `approved` is already sorted by importance (desc).
    Keeps the first (highest-importance) article per broad category.
    Falls back to exact topic matching for topics outside known categories.
    """
    seen_broad_cats: set[str] = set()
    seen_exact_topics: set[str] = set()
    out: list[ClassificationResult] = []
    for r in approved:
        if not r.topics:
            out.append(r)
            continue
        article_broad_cats = _topics_to_broad_categories(r.topics)
        if article_broad_cats:
            overlap = article_broad_cats & seen_broad_cats
            if overlap:
                print(f"  [batch-dedup] ⏭ Skipping '{r.article.title[:55]}' — categories {overlap} already in batch")
                continue
            seen_broad_cats.update(article_broad_cats)
        else:
            overlap = set(r.topics) & seen_exact_topics
            if overlap:
                print(f"  [batch-dedup] ⏭ Skipping '{r.article.title[:55]}' — topics {overlap} already in batch")
                continue
        seen_exact_topics.update(r.topics)
        out.append(r)
    return out
