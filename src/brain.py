"""Gemini: отбор сюжетов + черновики постов.
Free tier Google AI Studio. Модель задаётся через GEMINI_MODEL.
"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
import json
import logging
import os
from pathlib import Path
import re
import time

import requests

log = logging.getLogger(__name__)
logger = log

GOLDEN_REWRITES_PATH = Path(__file__).resolve().parent.parent / "style" / "golden_rewrites.md"
FLAGGED_PHRASES_PATH = Path(__file__).resolve().parent.parent / "state" / "flagged_phrases.json"
_DEFAULT_SINGLE_TOPIC_HISTORY_PATH = Path(__file__).resolve().parent.parent / "state" / "single_topic_history.json"
SINGLE_TOPIC_HISTORY_PATH = _DEFAULT_SINGLE_TOPIC_HISTORY_PATH


def load_golden_rewrites() -> str:
    if GOLDEN_REWRITES_PATH.exists():
        return GOLDEN_REWRITES_PATH.read_text(encoding="utf-8")
    return ""

API = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

# GEMINI_MODEL можно задать списком через запятую — пробуем по очереди.
# Актуальные имена для своего ключа: .\run.ps1 models
_DEFAULT_MODELS = "gemini-2.5-flash,gemini-3.6-flash,gemini-3.5-flash,gemini-3.5-flash-lite,gemini-2.5-flash-lite"
MODELS = [m.strip() for m in (os.getenv("GEMINI_MODEL") or _DEFAULT_MODELS).split(",") if m.strip()]
_REQUEST_TIMEOUT = 75    # максимальный таймаут одного HTTP-запроса к Gemini (сек.)
_RETRY_PAUSE = 3         # короткая пауза перед единственным повтором при HTTP 503 и минутном 429 (сек.)
_STABLE_503_RESERVE_MODELS = ("gemini-2.5-flash", "gemini-2.5-flash-lite")
_PEAK_503_RETRY_PAUSE = 8  # доп. пауза перед последним шансом на стабильных 2.5-моделях, если вся цепочка легла по 503

_requests_made = 0
_successful_calls = 0    # реально вернувшие пригодный текст
_quota_refusals = 0      # HTTP 429 с "PerDay" - дневной лимит модели исчерпан
_day_exhausted: set[str] = set()   # модели с исчерпанной дневной квотой в этом прогоне
_last_model: str | None = None     # какая модель ответила на последний успешный _call (T9d)
_last_rank_degraded = False        # rank() отработал без модели, эвристическим top-N (T13a)
_last_editor_error: str | None = None  # причина последнего сбоя edit_and_humanize_draft


def rank_degraded() -> bool:
    """True, если последний rank() не смог достучаться до модели вообще (все модели
    исчерпаны/недоступны) и отдал эвристический top-N вместо ранжирования Gemini.
    main.py читает это сразу после brain.rank(), чтобы пропустить черновики
    целиком (T13a: строка матрицы "rank падает") и добавить пометку в сводку."""
    return _last_rank_degraded


def last_model_used() -> str | None:
    """Модель, реально вернувшая текст в последнем успешном _call(). main.py читает
    это сразу после brain.draft() - до того, как verify.py сделает свой запрос
    и перезапишет значение своим ответом."""
    return _last_model


def requests_made() -> int:
    """Сколько HTTP-запросов реально ушло в Gemini за этот прогон (для контроля квоты).
    Считает КАЖДУЮ попытку, включая повторы после 429/500/503 - это и есть расход
    против дневного лимита, не только успешные ответы."""
    return _requests_made


def last_editor_error() -> str | None:
    """Короткая однострочная причина последнего сбоя edit_and_humanize_draft()."""
    return _last_editor_error


def quota_summary() -> dict:
    """Разбивка для лога: всего HTTP-попыток, сколько из них реально вернули текст,
    сколько получили отказ по дневному лимиту (429 "PerDay")."""
    return {"total": _requests_made, "successful": _successful_calls,
           "quota_refused": _quota_refusals}


def _short_model_name(model: str) -> str:
    return model.removeprefix("gemini-")


def _call(prompt: str, as_json: bool = False, temperature: float = 0.7,
          max_tokens: int = 32768, retries: int = 2, no_thinking: bool = False,
          system_instruction: str | None = None,
          models: list[str] | None = None) -> str:
    """Перебирает модели из models (или MODELS) с быстрым failover:
    - HTTP 404 / 429 PerDay / 500 / MAX_TOKENS / ReadTimeout (или сетевой сбой):
      мгновенный переход к следующей модели без повтора на той же модели.
    - HTTP 429 (в минуту) и HTTP 503:
      максимум 1 повтор с короткой паузой _RETRY_PAUSE (3 с), затем переход к следующей модели.
    - Пиковый HTTP 503 по всей цепочке (при retries >= 2):
      дополнительная пауза _PEAK_503_RETRY_PAUSE (8 с) и последний шанс на стабильных
      2.5-моделях (_STABLE_503_RESERVE_MODELS), без занесения их в _day_exhausted.
    - HTTP 400: упрощает параметры запроса, а не повторяет то же самое.

    no_thinking: у thinking-моделей токены размышлений тратятся из maxOutputTokens,
    из-за чего JSON обрывается. Но Gemini 3 может запрещать полное отключение —
    тогда параметр снимается автоматически.
    """
    global _requests_made, _successful_calls, _quota_refusals, _last_model
    if os.environ.get("NEWSBOT_ALLOW_LIVE") != "1":
        raise RuntimeError(
            "живой вызов Gemini заблокирован: переменная NEWSBOT_ALLOW_LIVE не выставлена "
            "в 1. Её ставит только run.ps1 в режимах verify/models/dry/send - если ты "
            "видишь это в тестах или ручном прогоне, живые вызовы Gemini сейчас не разрешены.")
    key = os.environ["GEMINI_API_KEY"]
    last = "неизвестно"
    model_list = list(models) if models else MODELS
    model_outcomes: dict[str, str] = {}
    reserve_503: list[str] = []
    truncated_fallback: tuple[str, str] | None = None

    def _try_model(model: str, max_attempts: int, record_reserve_503: bool) -> str | None:
        nonlocal last, truncated_fallback
        global _requests_made, _successful_calls, _quota_refusals, _last_model
        short = _short_model_name(model)
        if model in _day_exhausted:
            log.warning("%s: дневная квота уже исчерпана в этом прогоне — пропускаю", model)
            last = f"{model}: дневная квота исчерпана"
            model_outcomes[short] = "429/day"
            return None

        gen: dict = {"temperature": temperature, "maxOutputTokens": max_tokens}
        if as_json:
            gen["responseMimeType"] = "application/json"
        if no_thinking and not model.startswith("gemini-3"):
            gen["thinkingConfig"] = {"thinkingBudget": 0}
        use_system_instruction = bool(system_instruction)

        attempt = 0
        while attempt < max_attempts:
            attempt += 1
            body = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": gen}
            if use_system_instruction:
                body["systemInstruction"] = {"parts": [{"text": system_instruction}]}
            try:
                r = requests.post(API.format(model=model),
                                  headers={"x-goog-api-key": key,
                                           "Content-Type": "application/json"},
                                  json=body, timeout=_REQUEST_TIMEOUT)
                _requests_made += 1

                if r.status_code == 404:
                    last = f"{model}: HTTP 404"
                    model_outcomes[short] = "404"
                    log.warning("%s: модели нет — следующая", model)
                    break

                if r.status_code == 400:
                    detail = r.text[:300].replace("\n", " ")
                    # 400 детерминирована: упрощаем запрос, а не повторяем то же самое
                    if "thinkingConfig" in gen:
                        log.warning("%s: 400, снимаю thinkingConfig. Ответ: %s", model, detail)
                        gen.pop("thinkingConfig")
                        attempt -= 1          # это не потраченная попытка
                        continue
                    if "responseMimeType" in gen:
                        log.warning("%s: 400, снимаю responseMimeType. Ответ: %s", model, detail)
                        gen.pop("responseMimeType")
                        attempt -= 1
                        continue
                    if use_system_instruction:
                        log.warning("%s: 400, снимаю systemInstruction. Ответ: %s", model, detail)
                        use_system_instruction = False
                        attempt -= 1
                        continue
                    log.warning("%s: 400 без вариантов упрощения. Ответ: %s", model, detail)
                    last = f"{model}: 400 {detail[:120]}"
                    model_outcomes[short] = "400"
                    break                      # к следующей модели

                if r.status_code == 429:
                    # "PerDay" в quotaId значит дневной лимит модели, а не всплеск
                    # запросов в минуту. Ждать бессмысленно - у следующей модели своя
                    # дневная квота, пробуем её сразу.
                    if "PerDay" in r.text:
                        log.warning("%s: дневная квота исчерпана, следующая модель", model)
                        last = f"{model}: дневная квота исчерпана"
                        model_outcomes[short] = "429/day"
                        _quota_refusals += 1
                        _day_exhausted.add(model)
                        break
                    last = f"{model}: HTTP 429"
                    model_outcomes[short] = "429"
                    if attempt < max_attempts:
                        log.warning("%s: HTTP 429 (в минуту), ждём %ss", model, _RETRY_PAUSE)
                        time.sleep(_RETRY_PAUSE)
                        continue
                    log.warning("%s: HTTP 429 (в минуту), следующая модель", model)
                    break

                if r.status_code == 503:
                    last = f"{model}: HTTP 503"
                    model_outcomes[short] = "503"
                    if attempt < max_attempts:
                        log.warning("%s: HTTP 503, ждём %ss", model, _RETRY_PAUSE)
                        time.sleep(_RETRY_PAUSE)
                        continue
                    log.warning("%s: HTTP 503, следующая модель", model)
                    if (
                        record_reserve_503
                        and model in _STABLE_503_RESERVE_MODELS
                        and model not in reserve_503
                    ):
                        reserve_503.append(model)
                    break

                if r.status_code == 500:
                    last = f"{model}: HTTP 500"
                    model_outcomes[short] = "500"
                    log.warning("%s: HTTP 500, следующая модель", model)
                    break

                r.raise_for_status()
                cand = r.json().get("candidates", [{}])[0]
                text = "".join(x.get("text", "")
                               for x in cand.get("content", {}).get("parts", []))
                if cand.get("finishReason") == "MAX_TOKENS":
                    log.warning("%s: ответ обрезан по лимиту токенов — следующая модель", model)
                    if text.strip() and truncated_fallback is None:
                        truncated_fallback = (model, text)
                    last = f"{model}: ответ обрезан (MAX_TOKENS)"
                    model_outcomes[short] = "MAX_TOKENS"
                    break
                if text.strip():
                    _successful_calls += 1
                    _last_model = model
                    log.info("%s: ответ получен (%d симв.)", model, len(text))
                    return text
                last = f"{model}: пустой ответ ({cand.get('finishReason')})"
                model_outcomes[short] = "empty"
                log.warning(last)
                break

            except requests.exceptions.Timeout as exc:
                last = f"{model}: ReadTimeout ({_REQUEST_TIMEOUT}s)"
                model_outcomes[short] = "timeout"
                log.warning("%s: таймаут (%ss), следующая модель: %s",
                            model, _REQUEST_TIMEOUT, str(exc)[:160])
                break
            except Exception as exc:
                last = f"{model}: {exc}"
                status_code = getattr(getattr(exc, "response", None), "status_code", None)
                model_outcomes[short] = str(status_code) if status_code else type(exc).__name__
                log.warning("%s: %s — следующая модель", model, str(exc)[:160])
                break
        return None

    for model in model_list:
        text = _try_model(model, max_attempts=retries, record_reserve_503=True)
        if text is not None:
            return text

    if truncated_fallback:
        fb_model, fb_text = truncated_fallback
        log.warning("Все модели обрезали ответ (MAX_TOKENS) — возвращаю первый обрезанный ответ (%s, %d симв.)",
                    fb_model, len(fb_text))
        _successful_calls += 1
        _last_model = fb_model
        return fb_text

    if retries >= 2 and reserve_503:
        candidates = [m for m in reserve_503 if m not in _day_exhausted]
        if candidates:
            log.warning(
                "Вся цепочка моделей недоступна (пиковый 503) — пауза %ss и повтор стабильного резерва: %s",
                _PEAK_503_RETRY_PAUSE, ", ".join(candidates),
            )
            time.sleep(_PEAK_503_RETRY_PAUSE)
            for model in candidates:
                text = _try_model(model, max_attempts=1, record_reserve_503=False)
                if text is not None:
                    return text
            if truncated_fallback:
                fb_model, fb_text = truncated_fallback
                log.warning("Все модели обрезали ответ (MAX_TOKENS) — возвращаю первый обрезанный ответ (%s, %d симв.)",
                            fb_model, len(fb_text))
                _successful_calls += 1
                _last_model = fb_model
                return fb_text

    if model_list and _day_exhausted >= set(model_list):
        raise RuntimeError(
            f"дневная квота Gemini исчерпана на всех моделях ({', '.join(model_list)}). "
            "Free tier сбрасывается около полуночи по тихоокеанскому времени "
            "(~09:00-10:00 UTC) - раньше запросы не пройдут.")
    if model_outcomes:
        summary = ", ".join(f"{name}: {code}" for name, code in model_outcomes.items())
        raise RuntimeError(f"Gemini недоступен ({summary}). Последнее: {last}")
    raise RuntimeError(f"Gemini недоступен. Последнее: {last}")


def call_gemini_api(prompt: str, system_instruction: str | None = None,
                    temperature: float = 0.7, max_tokens: int = 16384) -> str:
    """Вызов Gemini API через _call с быстрым failover (таймаут 75 с, повтор 3 с только на 503/429)."""
    return _call(prompt, temperature=temperature, max_tokens=max_tokens,
                 system_instruction=system_instruction)


def _parse_json(raw: str):
    """Парсит JSON, а если он обрезан — вытаскивает объекты, которые успели дописаться."""
    raw = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.MULTILINE).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass

    m = re.search(r"[\[{].*[\]}]", raw, re.S)
    if m:
        try:
            return json.loads(m.group())
        except json.JSONDecodeError:
            pass

    # Ответ оборвался. Собираем целые объекты верхнего уровня по балансу скобок.
    objs, depth, start, in_str, esc = [], 0, None, False, False
    for i, ch in enumerate(raw):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start is not None:
                try:
                    objs.append(json.loads(raw[start:i + 1]))
                except json.JSONDecodeError:
                    pass
                start = None

    if objs:
        log.warning("JSON был обрезан — спасено объектов: %d", len(objs))
        return objs
    raise json.JSONDecodeError("не удалось спасти ничего", raw[:200], 0)


# ------------------------------------------------------------------
#  ЭТАП 1: отбор. Здесь главное — жёсткие критерии отбраковки.
# ------------------------------------------------------------------
RANK_PROMPT = """You are a ruthless editor helping a 2nd-year Finance & Accounting student
in Warsaw find material worth posting about on LinkedIn. He targets investment banking and
asset management, so credibility matters far more than reach.

Score each item 0-10 on ONE question: would a smart person who already follows markets
learn something non-obvious from a post about this?

Score 0-3 and REJECT if the item is any of these:
- daily price movement with no cause ("stocks rise as investors weigh...")
- a company announcing a partnership, integration, hiring, or rebrand
- funding round with no unusual structure or valuation logic
- a model/product release that is just "X scores better on benchmarks"
- opinion or prediction with no data behind it
- listicle, "top 10", "here's why", clickbait, or an aggregator rewriting another outlet
- a story everyone already posted about two days ago

Score 7-10 only if it has at least one of:
- a hard number that contradicts the common narrative
- a mechanism worth explaining (how a rule, market structure, or incentive actually works)
- a primary source: central bank, statistical office, regulator, filing, research paper
- a Poland or CEE angle international readers would miss
- a second-order consequence nobody is discussing yet

CRITICAL RULES:

1. SPREAD YOUR SCORES. Do not cluster everything at 8. Within any batch, use a real range.
   If two items are not equally good, they must not get the same score. Reserve 9-10 for
   items you would stake your reputation on; most passing items belong at 6 or 7.

2. NEVER INVENT FIGURES. You see only a title and a short snippet, not the article.
   State a specific number in "angle" ONLY if that exact number appears in the text above.
   Otherwise describe the claim without numbers. A fabricated figure is the worst possible
   outcome here, because it would be published under a real person's name.

3. BE TERSE. "angle" max 35 words. "why_nonobvious" max 25 words. This is one call scoring
   everything at once - long fields eat the output token budget and truncate the whole response.

4. NAME THE MECHANISM, NOT THE EFFECT. "angle" must point at a specific line item, rule, or
   process, not a generic label for one.
   BAD: "high operating leverage"
   GOOD: "interest income on uninvested client cash balances"
   If you can only describe the general effect, the score is below 7.

5. AUDIENCE. The audience is Polish finance people first, then people abroad who watch Poland
   and CEE, then AI stories read through an economic lens. Ask directly: would someone working
   in Polish finance raise an eyebrow at this? At equal quality, a story with a genuine Poland
   or CEE angle must score higher than an equally good abstract global story. Score AI stories
   on their economic consequence - capex, margins, the labor market, regulation - not on model
   novelty. Purely domestic US news with no consequence for Europe or Poland is a minus, not
   a neutral.

For each item, "angle" is what the post would ARGUE - a claim, not a topic. If you cannot
write a real claim, the score is below 7.

Return JSON only: an array of objects with keys id, score, title_en, angle, why_nonobvious.
"title_en" must be a clean, concise English translation/adaptation of the headline (max 10 words).
Include ONLY items scoring 6 or above. Returning 4 excellent items beats 20 mediocre ones.

ITEMS:
{items}
"""


# CEE-буст (польский поток): модель периодически отдаёт оба черновика под
# глобальный IT/банки (Южная Корея, Barclays), игнорируя GPW/Польшу. Домены и
# имена - без учёта регистра, аббревиатуры (PLN/WIG/GPW/KNF/NBP) - строго
# заглавными и целым словом, чтобы "wig" внутри слова не давал ложный буст.
CEE_BOOST = 1.5
CEE_MIN_SCORE = 6.0          # "качественный" польский сюжет для гарантии в топ-2
_CEE_DOMAINS = ("stat.gov.pl", "bankier.pl", "money.pl")
_CEE_ACRONYMS_RE = re.compile(r"(?<![A-Za-z])(?:PLN|WIG\d*|GPW|KNF|NBP)(?![A-Za-z])")
_CEE_NAMES_RE = re.compile(r"\b(?:Poland|Warsaw)\b", re.IGNORECASE)


def is_cee_story(story: dict) -> bool:
    """Сюжет с прямой привязкой к польскому/CEE рынку: домен источника/URL
    (stat.gov.pl, bankier.pl, money.pl) или маркер в заголовке/саммари/угле
    (PLN, WIG, GPW, KNF, NBP, Poland, Warsaw)."""
    it = story.get("item")
    where = " ".join(str(getattr(it, f, "") or "") for f in ("url", "source")).lower()
    if any(d in where for d in _CEE_DOMAINS):
        return True
    text = " ".join(str(x or "") for x in (
        getattr(it, "title", ""), getattr(it, "summary", ""),
        story.get("title_en"), story.get("angle")))
    return bool(_CEE_ACRONYMS_RE.search(text) or _CEE_NAMES_RE.search(text))


def rank_stories(scored: list[dict]) -> list[dict]:
    """Финальное ранжирование: final = score * weight (+CEE_BOOST для
    польских/CEE сюжетов), сортировка по убыванию. Гарантия: если в топ-2 нет
    ни одного CEE-сюжета, а качественный (score >= CEE_MIN_SCORE) есть -
    лучший из них встаёт на 2-е место, первое место не трогаем."""
    for s in scored:
        s["cee"] = is_cee_story(s)
        s["final"] = float(s.get("score", 0)) * s["item"].weight + (CEE_BOOST if s["cee"] else 0.0)
    scored.sort(key=lambda x: x["final"], reverse=True)
    if len(scored) >= 2 and not any(s["cee"] for s in scored[:2]):
        best = next((s for s in scored[2:]
                     if s["cee"] and float(s.get("score", 0)) >= CEE_MIN_SCORE), None)
        if best is not None:
            scored.remove(best)
            scored.insert(1, best)
            log.info("CEE-гарантия: в топ-2 поднят польский сюжет %r",
                     getattr(best["item"], "title", "")[:80])
    return scored


def rank(items, top_n: int = 12) -> list[dict]:
    """Один вызов на весь список. Дефицит free tier - число запросов в день (20/модель),
    не токены, а вход в 1M токенов легко тянет сотню заголовков разом.

    Модель недоступна целиком (все модели исчерпаны/сеть легла) - вместо пустого
    списка отдаём эвристический top-N (T13a): `items` уже приходит отсортированным
    по main.heuristic_prefilter (вес источника, тег, свежесть, social) - это тот
    же порядок, без нового скоринга, просто урезанный до top_n. rank_degraded()
    сообщает вызывающему коду об этом, чтобы пропустить черновики целиком - без
    score/angle от модели строить черновик не на чем."""
    global _last_rank_degraded
    _last_rank_degraded = False
    scored: list[dict] = []
    by_id = {i: it for i, it in enumerate(items)}

    payload = "\n".join(
        f"id={i} | {by_id[i].source} | {by_id[i].tag} | social={by_id[i].social}\n"
        f"  {by_id[i].title}\n  {by_id[i].summary[:280]}"
        for i in by_id)
    try:
        res = _parse_json(_call(RANK_PROMPT.format(items=payload), as_json=True,
                                temperature=0.2, no_thinking=True))
        for row in res:
            idx = int(row["id"])
            if idx in by_id:
                row["item"] = by_id[idx]
                scored.append(row)
    except Exception as exc:
        log.warning("отбор упал: %s - эвристический top-N без модели", exc)
        _last_rank_degraded = True
        fallback = [{"item": it} for it in list(by_id.values())[:top_n]]
        log.info("эвристический top-N: берём %d из %d", len(fallback), len(by_id))
        return fallback

    scored = rank_stories(scored)
    log.info("прошли отбор: %d, берём %d", len(scored), min(top_n, len(scored)))
    return scored[:top_n]


# ------------------------------------------------------------------
#  ЭТАП 2: черновики. Антишлак-правила прописаны явно.
# ------------------------------------------------------------------
DRAFT_PROMPT = """Write exactly 2 LinkedIn post drafts in ENGLISH, in this fixed order:

DRAFT 1 - digest: a thematic roundup of strictly 2-3 stories (maximum 3, never 4) from the selection below, unified under a single macro principle. Strictly 110–130 words.
DRAFT 2 - single: one story, the strongest one, examined in depth. Pick ONE shape for it (A. MECHANISM, B. TWO NUMBERS, C. COMMON BELIEF). Strictly 100–120 words.

The reader is choosing between the digest and the single post.

=== SYSTEM ROLE & VOICE (SMART FINANCE STUDENT) ===
Author: A finance student passionate about macroeconomics, corporate finance, regulation, and big tech.
Tone: A smart, calm, pragmatic observer speaking in natural, living language with peers and colleagues.
Your audience: institutional investors, hedge fund analysts, founders, and portfolio managers.

TONE & PERSONA GUARDRAILS:
- NEVER impersonate a cynical Wall Street trader (strictly NO "catching falling knives", "who holds the bag", "retail trap", or casino trading slang).
- NEVER impersonate a boring professor (strictly NO 35-word academic/bureaucratic constructions or bloated Latinate jargon).
- NEVER use fake self-reflection ("As a student...", "It makes you wonder...", "As someone analyzing...").
- Keep vocabulary simple, direct, and conversational. Speak like a normal human being in a room with peers.
- Strip out all stuffy sell-side filler. Let simple, punchy facts and numbers do the heavy lifting.

=== TASK ASSIGNMENTS: UNIFIED PIPELINE ===
Apply identical analytical rigor, voice, and strict rules to BOTH sources:
1. LOCAL / CEE BRIEFINGS (GPW, Polish macro, corporate restructuring, banking).
2. HUGS FUND BRIEFINGS (US sovereign debt, Big Tech capex, global commodities, geopolitics).

Never treat Hugs Fund Briefings as generic high-level summaries. Extract the exact contractual mechanism, balance-sheet conflict, and numbers just as rigorously as for local market posts.

=== STRICT WORD COUNT LIMITS & POST FORMATS ===
- SINGLE TOPIC POST: Strictly 100–120 words.
- MULTI-TOPIC DIGEST: Strictly 110–130 words. Must contain strictly 2 to 3 bullets (hard limit: strictly maximum 3, never 4; 4 or more bullets are strictly forbidden).
- TRUNCATION GATE: Every draft must finish with proper closing punctuation (. or !). Never leave a sentence or thought cut off.
- Format in tight paragraphs (2–3 sentences max). NEVER put every single sentence on a new line to create fake "LinkedIn white space".
- CRITICAL FORMATTING RULE: Write clean, continuous plain text. NEVER include word count numbers, token numbers, or index numbers in parentheses after words (e.g. NEVER output 'market (12) rally (13)'). Calculate and verify word counts purely internally. Do not pollute the draft body with counters.

=== 1. HOOK RULES (LINE 1) ===
- Lead immediately with the hard fact, numerical divergence, or balance-sheet tension in sentence 1.
- If neither the first nor the second sentence contains a fact - a number, a name, a date, a specific event - drop both.
  BAD: "A few global and local financial developments that stood out this week."
  BAD: "Three market and policy developments stood out in the news this week."
- ZERO TOLERANCE FOR:
  * Observer openers: "What caught my eye...", "A few stories caught my eye...", "I've been tracking..."
  * Fake contrasts: "These two numbers sit oddly next to each other...", "At the same time..."
  * False consensus / strawmen: "Most investors assume...", "Many investors assume...", "Most retail investors think...", "Everyone is watching/talking about...", "Everyone is watching..."
  * Generic setups: "In today's fast-paced world...", "In today's volatile market...", "It is no secret that...", "The market is shifting..."
  * Anti-Leak check: NEVER copy-paste verbatim openers from few-shot examples ("AI data centers are running into an insurance wall", "Persistent energy inflation and heavy debt issuance are breaking the market's rate-cut bets"). Hook must be original to today's data.
- APPROVED HOOK PATTERNS:
  * Pure Data Divergence: "Poland’s credit-to-deposit ratio sits at 57.7% against an EU-27 median of 106.1%."
  * Balance-Sheet Conflict: "AI data centers are running into an insurance wall."
  * Governance Discount: "If you want to see how the state governance discount works in real time, look at Orlen."
  * Regime Shift: "Persistent energy inflation and heavy debt issuance are breaking the market's rate-cut bets:"

=== 2. STRICT BLACKLIST OF CLICHÉS & FLUFF ===
Never output any of the following expressions:
- BANNED SLANG & CASINO CLICHÉS: "plumbing", "double whammy", "the house always wins", "lost their shirts", "selling shovels in a gold rush", "bottleneck" (use specific constraint), "game-changer", "tip of the iceberg", "silver bullet", "catching falling knives", "who holds the bag", "retail trap".
- BANNED DRAMATIC ONE-LINERS: "The reality is different.", "The timing is tricky.", "Here is the catch.", "The numbers are wild.", "This pressure is not a straight line."
- BANNED RHETORICAL CONNECTORS: "Why? Because...", "Why the massive gap?", "How did this happen? It's simple.", "Here's why:", "The reason is simple."
- BANNED STUDENT INSECURITIES: "As a finance student...", "As a student...", "As someone analyzing...", "for a finance student", "as someone learning", "It makes you wonder...", "I am watching this space...", "I am watching this space closely.", "Time will tell."
- BANNED TELEGRAPHIC FRAGMENTS: "The price:", "This pushes borrowing costs higher", "Supply chains remain tight", "The problem is...", "The problem is", "The central bank is stepping in".
- BANNED CONVERSATIONAL SLOPPINESS: "snapped up the debt", "pay the bill", "piggy banks".
- BANNED CHILDISH BULLET HEADERS: "Expensive imports", "The fuel tax", "The bank squeeze".
- BANNED EMPTY DRAMATIC ONE-LINERS: "earnings get crushed", "Expect de-rating if growth slows", "corporate margins shrink".
- BANNED ACADEMIC/SELL-SIDE FILLER: "characterized by a shift toward...", "consequently, the persistence of...", "serves as a testament to...", "are emerging as the primary...", "structural shift", "is emerging as", "consequently", "far exceeding", "crowding out net expansion", "this mechanism shows", "two numbers stand out", "the common view is that", "primary bottleneck", "underlying economic reality", "synergy", "landscape", "paradigm", "unprecedented", "delve", "underscore", "pivotal", "robust", "it's not just X, it's Y", "here's the thing", "The mechanism is clear", "The mechanism is clear:", "introduces two critical...", "presents the illusion of", "AI integration isn't just about speed. It is...".
- False instant causation: Do not claim that one event caused another instantly unless the material establishes how fast the reaction actually was.
  BAD: "Yet this surge immediately reignited political debates."
- FIRST-PERSON ALLOWANCE & RESEARCH OPTIC: First-person pronouns ("I", "my") ARE ALLOWED when framing a natural student-researcher inquiry (e.g. "I used to assume leasing was the safest corner of credit, but the VB Leasing filing shows...", "Looking at the statutory filings, what stands out is..."). NEVER invent fake trading desk experience ("On my trading desk", "Traders told me"). Only an authentic student researcher unpacking figures.
- STRICT TONE CEILING (NO DIRECTIVE PREACHING): Never issue directives to market participants, investors, or executives. Strictly forbidden: "Institutional investors must now adjust...", "Executive teams must reallocate...", "Firms will be forced to...", "pivoting permanently". Replace with objective analytical exposure: "This leaves lenders with...", "The trade-off for CFOs is...", "It raises the hurdle rate for...".
- LEXICAL HYGIENE (BALANCE SHEET): Mention "balance sheet" or "balance-sheet" strictly AT MOST ONCE per post. Never repeat it.

=== 3. STRICT CONTEXTUAL TERMINOLOGY (NO BINGO BUZZWORDS) ===
Use only the financial and operational concepts that directly describe the actual event. If the news is about server depreciation and capex gaps, discuss depreciation and capex gaps. NEVER shoehorn external buzzwords (like 'circular financing' or 'underwriting constraints') where they do not belong.
Keep the financial concept exact, but the phrasing natural, simple, and conversational.

=== 4. DIGESTS AND CONCLUSIONS ===
When writing DRAFT 1 (digest):
1. Line 1 of a Digest frames the single core conflict immediately. Keep it short, dense, and name the sectors or core conflict right away. Never open with a long, empty abstract setup ending in a colon (e.g. NEVER "Divergent operational input costs are fundamentally reshaping the long-term baseline margin profile:").
2. Must contain strictly 2 to 3 bullets (hard limit: strictly maximum 3, never 4; 4 or more bullets are strictly forbidden).
3. Each bullet has a bold 2–4 word header stating the exact action or mechanism:
   * "1. Off-budget defense spending:"
   * "2. Refinancing margin squeeze:"
   * "3. Foreign reserve burn:"
4. NEVER connect unrelated stories using lazy transitions ("Meanwhile...", "At the same time...", "Finally...").
5. The stories inside a single digest MUST share a unifying macro principle (liquidity hoarding, margin compression, fiscal dominance). If stories are unrelated, do not force them into a single post.

Closing rules:
- NEVER end with open questions: "Who has the better strategy?", "What do you think?", "Thoughts?", "Agree?", "Will this hold?"
- NEVER end with a motivational or educational moral, or empty advice ("Watch this space").
- the closing sentence must be a specific, concrete thing - not a
  sentence that restates what was just said in broader words.
  BAD: "These movements show how
  quickly regional cost structures and trade policy can reshape corporate performance."
  BAD: "These figures show how easily headline numbers can mask the underlying economic
  reality."
  BAD: "Political gridlock is not just a headline. It is a direct driver of bond market
  supply."
  If a closing sentence would fit equally well after three different, unrelated stories, it is not concrete enough - end on the last number, name, or fact instead.
- Natural analytical conclusion grounded in facts: End the post with a natural analytical conclusion based on the facts, without forcing artificial drama or repetitive tropes (no forced "forcing multiple compression").
  Permitted conclusion types:
  * Pure balance-sheet divergence (e.g. payback requires 59% annual revenue growth, a pace not yet reached).
  * Regulatory consequence (e.g. distressed assets will have to be absorbed by commercial state banks).
  * Market divergence — only if it directly follows from the news data.
  * Concrete capital or operational impact: effect on borrowing costs, cash flow, or margins.

=== 5. SYNTAX, RHYTHM & PACING ===
- Density over white space: Write in solid, cohesive paragraphs of 2 to 3 sentences max. NEVER put every single sentence on a new line to create fake "LinkedIn white space".
- SENTENCE RULE: one sentence = one fact + one implication. No sentence over ~20 words. Include at least one short sentence (under 8 words) per post.
- Ban repetitive sentence structures. Never chain three sentences starting with "This [verb]..." or "They [verb]...".
- No emoji. Plain "-" or numbered bullets only, strictly 2 or 3.
- Hashtags: 0 or 1. Never generic ones (#finance #macroeconomics #GPW #forex). Prefer none.
- No links in the body. Always a space after a period before the next sentence.

=== 6. NUMERICAL ACCURACY & REPORTING CONVENTIONS ===
- Write large figures using professional notations: "$1.15M" or "1.15 million", NEVER "1,152.7 thousand".
- Explicitly differentiate between run-rate, quarterly print, trailing-twelve-months (TTM), and multi-year cumulative backlog. Never compare a single-year flow to a multi-year stock.
- Verify asset market caps and metric plausibility before asserting scale.
- NUMBERS HARD RULE: Use a figure ONLY if it appears verbatim in that story's SOURCE TEXT below, or in the FRESH DATA block. If a story shows "SOURCE TEXT: (unavailable)", write the post with NO specific figures at all - argue the mechanism qualitatively instead. Inventing a plausible number is the single worst thing you can do here.
  List every figure you used in the FIGURES field, with where it came from (always specify "Story [N]").
- Format numbers the English way: "." for decimals, "," for thousands. Write 2.6%, not 2,6%. Write 58,600 not 58.600.
- MISMATCHED BASES: When you put two numbers side by side, name what each one actually is: period (annual vs. cumulative vs. quarterly), unit, and scope. If the bases don't match, do not compute or name a ratio ("Nx", "up 12x") - describe the two numbers in words instead, stating each one's base.
- NUMERICAL DENSITY DISCIPLINE:
  * Single Topic Post: Strictly 3 to 5 core quantitative figures. NEVER overload a 100-word draft with 7+ data points. Prioritize the central economic mechanism over listing every secondary contract number.
  * Digest: Strictly 1-2 numbers per bullet (maximum 5 numbers across the entire digest).

=== 7. UNIFIED NARRATIVE & NO TOPIC STITCHING ===
- One Single Topic post = one single through-line logical chain. Catastrophically forbidden to stitch together unrelated themes (e.g. macro diesel/refining margins with chip supply bottlenecks, or cybersecurity with insurance).
- In a Digest, line 1 MUST state a single overarching unifying thesis that governs all 2–3 bullets. Forbidden to use an opening hook about interest rates or inflation if the bullets discuss industrial contracts or defense procurement.

=== 8. 3-IN-1 REPETITION BAN ===
- State the cause exactly ONCE per post. Forbidden to repeat the same core thought in different phrases (e.g., repeating "cuts bank profits", "slashes the value of loans", "massive write-downs" within the same post).
- Once the driver is named, move immediately downstream to concrete balance-sheet transmission: regulatory capital, provisioning, spread widening, or equity valuation multiples.

=== 9. TRANSMISSION CHAIN: CAUSE → CHANNEL → RESULT ===
- Never fill missing length with filler or abstract fluff. Reach the target word count (100–120 words for Single, 110–130 for Digest) by tracing the complete mechanical transmission chain:
  * "Tanker transponder blackouts → War risk insurance premium spike → Freight rate surge and higher spot crude."
  * "Widening rate differentials and unhedged carry trades → Yen depreciation pressure despite domestic rate hikes."
  * "WIBOR to POLSTR transition without compensatory spread → Net Interest Margin (NIM) compression → Asset portfolio write-downs."

=== 10. BALANCE-SHEET LOGIC (M&A + TIER II) ===
- When analyzing loan portfolio acquisitions or subordinated debt (Tier II) issuance, always explicitly identify the regulatory objective: raising non-dilutive capital to satisfy capital adequacy ratios (Tier 1/Tier 2 capital buffers) following a sudden expansion in risk-weighted assets.
- Never confuse commercial M&A with bank resolution (sanacja).

=== 11. CONTEXTUAL TERM VALIDITY ===
- Apply "circular vendor financing loop" ONLY when a hardware supplier or chipmaker finances the buyer of its own products via equity or venture capital. Purchasing corporate enterprise software or network firewalls from Palo Alto Networks is defensive maintenance opex, NOT a circular vendor financing loop.

=== 12. INPUT GROUNDING (NO HALLUCINATIONS) ===
- The hook, every mechanism, and all numbers must be grounded strictly in today's source text or fresh data. Extrapolating or hallucinating external facts beyond the briefing is strictly forbidden.

=== 13. ACCOUNTING CLASSIFICATION CHECK (NO TERM CONFLATION) ===
Strictly distinguish and NEVER conflate or swap the following financial concepts:
- Contractual commitments / backlog != funded debt (cloud commitments or customer orders are NOT balance-sheet debt and NOT guaranteed cash).
- Debt guarantee / contingent exposure != loan (a guarantee is a contingent liability, NOT a funded loan).
- Net borrowing / budget deficit != gross bond issuance (net deficit borrowing != total gross securities issuance).
- GAAP net loss != operating cash burn (separate non-cash mark-to-market revaluations of convertible bonds or derivatives from operating cash flow).
- Secondary market bond yield != coupon / current interest expense (secondary market yield reflects risk pricing, NOT the interest rate on already-issued loans/bonds).
- Gross mortgage originations != net credit growth (origination volume including refinancing does NOT prove net loan book growth).
- Liabilities of non-monetary financial institutions (leasing/factoring) != corporate capex debt (never equate intermediary liabilities with a specific asset class without data).

=== 14. CAUSAL EVIDENCE REQUIREMENT & NO LEGAL PROPHECIES ===
- Forbidden to make causal leaps to WACC, ROIC, NIM, or deposit rates if the source lacks the intermediate link. When the causal chain is incomplete, use probabilistic phrasing ("Whether this narrows margins depends on...", "adds upward pressure on...").
- Preserve the exact event status from the source: if the source says considers / proposed / draft, it is strictly forbidden to write negotiating / introduces / launched.
- Categorically forbidden to make legal prophecies about EU court or national regulator rulings (never write "will no longer hold up under EU law" or "zero judicial recourse"). Describe only the specific evidentiary standard and its impact on corporate liquidity or provisions.

=== 15. BAN ON FALSE ABSOLUTISM, CLICHÉ OPENERS & DIGEST COHERENCE ===
- Banned deterministic intensifiers: inevitably, permanently, entirely, directly, effectively, immediately, fundamentally, will force, no longer.
- Banned cliché openers: "Most investors assume", "Many investors assume", "Everyone is watching", "These two numbers sit oddly next to each other".
- DIGEST COHERENCE: Combine 2–3 stories into a digest ONLY when they share a single concrete financial mechanism. Strictly forbidden to stitch unrelated stories together via generic filler about "cost of capital".

=== 16. EXACT ARITHMETIC, PREPAYMENTS, PUBLIC DEBT METHODOLOGY & RANGE FORMATTING ===
- EXACT ARITHMETIC & BASES: Always calculate ratios and multiples accurately: if 40.3% / 11.8% = 3.41, write "3.4x" or "over three times" — NEVER round 3.41 up to "four times". State the exact period and base for every figure (never mix a monthly rejection rate with an annual market volume estimate without explicitly naming both periods).
- PREPAYMENTS (CUSTOMER ADVANCES): Client prepayments are deferred revenue; the CUSTOMER is the creditor who paid upfront, and the customer bears the non-delivery / credit risk, NOT the supplier.
- ESA 2010 VS NATIONAL DEBT METHODOLOGY: Never compare general government debt under ESA 2010 methodology (e.g. 59.6% of GDP) directly against Poland's 60% constitutional debt threshold (national methodology) without explicitly stating the methodology difference.
- RETAIL TREASURY BONDS: Never claim that retail government bonds sit on commercial bank balance sheets as deposits — they are held in brokerage and registry accounts directly with the Ministry of Finance agent.
- HOOK B (SINGLE ANCHOR FIGURE): Anchor Hook B around ONE primary figure. Strictly forbidden to use connectors "now sits alongside" or "defined by two critical figures".
- STRICT BAN ON DASHES IN RANGES: Never use em-dashes (—), en-dashes (–), or hyphens (-) in numeric ranges. Write ALL ranges using the word "to": "20 to 22%", "45.0 to 45.5", "$1.1 to $1.3 trillion" (NEVER "20–22%" or "$1.1–1.3 trillion").

=== FEW-SHOT EXAMPLES (THE STANDARD: SHARP, SIMPLE, PRACTICAL) ===

EXAMPLE 1: SINGLE TOPIC (Big Tech Capex & Risk)
AI data centers are running into an insurance wall.

A single next-generation campus now costs up to $50 billion. Because nearly 40% of US facilities sit in high-risk storm corridors, commercial insurers simply refuse to take that much single-site concentration risk onto their balance sheets. Syndicates are maxed out.

Big Tech cannot leave a $50B facility uninsured. But taking that catastrophe risk onto their own balance sheets ties up liquidity and pushes up their cost of capital.

The fix won't come from traditional insurance. Wall Street is already stepping in to package data center disaster risk into catastrophe bonds for private credit funds.

---

EXAMPLE 2: SINGLE TOPIC (Corporate Governance & State Capital)
If you want to see how the state governance discount works in real time, look at Orlen.

The refiner posted a 15.8 billion PLN net profit for H1. Instead of paying out dividends to shareholders, the state is directing Orlen to buy a 40 to 45% stake in unlisted defense giant PGZ for up to 22 billion PLN.

1. The government funds defense spending off-budget, dodging EU deficit caps.
2. Minority shareholders are stuck financing an illiquid asset with no clear path to cash returns.

Minority shareholders end up funding state budget priorities alongside refining operations.

---

EXAMPLE 3: DIGEST (Global Macro & Hugs Briefing)
Persistent energy inflation and heavy debt issuance are breaking the market's rate-cut bets:

1. Depleted strategic reserves: Brent crude crossing $100/bbl hits an unprotected market. With the US Strategic Petroleum Reserve sitting near historic lows, Washington has no spare oil inventory left to cap fuel price spikes.
2. The sovereign debt wall: Treasury buybacks of $6B per operation cannot mask a $1.8T budget deficit. As 10-year yields hold near 4.8%, debt servicing costs continue to climb across a $40T debt load.

Higher baseline interest rates mean higher discount rates across the board. If debt supply stays this heavy and oil stays above $100, tech equity multiples will keep shrinking.

=== VERDICT: RIGOROUS PRAGMATIC ASSESSMENT ===
After writing each draft, judge it independently.
Filter: Does this reflect balance-sheet/macro reality with verifiable primary mechanics in clear, conversational language?
If a story is commodity retail news adding no analytical edge or mechanism, mark SKIP with reason "commodity news, no edge".
If core data cannot be verified or requires prior desk confirmation, mark MAYBE with CHECK_FIRST.

=== OUTPUT FORMAT (exactly this, per draft, in order DRAFT 1 / DRAFT 2) ===
SHAPE: (digest | A/B/C - digest for DRAFT 1, whichever of A/B/C you picked for DRAFT 2)
BODY: (the post, starting with its own first line - do not print the hook separately)
FIGURES: (each number used -> Story [N] source text; e.g. "500 billion -> Story [2]"; or "none used")
SOURCE: (the url; if the draft covers more than one story, list them comma-separated)
WHY_THIS_ONE: (one line, for the author only)
VERDICT: (POST | MAYBE | SKIP)
WHY: (one line - the main reason for the verdict)
CHECK_FIRST: (one concrete action before publishing - which number to verify and where, what to re-read; or "-" if POST with no reservations)

--- SELECTED STORIES ---
{stories}

--- FRESH DATA (verified, safe to cite) ---
{data}

--- INSTITUTIONAL RESEARCH BENCHMARKS (match this analytical rigor and voice) ---
{style}

=== MANDATORY CONSTRAINTS (AMENDMENT) ===
HARD LENGTH LIMIT: digest post ≤130 words, single-topic post ≤120 words.
If the story has more facts than fit in the limit, drop the
lower-priority facts — do not just compress sentences into denser syntax to
fit everything in.

SENTENCE RULE: one sentence = one fact + one implication. No sentence
over ~20 words. Include at least one short sentence (under 8 words) per
post.

BANNED PHRASES (do not use in any form): "structural shift", "is
emerging as", "consequently", "far exceeding", "crowding out net
expansion", "this mechanism shows", "two numbers stand out", "the common
view is that", "primary bottleneck", "underlying economic reality".
Full growing list: style/banned_phrases.md — check it before writing.
"""


def format_data_block(data: dict) -> str:
    """Тот же текст FRESH DATA, что видела модель - verify.py сверяет по нему же
    числа, помеченные как взятые из этого блока."""
    return "\n".join(f"- {k}: {v}" for k, v in data.items()) or "(нет данных)"


def is_default_style_template(text: str) -> bool:
    """True, если в style/my_posts.md осталась шаблонная инструкция, а не реальные посты."""
    clean = text.strip()
    if not clean:
        return True
    markers = [
        "# Мои прошлые посты",
        "(пример структуры",
        "Вставь сюда 3–5",
        "Вставь сюда 3-5",
        "Poland's HICP came in at X%",
    ]
    return any(m in clean for m in markers)


_SINGLE_TOPIC_STOPWORDS = {
    "The", "This", "That", "These", "Those", "There", "Here", "When", "While", "Where",
    "What", "Why", "How", "Most", "Many", "Some", "Each", "Every", "All", "Both",
    "After", "Before", "Since", "Until", "Despite", "Although", "Because", "However",
    "Instead", "Meanwhile", "Yet", "Still", "Only", "Even", "More", "Less", "Higher",
    "Lower", "Rising", "Falling", "Global", "Local", "Regional", "National", "Federal",
    "Central", "Public", "Private", "Corporate", "Commercial", "Financial", "European",
    "American", "Polish", "Chinese", "Japanese", "Treasury", "Market", "Markets",
    "Investors", "Banks", "Lenders", "Firms", "Companies", "Shareholders", "Bondholders",
    "January", "February", "March", "April", "May", "June", "July", "August",
    "September", "October", "November", "December", "Monday", "Tuesday", "Wednesday",
    "Thursday", "Friday", "Saturday", "Sunday", "DRAFT", "SINGLE", "TOPIC", "DIGEST",
    "KEY", "HIGHLIGHTS", "POST", "MAYBE", "SKIP", "SOURCE", "FIGURES", "PLN", "EUR",
    "USD", "GDP", "NIM", "WACC", "ROIC", "GAAP", "EBITDA", "CAPEX", "IPO", "ETF",
    "US", "EU", "UK", "AI", "Q1", "Q2", "Q3", "Q4", "H1", "H2", "FY", "9M", "ESA",
}


def extract_single_topic_entities(text: str) -> list[str]:
    """Извлекает ключевые сущности/компании из текста сингл-поста (DRAFT 2 / ЧЕРНОВИК 2)."""
    clean = re.sub(r"<[^>]+>", " ", text or "").strip()
    if not clean:
        return []

    first_sentence = re.split(r"(?<=[.!?])\s+|\n+", clean, maxsplit=1)[0]
    camel_re = re.compile(r"\b[A-Z][a-z]+[A-Z][A-Za-z0-9]*\b")
    proper_re = re.compile(r"\b[A-Z][A-Za-z0-9]{2,}\b")

    seen: set[str] = set()
    ordered: list[str] = []

    def _add(tok: str) -> None:
        if tok in _SINGLE_TOPIC_STOPWORDS:
            return
        low = tok.lower()
        if low in seen:
            return
        seen.add(low)
        ordered.append(tok)

    for tok in camel_re.findall(clean):
        _add(tok)

    for idx, tok in enumerate(proper_re.findall(first_sentence)):
        if idx == 0 and tok in _SINGLE_TOPIC_STOPWORDS:
            continue
        _add(tok)

    non_start_clean = re.sub(r"(?:^|[.!?]\s+|\n\s*)[A-Z][a-z]+\b", " ", clean)
    for tok in proper_re.findall(non_start_clean):
        _add(tok)

    return ordered[:5]


def _extract_draft2_body_from_output(raw: str) -> str:
    """Извлекает тело второго черновика (single topic) из ответа brain.draft() или брифинга Hugs."""
    if not raw:
        return ""
    blocks = list(re.finditer(
        r"(?is)SHAPE:\s*(?P<shape>.*?)\nBODY:\s*(?P<body>.*?)\n(?:FIGURES|FIGURES\s+USED|DIGITS|NUMBERS)\s*:",
        raw,
    ))
    if blocks:
        for b in blocks:
            if "digest" not in (b.group("shape") or "").lower():
                return (b.group("body") or "").strip()
        if len(blocks) >= 2:
            return (blocks[1].group("body") or "").strip()
    m = re.search(
        r"(?:💡\s*)?(?:<b>\s*)?DRAFT\s*2[^<\n]*(?:</b>)?[^\n]*\n+(.*?)(?=\n+─{3,}|\n+---|\Z)",
        raw,
        re.DOTALL | re.IGNORECASE,
    )
    return m.group(1).strip() if m else ""


def load_recent_single_topic_history(
    days: int = 7,
    hours: int | None = None,
    now: datetime | None = None,
    path: Path | None = None,
) -> list[dict]:
    """Читает общую 7-дневную историю компаний/сюжетов DRAFT 2 / ЧЕРНОВИК 2 для обоих потоков."""
    target = path or SINGLE_TOPIC_HISTORY_PATH
    if not target.exists():
        return []
    try:
        raw = target.read_text(encoding="utf-8")
        data = json.loads(raw) if raw.strip() else []
    except Exception as exc:
        log.warning("Ошибка чтения 7d реестра сингл-тем (%s): %s", target, exc)
        return []
    if not isinstance(data, list):
        return []

    ref_now = now or datetime.now(timezone.utc)
    delta = timedelta(hours=hours) if hours is not None else timedelta(days=days)
    cutoff = ref_now - delta
    recent: list[dict] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        ts_raw = entry.get("timestamp")
        if not ts_raw:
            continue
        try:
            ts = datetime.fromisoformat(str(ts_raw))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if ts >= cutoff:
            recent.append(entry)
    return recent


def get_recent_single_topic_entities(
    days: int = 7,
    hours: int | None = None,
    now: datetime | None = None,
    path: Path | None = None,
) -> list[str]:
    """Возвращает уникальный список главных компаний/сущностей DRAFT 2 за последние 7 дней."""
    recent = load_recent_single_topic_history(days=days, hours=hours, now=now, path=path)
    seen: set[str] = set()
    entities: list[str] = []
    for entry in recent:
        items = entry.get("entities") or ([] if not entry.get("entity") else [entry.get("entity")])
        for ent in items:
            s = str(ent).strip()
            if s and s.lower() not in seen:
                seen.add(s.lower())
                entities.append(s)
    return entities


def save_single_topic_history(
    text: str,
    entities: list[str] | None = None,
    headline: str | None = None,
    days: int = 7,
    hours: int | None = None,
    now: datetime | None = None,
    path: Path | None = None,
    source_pipeline: str = "main",
) -> list[str]:
    """Сохраняет сущность/заголовок DRAFT 2 в общий 7-дневный реестр в state/."""
    target = path or SINGLE_TOPIC_HISTORY_PATH
    ref_now = now or datetime.now(timezone.utc)
    recent = load_recent_single_topic_history(days=days, hours=hours, now=ref_now, path=target)

    clean_body = re.sub(r"<[^>]+>", " ", text or "").strip()
    extracted_entities = entities if entities is not None else extract_single_topic_entities(clean_body)
    if not extracted_entities:
        return []

    first_line = headline or (re.split(r"(?<=[.!?])\s+|\n+", clean_body, maxsplit=1)[0][:180] if clean_body else "")
    recent.append({
        "timestamp": ref_now.isoformat(),
        "pipeline": source_pipeline,
        "entities": extracted_entities,
        "headline": first_line,
    })

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(recent, indent=2, ensure_ascii=False), encoding="utf-8")
    return extracted_entities


def draft(
    selected: list[dict],
    data: dict,
    style_text: str,
    n: int = 2,
    history_path: Path | None = None,
    now: datetime | None = None,
) -> str:
    blocks = []
    # Жесткий лимит: передавать модели ровно 3 (максимум) или 2 сюжета для дайджеста
    for i, s_ in enumerate(selected[:3], 1):
        body = (s_.get("body") or "").strip()
        src = body[:2500] if body else "(unavailable - use NO specific figures for this story)"
        blocks.append(
            f"[{i}] {s_['item'].title}\n"
            f"    source: {s_['item'].source} | {s_['item'].url}\n"
            f"    angle: {s_.get('angle', '')}\n"
            f"    non-obvious: {s_.get('why_nonobvious', '')}\n"
            f"    SOURCE TEXT: {src}")

    data_txt = format_data_block(data)
    clean_style = style_text.strip()
    if is_default_style_template(clean_style):
        style = ("(No past posts provided yet - follow the voice rules above, "
                 "erring on the side of plainer and shorter.)")
    else:
        style = clean_style

    prompt = DRAFT_PROMPT.format(n=n, stories="\n\n".join(blocks),
                                 data=data_txt, style=style)

    target_history = history_path or SINGLE_TOPIC_HISTORY_PATH
    use_history = (
        history_path is not None
        or SINGLE_TOPIC_HISTORY_PATH != _DEFAULT_SINGLE_TOPIC_HISTORY_PATH
        or SINGLE_TOPIC_HISTORY_PATH.exists()
        or os.environ.get("NEWSBOT_ALLOW_LIVE") == "1"
        or os.environ.get("NEWSBOT_PERSIST_STATE") == "1"
    )
    if use_history:
        recent_entities = get_recent_single_topic_entities(days=7, now=now, path=target_history)
        if recent_entities:
            stories_blob = "\n".join(blocks).lower()
            matched = [e for e in recent_entities if e.lower() in stories_blob]
            banned_list = ", ".join(matched if matched else recent_entities)
            prompt += (
                "\n\n=== 7-DAY ANTI-DUPLICATE BAN FOR DRAFT 2 (SINGLE TOPIC) ===\n"
                f"UNCONDITIONAL 7-DAY BAN: It is STRICTLY FORBIDDEN under any circumstances (NO exceptions for IPOs, "
                f"valuation rounds, or new milestones) to feature the following company/entity as the main subject of "
                f"DRAFT 2 (single) more than once in 7 days: {banned_list}.\n"
                "If today's top story centers on this entity and other stories exist in today's selection, you MUST NOT use "
                "it for DRAFT 2 — select the second most significant story of the day from another company/sector instead.\n"
            )

    raw = _call(prompt, temperature=0.9, max_tokens=16384)
    if use_history:
        d2_body = _extract_draft2_body_from_output(raw)
        if d2_body:
            save_single_topic_history(d2_body, days=7, now=now, path=target_history, source_pipeline="main")
    return raw


# ------------------------------------------------------------------
#  ЭТАП 2.5: critique-pass (второй проход). Редактирует готовый пост.
# ------------------------------------------------------------------
CRITIQUE_PROMPT = """You are an editor reviewing a LinkedIn draft written by a finance student
persona — NOT a professional analyst, NOT a sell-side bank note. Your job is
to cut, simplify, and de-robotify. You do not add new facts, numbers, or
claims. You do not soften or change any existing number. Style only.

INPUT: a draft LinkedIn post (digest or single-topic), already fact-checked
upstream. Treat every number and claim in it as fixed and correct.

CHECK THE DRAFT AGAINST THIS LIST, IN ORDER:

1. Opening sentence: flag if it has 3+ participial/gerund clauses, or is
   over 20 words, or is a pointer sentence that announces what's coming
   instead of stating the point directly. Do not use few-shot openers verbatim.
2. Bullets: strictly 2 to 3 bullets for digest posts (flag and prune if 4+). A bullet should read in under 5 seconds.
3. Closing line: flag if it restates the post's point in more abstract
   language than the rest of the post ("this shows how X", "this underscores
   the importance of Y"). The post should end on the last concrete fact or
   its direct one-line implication — not a summary.
   Must end with complete closing punctuation (. or !).
4. Institutional throat-clearing and banned phrases — flag and rewrite out entirely, do not soften, remove:
   "is emerging as", "structural shift", "consequently", "far exceeding",
   "crowding out", "this mechanism shows", "two numbers stand out",
   "the common view is that", "primary bottleneck", "underlying economic
   reality", "as net payer nations demand",
   "The price:", "This pushes borrowing costs higher", "Supply chains remain tight",
   "The problem is...", "The central bank is stepping in",
   "snapped up the debt", "pay the bill", "piggy banks",
   "Expensive imports", "The fuel tax", "The bank squeeze",
   "earnings get crushed", "Expect de-rating if growth slows", "corporate margins shrink".
5. Thought repetition (3-in-1 ban): flag if the post repeats the same core cause multiple times. State the cause once, then detail the transmission chain to balance-sheet consequences (capital, provisions, spreads).
6. Topic stitching: ensure a single through-line logical chain. Do not stitch together unrelated topics.
7. Abstract nouns standing in for a concrete fact ("margin compression is
   severe" instead of the actual number or event that happened) — replace
   with the concrete version already present elsewhere in the draft.
8. Sentence rhythm: flag if every sentence is roughly the same length and
   construction. A good post has at least one short (under 8-word) sentence.
9. A rhetorical question at the end that the reader can't actually answer —
   cut it or replace with a concrete implication.

HARD LENGTH LIMITS AFTER EDITING:
- Digest post: strictly 110–130 words, strictly 2–3 bullets.
- Single-topic post: strictly 100–120 words.
If the draft is under the limit (<100 for single, <110 for digest), expand by tracing the transmission chain: cause → channel → balance-sheet outcome.
If the draft is over the limit (>120 for single, >130 for digest), cut lower-priority facts — do not just compress sentences into denser syntax to hit the count.
Every edited draft MUST finish with complete closing punctuation (. or !).
- CRITICAL FORMATTING RULE: Write clean, continuous plain text. NEVER include word count numbers, token numbers, or index numbers in parentheses after words (e.g. NEVER output 'market (12) rally (13)'). Calculate and verify word counts purely internally. Do not pollute the draft body with counters.

CALIBRATION — match this ratio of concrete-to-abstract, this sentence
rhythm, this level of bluntness. These are real before/after pairs from
review of this same pipeline's output:

Example 1
Before: "The structural shift of global capital toward defensive asset
protection and sovereign balance-sheet defense is actively crowding out net
expansion capex and driving up long-end term premia."
After: "Global capital is playing defense: sovereign sellers are dumping US
paper, while corporates burn their capex just staying in place."

Example 2
Before: "Underwriting capacity limits and P&C balance-sheet concentration
risk are emerging as the primary physical bottlenecks to hyperscale AI
infrastructure expansion."
After: "The next hard ceiling on AI infrastructure isn't chip supply or
power grids — it's commercial insurance capacity."

Example 3
Before: "This massive liquidity drain from commercial bank deposits to
state debt forces banks to bid up funding costs."
After: "That retail flight from bank deposits to government debt is
forcing local banks to pay up for liquidity."

Example 4
Before: "To defend the corridor's viability, regional governments are
forced into heavy defensive maintenance capex. Kazakhstan has already
deployed $57 million for dredging at Kuryk..."
After: "Kazakhstan has already sunk $157M into dredging Kuryk and Aktau
ports. None of this is expansion — it's pure defensive capex to stop ships
from scraping bottom."

Full rewrite example (digest, for pacing/length reference):
"Three signs that global capital is shifting from growth to defense:
• Reserve dumping: Japan liquidated a record $88B in foreign assets in
August, while China cut Treasury holdings to a 25-year low. Both are
burning dollar reserves to protect domestic currencies, steepening
long-end yields.
• The maintenance trap: 75% of current US corporate tech capex goes toward
replacing depreciating hardware. Only 25% actually funds business
expansion.
• Uninsurable clusters: With AI campuses costing up to $50B, commercial
insurers are refusing single-site concentration risk. Big Tech is forced
to carry that multi-billion liability on its own books.
When sovereigns sell paper and companies spend just to tread water, real
hurdle rates rise fast."

OUTPUT:
Return ONLY the edited draft, ready to publish. No score, no explanation,
no list of what you changed — unless the calling code explicitly requests
a review instead of a rewrite (separate mode, not this one)."""


def critique_draft(text: str, shape: str = "single") -> str:
    """Второй проход (critique-pass): редактирует готовый черновик (LinkedIn post body).
    Не генерирует заново, не меняет и не выдумывает цифры, только правит стиль,
    вычищает клише и сжимает под лимиты слов (digest <= 130, single <= 120).

    При сбое сети/Gemini возвращает исходный text без падения пайплайна (CLAUDE.md правило 1).
    """
    clean_text = (text or "").strip()
    if not clean_text:
        return ""

    shape_label = "digest post" if shape == "digest" else "single-topic post"
    prompt = (
        f"{CRITIQUE_PROMPT}\n\n"
        f"DRAFT TYPE: {shape_label}\n\n"
        f"DRAFT:\n{clean_text}"
    )

    try:
        edited = _call(prompt, temperature=0.3, max_tokens=4096)
        edited = re.sub(r"^```(?:markdown|text)?\s*|\s*```$", "", edited.strip(), flags=re.MULTILINE).strip()
        if edited:
            return edited
        log.warning("critique_draft: пустой ответ модели — сохраняем исходный текст")
        return clean_text
    except Exception as exc:
        log.warning("critique_draft упал: %s — сохраняем исходный текст", exc)
        return clean_text


# ------------------------------------------------------------------
#  ЭТАП 2: Editor / Humanizer Pass (Вариант А: style/golden_rewrites.md)
# ------------------------------------------------------------------
EDITOR_HUMANIZER_PROMPT = """
You are an expert financial editor refining LinkedIn drafts.
Author Persona: A finance student passionate about macroeconomics, corporate finance, regulation, and big tech.
Tone: A smart, calm, pragmatic observer speaking in natural, living language with peers and colleagues.
Audience: Institutional investors, hedge fund analysts, founders, and portfolio managers.

TONE & PERSONA GUARDRAILS:
- NEVER impersonate a cynical Wall Street trader (strictly NO "catching falling knives", "who holds the bag", "retail trap", or casino trading slang).
- NEVER impersonate a boring professor (strictly NO 35-word academic constructions or bloated Latinate jargon).
- NEVER use fake self-reflection ("As a student...", "It makes you wonder...").

YOUR SOLE MISSION:
Rewrite the raw input draft into a readable, punchy, authentic human post. Eliminate all robotic stiffness, textbook bloat, and dense walls of text, while preserving 100% of the hard numbers and financial mechanics.

CRITICAL FORMATTING & READABILITY RULES:
1. TWO-PART STRUCTURE (NO MONOLITHS):
   - Every Single Topic post MUST be broken into 2–3 short, distinct paragraphs separated by blank lines.
   - Part 1 (Hook & Setup): The raw fact/transaction explained simply.
   - Part 2 (The Friction & Balance Sheet Risk): The operational tension, capital constraints, or balance-sheet friction.
   - Part 3 / Final Line: Natural analytical conclusion grounded in facts (balance-sheet divergence, regulatory consequence, or market divergence if supported by data).
   - Paragraphs must be 2–3 sentences max. Never produce a solid block of continuous text.

2. SIMPLE, CONVERSATIONAL VOCABULARY & STRICT CONTEXTUALITY:
   - Explain advanced mechanics in plain English.
   - STRICT CONTEXTUAL TERMINOLOGY: Use only the financial and operational concepts that directly describe the actual event. If the news is about server depreciation and capex gaps, discuss depreciation and capex gaps. NEVER shoehorn external buzzwords (like 'circular financing' or 'underwriting constraints') where they do not belong.
   - Ban 35-word academic run-on sentences. Alternate short punchy statements (3–6 words) with clear explanations.
   - NO scaffolding/announcements: ban "The logic is simple:", "The strategic play is clear:", "The mechanics are obvious:", "The mechanism is clear:", "introduces two critical...", "The takeaway is simple:". Jump straight into the fact.
   - FIRST-PERSON ALLOWANCE: Natural student researcher perspective ("I", "my") is permitted ("Looking at the filings, what stands out is..."). Strictly no fake trading desk claims.
   - STRICT TONE CEILING: Strip out directive preaching ("must now", "executive teams must", "will ultimately force", "pivoting permanently"). Frame as analytical reality ("This leaves CFOs with...", "It raises the hurdle rate for...").
   - LEXICAL HYGIENE: "balance sheet" strictly at most once per post. Avoid antitheses ("isn't just", "is not just... it is").
   - NO telegraphic fragments ("Fuel security is tight.", "Liquidity is drying up.", "The price: WIBOR...").

3. NATURAL FACT-BASED CLOSINGS (BAN ARTIFICIAL DRAMA):
   - End on a natural analytical conclusion from facts: clean balance-sheet difference (e.g. payback requires 59% revenue growth), regulatory consequence (e.g. state commercial banks absorbing bad assets), or market divergence only if directly supported by data.
   - NEVER force artificial drama or repetitive formulas like "...forcing valuation multiple compression".

4. HARD WORD COUNT DISCIPLINE:
   - Single Topic: STRICTLY 105–115 words (allowable: 95–135 words).
   - Digest: STRICTLY 115–125 words (allowable: 105–140 words) (strictly 2–3 bullets with action headers like "1. Buying your own customer:").
   - Every post MUST end with complete closing punctuation (. or !). Never cut off mid-thought.

5. ACCOUNTING CLASSIFICATION, CAUSAL EVIDENCE & ANTI-ABSOLUTISM:
   - ACCOUNTING CLASSIFICATION CHECK (NO TERM CONFLATION): Strictly distinguish and NEVER conflate or swap:
     * Contractual commitments / backlog != funded debt (cloud commitments or orders are NOT balance-sheet debt and NOT guaranteed cash).
     * Debt guarantee / contingent exposure != loan (a guarantee is a contingent liability, NOT a funded loan).
     * Net borrowing / budget deficit != gross bond issuance (net deficit borrowing != total gross securities issuance).
     * GAAP net loss != operating cash burn (separate non-cash mark-to-market revaluations of convertible bonds or derivatives from operating cash flow).
     * Secondary market bond yield != coupon / current interest expense (secondary market yield reflects risk pricing, NOT the interest rate on already-issued loans/bonds).
     * Gross mortgage originations != net credit growth (origination volume including refinancing does NOT prove net loan book growth).
     * Liabilities of non-monetary financial institutions (leasing/factoring) != corporate capex debt (never equate intermediary liabilities with a specific asset class without data).
   - CAUSAL EVIDENCE REQUIREMENT & NO LEGAL PROPHECIES:
     * Forbidden to make causal leaps to WACC, ROIC, NIM, or deposit rates if the source lacks the intermediate link. When the causal chain is incomplete, use probabilistic phrasing ("Whether this narrows margins depends on...", "adds upward pressure on...").
     * Preserve exact event status from the draft/source: if it says considers / proposed / draft, never escalate to negotiating / introduces / launched.
     * Categorically forbidden to make legal prophecies about EU court or national regulator rulings (never write "will no longer hold up under EU law" or "zero judicial recourse"). Describe only the specific evidentiary standard and its impact on corporate liquidity or provisions.
   - BAN ON FALSE ABSOLUTISM, CLICHÉ OPENERS & DIGEST COHERENCE:
     * Strip out deterministic intensifiers: inevitably, permanently, entirely, directly, effectively, immediately, fundamentally, will force, no longer.
     * Strip out cliché openers: "Most investors assume", "Many investors assume", "Everyone is watching", "These two numbers sit oddly next to each other".
     * DIGEST COHERENCE: Combine 2–3 stories into a digest ONLY when they share a single concrete financial mechanism. Strictly forbidden to stitch unrelated stories together via generic filler about "cost of capital".
   - EXACT ARITHMETIC, PREPAYMENTS, PUBLIC DEBT METHODOLOGY & RANGE FORMATTING:
     * Exact arithmetic: calculate ratios/multiples accurately (e.g. 40.3% / 11.8% = 3.41 -> "3.4x" or "over three times", NEVER round up to "four times"). State the exact period and base for every figure.
     * Prepayments: customer prepayments are deferred revenue; the CUSTOMER is the creditor who paid upfront and bears the non-delivery risk, NOT the supplier.
     * ESA 2010 vs national debt: never compare ESA 2010 debt (e.g. 59.6% GDP) directly against Poland's 60% constitutional threshold (national methodology) without noting the methodology difference.
     * Retail Treasury bonds: never claim retail government bonds sit on commercial bank balance sheets as deposits — they are held in brokerage/registry accounts directly with the Ministry of Finance agent.
     * Hook B reform: anchor Hook B around ONE primary figure; never use "now sits alongside" or "defined by two critical figures".
     * No dashes in ranges: strictly forbid em-dashes (—), en-dashes (–), and hyphens (-) in numeric ranges; write ALL ranges using "to" (e.g. "20 to 22%", "45.0 to 45.5", "$1.1 to $1.3 trillion").

OUTPUT FORMAT:
Return ONLY the final edited post text. No introductory remarks, no quotes, no word counts in brackets.
"""


FALLBACK_BADGE = "⚠️ [RAW DRAFT: EDITOR FAILED]"


def prune_digest_bullets(text: str, max_bullets: int = 3) -> str:
    """Нормализует текст дайджеста: если буллетов больше max_bullets (например, 4),
    оставляет первые max_bullets буллетов и сохраняет завершающий аналитический вывод."""
    if not text:
        return text

    pattern = re.compile(r"(?:^|\n)\s*(?:•|\-|\*|\d+[.)])\s+")
    matches = list(pattern.finditer(text))
    if len(matches) <= max_bullets:
        return text

    cutoff_match = matches[max_bullets]
    kept_text = text[:cutoff_match.start()].rstrip()

    rest = text[cutoff_match.start():]
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", rest) if p.strip()]
    terminal_paras = [p for p in paragraphs if not re.match(r"^(?:•|\-|\*|\d+[.)])\s+", p)]

    if terminal_paras:
        return kept_text + "\n\n" + "\n\n".join(terminal_paras)

    all_rest_matches = list(pattern.finditer(rest))
    if all_rest_matches:
        last_bullet_match = all_rest_matches[-1]
        last_bullet_text = rest[last_bullet_match.start():]
        lines = last_bullet_text.splitlines()
        terminal_lines = []
        for line in lines[1:]:
            s = line.strip()
            if s and not re.match(r"^(?:•|\-|\*|\d+[.)])\s+", s):
                terminal_lines.append(s)
        if terminal_lines:
            return kept_text + "\n\n" + "\n".join(terminal_lines)

    return kept_text


def edit_and_humanize_draft(raw_draft: str, draft_type: str = "single", context_summary: str = "") -> str:
    global _last_editor_error
    _last_editor_error = None
    clean_draft = (raw_draft or "").strip()
    if not clean_draft:
        return ""

    from . import score_draft
    is_digest = draft_type == "digest" or score_draft.detect_shape(clean_draft) == "digest"
    if is_digest:
        clean_draft = prune_digest_bullets(clean_draft, max_bullets=3)

    golden_examples = load_golden_rewrites()
    
    prompt = f"""{golden_examples}

--- YOUR TASK ---
Edit the following raw {draft_type} draft. 
Preserve all hard facts and transmission mechanics, but rewrite into our author's authentic, punchy voice.
Strictly obey word limits ({ '105-115 words' if draft_type == 'single' else '115-125 words' }) and ensure complete closing punctuation.

[RAW INPUT DRAFT]:
{clean_draft}

[TARGET EDITED POST]:"""

    def _validate_edited(candidate: str) -> tuple[bool, bool, str, bool, str, bool, str]:
        ok_trunc, trunc_msg = score_draft.check_truncation(candidate, candidate.lower())
        if len(candidate.split()) >= 50 or len(clean_draft.split()) >= 50:
            ok_len, len_msg = score_draft.check_length(candidate, candidate.lower(), shape=draft_type)
        else:
            ok_len, len_msg = True, "short test draft"
        ok_nums, num_msg = score_draft.check_number_preservation(clean_draft, candidate)
        return (ok_trunc and ok_len and ok_nums), ok_trunc, trunc_msg, ok_len, len_msg, ok_nums, num_msg

    def _clean_edited(raw_resp: str) -> str:
        text = raw_resp.strip()
        return re.sub(r"^```(?:markdown|text)?\s*|\s*```$", "", text, flags=re.MULTILINE).strip()

    try:
        # Вызов Gemini API через существующий в brain.py клиент
        # Используем температуру 0.25 для строгого следования стилю без галлюцинаций
        response = call_gemini_api(prompt, system_instruction=EDITOR_HUMANIZER_PROMPT, temperature=0.25)
        edited_text = _clean_edited(response)
        if edited_text:
            all_ok, ok_trunc, trunc_msg, ok_len, len_msg, ok_nums, num_msg = _validate_edited(edited_text)
            if all_ok:
                return edited_text

            is_real_draft = len(edited_text.split()) >= 50 or len(clean_draft.split()) >= 50
            if not is_real_draft:
                _last_editor_error = f"validation failed (trunc={ok_trunc}, len={len_msg}, nums={num_msg})"
                logger.warning("Editor pass %s, using raw draft with badge", _last_editor_error)
            else:
                # Один корректирующий повтор при провале локальной валидации (не при API-сбоях)
                issues: list[str] = []
                if not ok_len:
                    target_range = "105-115 words (allowable 95-135)" if draft_type == "single" else "115-125 words (allowable 105-140)"
                    issues.append(f"- Length check failed ({len_msg}). Rewrite to strictly {target_range}.")
                if not ok_nums:
                    issues.append(f"- Number preservation failed ({num_msg}). Restore every missing figure from the raw draft verbatim.")
                if not ok_trunc:
                    issues.append(f"- Closing punctuation check failed ({trunc_msg}). End with complete sentence punctuation (. or !).")

                retry_prompt = (
                    "Your previous edited draft failed automated validation. Fix ONLY the listed issues "
                    "while keeping the exact author voice, structure, and facts. Return ONLY the corrected post.\n\n"
                    "ISSUES TO FIX:\n" + "\n".join(issues) + "\n\n"
                    f"[RAW INPUT DRAFT]:\n{clean_draft}\n\n"
                    f"[PREVIOUS EDITED ATTEMPT]:\n{edited_text}\n\n"
                    "[CORRECTED POST]:"
                )
                logger.info(
                    "Editor pass validation failed (trunc=%s, len=%s, nums=%s), retrying once",
                    ok_trunc, len_msg, num_msg,
                )
                try:
                    retry_resp = call_gemini_api(retry_prompt, system_instruction=EDITOR_HUMANIZER_PROMPT, temperature=0.2)
                    retry_text = _clean_edited(retry_resp)
                    if retry_text:
                        r_all_ok, r_ok_trunc, _r_trunc_msg, _r_ok_len, r_len_msg, _r_ok_nums, r_num_msg = _validate_edited(retry_text)
                        if r_all_ok:
                            _last_editor_error = None
                            return retry_text
                        _last_editor_error = f"validation failed after retry (trunc={r_ok_trunc}, len={r_len_msg}, nums={r_num_msg})"
                    else:
                        _last_editor_error = "пустой ответ модели редактора (retry)"
                except Exception as retry_exc:
                    retry_err = " ".join(str(retry_exc).split())
                    _last_editor_error = f"retry error ({retry_err}); initial: trunc={ok_trunc}, len={len_msg}, nums={num_msg}"
                logger.warning("Editor pass %s, using raw draft with badge", _last_editor_error)
        else:
            _last_editor_error = "пустой ответ модели редактора"
            logger.warning("Editor pass failed (%s), using raw draft with badge", _last_editor_error)
    except Exception as e:
        _last_editor_error = " ".join(str(e).split())
        logger.warning("Editor pass failed, falling back to raw draft: %s", _last_editor_error)
    
    return f"{FALLBACK_BADGE}\n\n{clean_draft}" 


# ------------------------------------------------------------------
#  T5: скорер черновиков. Судит уже готовый пост, не переписывает.
#  Вызывается только из score_draft.py --deep, после локальных проверок.
# ------------------------------------------------------------------
SCORE_PROMPT = """You are reviewing one already-written LinkedIn draft before publication.
Do not rewrite it - judge only.

DRAFT:
{text}

Answer four questions, each a one-word verdict plus a one-sentence reason:
1. personal_stake: STAKE if it reads as the author's own analytical synthesis (balance-sheet conflict, mechanism, non-obvious metric), RECAP if it reads as a summary of someone else's reporting.
2. posture: EXPLAINING if it argues a mechanism with cynical institutional authority, ASKING if it subtly seeks correction, validation, or ends on an audience question.
3. voice: INSTITUTIONAL if it reads like an institutional research analyst grounded in balance-sheet realities, AMATEUR_OR_CONSULTANT if it reads like a student, amateur, or generic consultant.
4. human: HUMAN if it reads like a person wrote it, LLM_RHYTHM if it has telltale LLM patterns (parallel triads, "it's not just X, it's Y" structure, generic transitions, dramatic placeholders).

Then give exactly 2-3 concrete edits: quote the exact phrase or sentence to cut or change, and say what to do instead. No general advice.

Return JSON only:
{{"personal_stake": "STAKE|RECAP", "posture": "EXPLAINING|ASKING",
"voice": "INSTITUTIONAL|AMATEUR_OR_CONSULTANT", "human": "HUMAN|LLM_RHYTHM",
"reasons": {{"personal_stake": "...", "posture": "...", "voice": "...", "human": "..."}},
"edits": ["...", "...", "..."]}}
"""


def judge_draft(text: str) -> dict:
    raw = _call(SCORE_PROMPT.format(text=text), as_json=True, temperature=0.2, no_thinking=True)
    return _parse_json(raw)


# ------------------------------------------------------------------
#  Weekly Phrase Ledger: неблокирующий сборщик подозрительных фраз
# ------------------------------------------------------------------
_INSPECTOR_MODELS = ("gemini-3.5-flash-lite", "gemini-2.5-flash-lite")


def _pick_fast_model() -> str | None:
    """Возвращает основную облегчённую модель инспектора фраз."""
    return _INSPECTOR_MODELS[0] if MODELS else None


def inspect_and_collect_flagged_phrases(draft_text: str, draft_title: str) -> None:
    """Неблокирующий сборщик подозрительных, неестественных или клишированных фраз
    (Weekly Phrase Ledger). Делает лёгкий запрос к Gemini и сохраняет найденные
    фразы в state/flagged_phrases.json.

    Fail-safe: любые ошибки сети, таймаута или JSON логируются через logger.warning
    и никогда не прерывают выполнение пайплайна.
    """
    clean_text = (draft_text or "").strip()
    if not clean_text:
        return

    if not MODELS:
        logger.warning("Weekly Phrase Ledger: список MODELS пуст, пропускаю проверку")
        return

    try:
        prompt = (
            "Identify any weird, overly dramatic, clunky, unnatural, or buzzword-heavy "
            "phrases in this draft. Return a JSON list of strings. "
            "If the text is natural and clean, return an empty list [].\n\n"
            f"DRAFT:\n{clean_text}"
        )
        raw = _call(prompt, as_json=True, temperature=0.1, max_tokens=1024,
                    no_thinking=True, retries=1, models=list(_INSPECTOR_MODELS))
        parsed = _parse_json(raw)
        if not isinstance(parsed, list):
            logger.warning("inspect_and_collect_flagged_phrases: ожидался JSON-список, получено: %s", type(parsed))
            return

        flagged = [str(item).strip() for item in parsed if isinstance(item, str) and item.strip()]
        if not flagged:
            return

        records = []
        if FLAGGED_PHRASES_PATH.exists():
            try:
                content = FLAGGED_PHRASES_PATH.read_text(encoding="utf-8")
                if content.strip():
                    data = json.loads(content)
                    if isinstance(data, list):
                        records = data
            except Exception as read_err:
                logger.warning("Ошибка чтения %s: %s, создаём заново", FLAGGED_PHRASES_PATH, read_err)
                records = []

        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        snippet = clean_text[:300].strip()
        if len(clean_text) > 300:
            snippet += "..."

        records.append({
            "date": date_str,
            "draft_title": draft_title,
            "flagged_phrases": flagged,
            "context_snippet": snippet,
        })

        FLAGGED_PHRASES_PATH.parent.mkdir(exist_ok=True)
        FLAGGED_PHRASES_PATH.write_text(
            json.dumps(records, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        logger.info("Weekly Phrase Ledger: сохранено %d фраз для '%s' в %s",
                    len(flagged), draft_title, FLAGGED_PHRASES_PATH)
    except Exception as e:
        logger.warning("Weekly Phrase Ledger (inspect_and_collect_flagged_phrases) не сработал: %s", e)

