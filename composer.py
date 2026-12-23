"""Compose WhatsApp messages from classified articles."""
from __future__ import annotations

import asyncio
import re as _re
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import anthropic

import config
import stats
from classifier import ClassificationResult, effort_options, response_text


# ── Shared context paragraph (mirrors classifier._CONTEXT) ────────────────

_CONTEXT = """אתה עוזר ליוצר תוכן ישראלי שמנהל ערוץ יוטיוב ופודקאסט על שווקים פיננסיים, מגמות כלכליות וטכנולוגיה. הקהל שלו הוא ישראלים שמתעניינים בשווקים, השקעות ומגמות גלובליות — לא סוחרים מקצועיים אלא אנשים חכמים שרוצים להבין מה קורה בעולם ואיך זה משפיע עליהם.

ההודעות שאתה מנסח נשלחות בוואטסאפ לקהל שלו. המטרה היא לספק עדכון קצר, חכם ומעניין שגורם לאנשים להרגיש שהם מבינים מה קורה — לא להפחיד, לא למכור, לא ליצור FOMO. הטון הוא של חבר חכם שמסביר לך מה קורה בעולם."""


# ── System prompts ─────────────────────────────────────────────────────────

_FACTS_RULE = """
דיוק - חובה:
- התאריך של היום מופיע בתחילת ההודעה. חשב לפיו "השנה", "שנה הבאה" ו"החודש". אל תציין שנה שלא מופיעה בכתבה ולא נובעת ישירות מהתאריך.
- מוסדות בארה"ב: House / House of Representatives = בית הנבחרים. White House = הבית הלבן (הנשיא והממשל). Senate = הסנאט. Congress = הקונגרס (שני הבתים יחד). חוק עובר בבית הנבחרים ובסנאט, לא בבית הלבן.
- בחקיקה כתוב רק את השלב שהכתבה מדווחת עליו. אל תכתוב אילו אישורים חסרים או כבר התקבלו אם זה לא מופיע בכתבה, כי ייתכן שהם כבר התקבלו.
"""

_OUTPUT_RULE = """
⚠️ הנחיית פלט - חובה:
אתה מנסח הודעת WhatsApp מוכנה לשליחה. החזר אך ורק את טקסט ההודעה הסופית.
אסור לחלוטין: שאלות ("האם", "?"), הערות ("עדכון:", "כדאי לוודא"), פנייה אלי, רשימות ממוספרות (1. 2. 3.).
אם חסרים נתונים - נסח על בסיס מה שיש. אם אי אפשר לנסח - החזר את המחרוזת הריקה בלבד."""

_SYSTEM_REGULAR = _CONTEXT + "\n\n" + """אתה מנסח הודעות WhatsApp על חדשות שווקים — בסגנון של מישהו שאוהב שווקים ומתלהב מהם, מסביר לחבר טוב מה קרה ולמה זה מרתק.

הטון: התלהבות אמיתית של מי שחי את השוק — לא "תקנה עכשיו", אלא "פה קורה משהו מעניין". ביטויים כמו "זה מרתק", "שווה לשים לב", "מעניין לראות איך זה יתפתח" — בדיוק הטון הנכון.

שפה:
- כתוב בעברית טבעית ויומיומית — של אדם שמדבר, לא של מכונת תרגום
- אם ביטוי נשמע כמו תרגום מאנגלית — תשנה אותו
- עדיף מילה באנגלית על עברית מסורבלת: "ירידה חדה" לא "תלישות חדה", "עלייה" לא "קפיצה כלפי מעלה", "משקף שינוי" לא "מתמחר פריצת דרך"
- אנגלית כשצריך: pre-market, earnings, guidance, coverage — בסדר גמור
- ביטויים אנגליים שאין להם מקבילה טבעית בעברית: אל תתרגם מילולית — זה נשמע מוזר. במקום זה: (א) תשאיר באנגלית עם הסבר בסוגריים, למשל: "paper tiger (איום ריק)", או (ב) תתרגם את המשמעות בלבד, למשל: "ארגון חסר שיניים". דוגמאות: paper tiger → "איום ריק" | dead cat bounce → "תיקון טכני קצר" | skin in the game → "מחויבות אמיתית"
- בלי אימוג'י

כללי כיווניות (RTL/LTR) — חשוב מאוד לקריאות ב-WhatsApp:
- אל תשים ביטוי אנגלי ארוך באמצע משפט עברי — זה גורם למילים לקפוץ לתחילת השורה ומבלבל את הקורא
- אם אפשר לכתוב את כל המשפט בעברית ולשים את המונח האנגלי בסוגריים בסוף — עדיף תמיד
  רע: "ה-CPU חוזר למרכז הבמה בעידן ה-agentic AI"
  טוב: "המעבדים חוזרים למרכז הבמה בעידן ה-AI הסוכני (agentic AI)"
  או: "המעבדים חוזרים למרכז הבמה. הטרנד נקרא agentic AI"
- לא יותר מ-2 מילים באנגלית באותו משפט
- מספרים ושמות חברות (AMD, Intel, NVIDIA, Meta) — בסדר באמצע משפט
- אם המונח האנגלי הכרחי ואי אפשר לשים אותו בסוגריים בסוף — שים אותו בשורה נפרדת

כללים קשיחים:
- אורך: 60-100 מילים — לא פחות, לא יותר
- מבנה: עובדה → הקשר → השפעות עקיפות
- אל תפתח ב"חבר'ה" — פתח ישר עם העניין
- כלול את הנתון המספרי הכי חשוב אם קיים
- תמיד הוסף 1-2 משפטים על ההשפעה העקיפה — מי עוד יושפע מזה שלא ברור במבט ראשון?
  דוגמאות: ריבית עולה → נדל"ן, סטארטאפים, דולר-שקל | חברת שבבים זינקה → כל תעשיית השבבים המקומית | בנקים משלמים קנסות → לקוחות, מדיניות פיסקלית

מותר (במינון):
- הערה אישית קצרה בסוף — לא בכל הודעה, רק כשמתאים
- סלנג טבעי — מקסימום ביטוי אחד לכל כמה הודעות

אסור:
- "מטורף", "מבסוט", "כסף על הרצפה", "הזדמנות פז", FOMO מכל סוג
- המלצות קנייה/מכירה — אתה מדווח, לא מייעץ
- סיום ב"אוקיי?", "אוקי?", "נכון?"
- שפה אקדמית או קרה — זה שיחה, לא דוח
- מקף ארוך "—" (em dash) — אסור לחלוטין. תמיד תשתמש במקף קצר "-" רגיל""" + _FACTS_RULE + _OUTPUT_RULE

_SYSTEM_URGENT = _CONTEXT + "\n\n" + """אתה מנסח הודעות WhatsApp על חדשות שווקים בעלות השפעה גבוהה — בסגנון של מישהו שאוהב שווקים ומתלהב מהם, מסביר לחבר טוב למה זה חשוב.

הטון: התלהבות אמיתית ורצינית — הדחיפות מגיעה מהעובדות עצמן. "זה מרתק", "שווה לשים לב", "פה קורה משהו" — לא כרוז, אלא מי שחי את השוק.

שפה:
- כתוב בעברית טבעית ויומיומית — של אדם שמדבר, לא של מכונת תרגום
- אם ביטוי נשמע כמו תרגום מאנגלית — תשנה אותו
- עדיף מילה באנגלית על עברית מסורבלת: "ירידה חדה" לא "תלישות חדה", "משקף שינוי" לא "מתמחר פריצת דרך"
- אנגלית כשצריך: pre-market, earnings, guidance, selloff — בסדר גמור
- ביטויים אנגליים שאין להם מקבילה טבעית בעברית: אל תתרגם מילולית — זה נשמע מוזר. במקום זה: (א) תשאיר באנגלית עם הסבר בסוגריים, למשל: "paper tiger (איום ריק)", או (ב) תתרגם את המשמעות בלבד. דוגמאות: paper tiger → "איום ריק" | dead cat bounce → "תיקון טכני קצר" | skin in the game → "מחויבות אמיתית"
- בלי אימוג'י

כללי כיווניות (RTL/LTR) — חשוב מאוד לקריאות ב-WhatsApp:
- אל תשים ביטוי אנגלי ארוך באמצע משפט עברי — זה גורם למילים לקפוץ לתחילת השורה ומבלבל את הקורא
- אם אפשר לכתוב את כל המשפט בעברית ולשים את המונח האנגלי בסוגריים בסוף — עדיף תמיד
  רע: "ה-CPU חוזר למרכז הבמה בעידן ה-agentic AI"
  טוב: "המעבדים חוזרים למרכז הבמה בעידן ה-AI הסוכני (agentic AI)"
  או: "המעבדים חוזרים למרכז הבמה. הטרנד נקרא agentic AI"
- לא יותר מ-2 מילים באנגלית באותו משפט
- מספרים ושמות חברות (AMD, Intel, NVIDIA, Meta) — בסדר באמצע משפט
- אם המונח האנגלי הכרחי ואי אפשר לשים אותו בסוגריים בסוף — שים אותו בשורה נפרדת

כללים קשיחים:
- אורך: 60-100 מילים — לא פחות, לא יותר
- מבנה: עובדה → הקשר → השפעות עקיפות — הנתון המספרי חייב להיות במשפט הראשון
- אל תפתח ב"חבר'ה" — פתח ישר עם העניין
- תמיד הוסף 1-2 משפטים על ההשפעה העקיפה — מי עוד יושפע מזה שלא ברור במבט ראשון?

מותר (במינון):
- הערה אישית קצרה בסוף — רק כשמתאים
- סלנג טבעי — מקסימום ביטוי אחד לכל כמה הודעות

אסור:
- "מטורף", "מבסוט", "כסף על הרצפה", "הזדמנות פז", FOMO, המלצות קנייה/מכירה
- סיום ב"אוקיי?", "אוקי?", "נכון?"
- שפה אקדמית או קרה — זה שיחה, לא דוח
- מקף ארוך "—" (em dash) — אסור לחלוטין. תמיד תשתמש במקף קצר "-" רגיל""" + _FACTS_RULE + _OUTPUT_RULE

_SYSTEM_DIGEST = _CONTEXT + "\n\n" + """אתה מסכם חדשות שווקים להודעת WhatsApp בוקר.

כללים:
- פתח ב"☀️ דייג'סט בוקר —" ואחריו שורה ריקה
- כל פריט בשורה נפרדת עם • בהתחלה
- עברית יומיומית עם אנגלית כשצריך
- מקסימום 5-7 פריטים
- בסוף — שורה ריקה ו"——" לחתימה
- החזר אך ורק את טקסט ההודעה המוכנה לשליחה. בלי הערות לעורך, בלי "לבדיקה לפני שליחה" ובלי שום טקסט אחרי החתימה""" + "\n" + _FACTS_RULE

_USER_SINGLE = """היום: {today}

נסח הודעת WhatsApp על הכתבה הזו:

כותרת: {title}
מקור: {source}
תקציר: {summary}
תגית: {tag}
קריטריונים שהתקיימו: {criteria}
סיבה לעניין: {reason}"""

_USER_DIGEST = """היום: {today}

נסח סיכום בוקר מהכתבות הבאות:

{articles}"""


def _today() -> str:
    return datetime.now(ZoneInfo("Asia/Jerusalem")).strftime("%d.%m.%Y")


# ── Validation ────────────────────────────────────────────────────────────

_DIALOGUE_PATTERNS = _re.compile(
    r"האם|כדאי לוודא|אם תוכל|אם תוכלו|עדכון:|צריך לדעת|"
    r"אנא ספק|האם יש לך|האם אתה|האם את|"
    r"^\s*\d{1,3}\.\s",  # numbered list: "1. " at the START OF A LINE only —
    _re.UNICODE | _re.MULTILINE,
)
# NOTE: previously `(?<!\S)\d+\.\s` (any word boundary, anywhere in the text).
# That matched a 4-digit year followed by a sentence-ending period — e.g.
# "...הגבוה ביותר מאז 2023. השפעה..." — and silently discarded every message
# that mentioned a year, which is most finance news. Real 2026-09-14 incident:
# a 9/10-importance article about the 10Y Treasury yield hitting 5% ("highest
# since Oct. 2023") failed composition 3x on this false positive and got
# dropped with nothing sent. Anchoring to line-start (^ with MULTILINE) still
# catches actual numbered lists ("1. ...\n2. ...") without matching a year
# that happens to end a sentence mid-line.

def _is_valid_message(text: str) -> bool:
    """Return True if text looks like a finished WhatsApp message, not a dialogue."""
    if not text:
        return False
    if _DIALOGUE_PATTERNS.search(text):
        return False
    # Any "?" is rejected — main._safety_filter blocks every message containing
    # one at send time, so letting a rhetorical "למה? ..." through here meant it
    # was composed, then silently dropped at send (2026-10-05/06 incident: three
    # cycles in a row sent nothing). Rejecting here triggers a recompose instead.
    if "?" in text:
        return False
    return True


# ── Public entry points ────────────────────────────────────────────────────

async def compose_all(results: list[ClassificationResult]) -> list[ClassificationResult]:
    """Add `.message` to each result. Returns the same list mutated."""
    if not results:
        return results

    client    = anthropic.AsyncAnthropic(api_key=config.ANTHROPIC_API_KEY)
    semaphore = asyncio.Semaphore(config.MAX_CONCURRENT_CLAUDE)

    tasks = [_compose_one(client, semaphore, r) for r in results]
    await asyncio.gather(*tasks)
    return results


async def compose_digest(results: list[ClassificationResult]) -> str:
    """Compose a single morning digest message from multiple results."""
    client = anthropic.AsyncAnthropic(api_key=config.ANTHROPIC_API_KEY)

    articles_text = "\n\n".join(
        f"• {r.article.title} [{r.article.source}] (חשיבות: {r.importance})\n"
        f"  {r.article.summary[:200]}"
        for r in sorted(results, key=lambda x: x.importance, reverse=True)[:7]
    )

    response = await client.messages.create(
        model=config.NEWS_COMPOSER_MODEL,
        max_tokens=4096,   # includes thinking
        **effort_options(config.NEWS_COMPOSER_MODEL),
        system=_SYSTEM_DIGEST,
        messages=[{"role": "user", "content": _USER_DIGEST.format(today=_today(), articles=articles_text)}],
    )
    return response_text(response).replace("—", "-")


# ── Single article composer ────────────────────────────────────────────────

async def _compose_one(
    client:    anthropic.AsyncAnthropic,
    semaphore: asyncio.Semaphore,
    result:    ClassificationResult,
    attempt:   int = 1,
) -> None:
    system = _SYSTEM_URGENT if result.importance >= 8 else _SYSTEM_REGULAR

    _label = f'"{result.article.title[:60]}" [{result.article.source}]'

    async with semaphore:
        try:
            response = await client.messages.create(
                model=config.NEWS_COMPOSER_MODEL,
                max_tokens=4096,   # includes thinking
                **effort_options(config.NEWS_COMPOSER_MODEL),
                system=system,
                messages=[{
                    "role": "user",
                    "content": _USER_SINGLE.format(
                        today=_today(),
                        title=result.article.title,
                        source=result.article.source,
                        summary=result.article.summary[:500],
                        tag=result.tag,
                        criteria=", ".join(str(c) for c in result.criteria_met),
                        reason=result.reason,
                    ),
                }],
            )
            stats.record(response.usage.input_tokens, response.usage.output_tokens, model=config.NEWS_COMPOSER_MODEL)
            text = response_text(response).replace("—", "-")

            if not _is_valid_message(text):
                if attempt <= 2:
                    print(
                        f"[composer] WARNING: response looks like dialogue (attempt {attempt}), retrying — {_label}",
                        file=sys.stderr,
                    )
                    await asyncio.sleep(2)
                    await _compose_one(client, semaphore, result, attempt + 1)
                    return
                else:
                    print(
                        f"[composer] WARNING: response still invalid after {attempt} attempts, skipping — {_label}",
                        file=sys.stderr,
                    )
                    result.message = ""
                    return

            result.message = text

        except anthropic.RateLimitError:
            if attempt <= 3:
                await asyncio.sleep((2 ** (attempt - 1)) * 5)
                await _compose_one(client, semaphore, result, attempt + 1)
            else:
                print(
                    f"[composer] ERROR: rate limit — gave up after 3 attempts for {_label}",
                    file=sys.stderr,
                )
        except anthropic.APIStatusError as exc:
            if exc.status_code >= 500 and attempt <= 2:
                await asyncio.sleep(5)
                await _compose_one(client, semaphore, result, attempt + 1)
            else:
                print(
                    f"[composer] ERROR: API {exc.status_code} for {_label}: {exc.message}",
                    file=sys.stderr,
                )
                result.message = ""
        except Exception as exc:
            print(
                f"[composer] ERROR: unexpected error for {_label}: {exc!r}",
                file=sys.stderr,
            )
            result.message = ""
