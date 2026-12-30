"""CLI: проверяет один черновик поста перед публикацией.

Использование:
  python -m src.score_draft draft.txt
  Get-Content draft.txt | python -m src.score_draft
  python -m src.score_draft draft.txt --deep     (+ смысловая проверка Gemini)

Локальные проверки бесплатны и идут всегда первыми, вывод сразу. Gemini имеет
дневной лимит 20 запросов на модель (см. brain.py), поэтому вызывается только
по --deep и только если локальные проверки уже пройдены - незачем тратить
запрос на пост, который провалился по длине или хэштегам.

Пост не переписывается - только PASS/FAIL и конкретные правки.
"""
from __future__ import annotations

import argparse
import pathlib
import re
import sys

from . import brain

BANNED_WORDS = [
    "synergy", "landscape", "paradigm", "unprecedented", "game-changer",
    "delve", "underscore", "pivotal", "robust", "it's not just", "here's the thing",
    # New institutional ban-list
    "plumbing", "double whammy", "lost their shirts", "the house always wins",
    "selling shovels in a gold rush", "tip of the iceberg", "silver bullet",
    "bottleneck", "the reality is different", "the timing is tricky", "here is the catch",
    "the numbers are wild", "this pressure is not a straight line",
    "why? because", "here's why", "why the massive gap", "how did this happen",
    # Institutional throat-clearing ban-list (CRITIQUE_PROMPT)
    "is emerging as", "structural shift", "consequently", "far exceeding",
    "crowding out", "this mechanism shows", "two numbers stand out",
    "the common view is that", "primary bottleneck", "underlying economic reality",
    "as net payer nations demand",
    # Academic & sell-side filler / Childish
    "characterized by a shift toward", "consequently, the persistence of",
    "serves as a testament to", "are emerging as the primary",
    "piggy banks", "paying the bill", "pay the bill", "expensive spot market",
    "the math is simple",
    # Telegraphic fragments
    "the price:", "this pushes borrowing costs higher", "supply chains remain tight",
    "the problem is", "the central bank is stepping in",
    "fuel security is tight", "liquidity is drying up",
    # Conversational sloppiness
    "snapped up the debt",
    # Childish bullet headers
    "expensive imports", "the fuel tax", "the bank squeeze",
    # Empty final dramatic one-liners
    "earnings get crushed", "expect de-rating if growth slows", "corporate margins shrink",
]

TEMPLATE_BLEED_PHRASES = [
    "running into an insurance wall",
    "persistent energy inflation and heavy debt issuance are breaking the market's rate-cut bets",
    "persistent energy inflation and heavy debt issuance are breaking rate-cut bets",
    "if you want to see how the state governance discount works in real time, look at orlen",
    "if you want to see how the state governance discount works in real time",
    "ai data centers are running into an insurance wall",
]
PROMPT_LEAK_PHRASES = TEMPLATE_BLEED_PHRASES

QUESTIONING_PHRASES = [
    "what am i missing", "i might be wrong", "i might be reading this wrong",
    "correct me if", "am i off base",
]

ROLE_PHRASES = [
    "as a finance student", "as a student", "for a finance student",
    "as someone learning", "as someone studying",
    "as someone analyzing", "it makes you wonder",
    "i am watching this space", "i am watching this space closely", "time will tell",
]

BANNED_OPENERS = [
    "what caught my eye", "a few developments caught my eye", "a few stories caught my eye",
    "i've been tracking", "these two numbers", "these two trends", "at the same time",
    "many investors assume", "most investors assume", "most retail investors think",
    "everyone is watching", "everyone is talking about",
    "in today's volatile market", "in today's fast-paced world",
    "it is no secret that", "the market is shifting",
]

ENGAGEMENT_BAIT = [
    "thoughts?", "what do you think?", "agree?", "let me know what you think",
    "drop a comment", "comment below", "thoughts below",
]

GENERIC_HASHTAGS = {"#finance", "#macroeconomics", "#gpw", "#forex"}


def _find_any(text_low: str, phrases: list[str]) -> list[str]:
    return [p for p in phrases if p in text_low]


def get_digest_bullets(text: str) -> list[str]:
    pattern = r"(?:^|\n)\s*(?:•|\-|\*|\d+[.)])\s+([^\n]+)"
    return re.findall(pattern, text)


def detect_shape(text: str, shape: str = "auto") -> str:
    if shape in ("single", "digest"):
        return shape
    bullets = get_digest_bullets(text)
    return "digest" if len(bullets) >= 2 else "single"


def check_length(text: str, low: str, shape: str = "auto"):
    n = len(text.split())
    eff_shape = detect_shape(text, shape)
    if eff_shape == "digest":
        ok = 105 <= n <= 140
        return ok, f"{n} слов ({'ок' if ok else 'FAIL: для Digest нужно 105-140 слов'})"
    else:
        ok = 95 <= n <= 135
        return ok, f"{n} слов ({'ок' if ok else 'FAIL: для Single Topic нужно 95-135 слов'})"


def check_truncation(text: str, low: str):
    clean = re.sub(r"(?:\s*</\w+>\s*)+$", "", text.strip()).rstrip("` \t\r\n")
    valid_endings = ('.', '!', '?', '"', "'", '\u201d', '\u2019')
    valid_quoted = (
        '."', '!"', '?"', ".'", "!'", "?'",
        '.\u201d', '!\u201d', '?\u201d', '.\u2019', '!\u2019', '?\u2019',
    )
    ok = bool(clean) and (clean[-1] in valid_endings or clean.endswith(valid_quoted))
    return ok, ("ок" if ok else "текст не завершён закрывающей пунктуацией (. / ! / ? / \"), возможен обрыв")


def check_digest_bullets(text: str, low: str, shape: str = "auto"):
    bullets = get_digest_bullets(text)
    eff_shape = detect_shape(text, shape)
    if eff_shape == "digest":
        count = len(bullets)
        ok = 2 <= count <= 3
        return ok, (f"{count} буллетов (ок, 2-3)" if ok else f"{count} буллетов (для Digest нужно строго 2-3 темы)")
    else:
        ok = len(bullets) <= 1
        return ok, ("ок" if ok else f"в Single Topic не должно быть дайджест-буллетов, найдено: {len(bullets)}")


def check_anti_template_bleed(text: str, low: str):
    hits = _find_any(low, TEMPLATE_BLEED_PHRASES)
    return not hits, ("нет" if not hits else "утечка из промпта / совпадение зачина из эталонов (template bleed): " + ", ".join(hits))


check_anti_leak = check_anti_template_bleed


def check_has_number(text: str, low: str):
    ok = bool(re.search(r"\d", text))
    return ok, ("цифра есть" if ok else "чисел нет")


def check_banned_words(text: str, low: str):
    hits = _find_any(low, BANNED_WORDS)
    return not hits, ("нет" if not hits else "найдено: " + ", ".join(hits))


def check_banned_openers(text: str, low: str):
    first = re.split(r"(?<=[.!?])\s", low.strip(), maxsplit=1)[0].strip()
    hits = [o for o in BANNED_OPENERS if o in first]
    return not hits, ("нет" if not hits else "запрещённый зачин: " + ", ".join(hits))


def check_engagement_bait(text: str, low: str):
    hits = _find_any(low[-120:], ENGAGEMENT_BAIT)
    return not hits, ("нет" if not hits else "в конце: " + ", ".join(hits))


def check_no_closing_question(text: str, low: str):
    clean = text.strip().rstrip("`\"' \n\t")
    ok = not clean.endswith("?")
    return ok, ("ок" if ok else "заканчивается вопросом")


def check_hashtags(text: str, low: str):
    tags = re.findall(r"#\w+", text)
    generic = [t for t in tags if t.lower() in GENERIC_HASHTAGS]
    ok = len(tags) <= 1 and not generic
    detail = f"{len(tags)} шт {tags}" if tags else "0"
    if generic:
        detail += f", generic: {generic}"
    return ok, detail


def check_no_links(text: str, low: str):
    hit = re.search(r"https?://|www\.", low)
    return not hit, ("нет" if not hit else "есть ссылка в теле")


def check_no_rhetorical_open(text: str, low: str):
    first = re.split(r"(?<=[.!?])\s", text.strip(), maxsplit=1)[0].strip()
    ok = not first.endswith("?")
    return ok, ("ок" if ok else f'открывается вопросом: "{first}"')


def check_number_format(text: str, low: str):
    # Десятичная запятая (2,6%): цифра-запятая-1-2 цифры, дальше не цифра.
    # Разделитель тысяч (58,600) не задевает - там ровно 3 цифры после запятой.
    hits = re.findall(r"\d,\d{1,2}(?!\d)", text)
    return not hits, ("нет" if not hits else "похоже на decimal-comma: " + ", ".join(hits))


def check_role_phrases(text: str, low: str):
    hits = _find_any(low, ROLE_PHRASES)
    return not hits, ("нет" if not hits else "проговаривает роль: " + ", ".join(hits))


def check_questioning_posture(text: str, low: str):
    hits = _find_any(low, QUESTIONING_PHRASES)
    return not hits, ("нет" if not hits else "вопросительная позиция: " + ", ".join(hits))


WORD_COUNTER_RE = re.compile(r"(?:(?:\b\w+\s*\(\d{1,3}\)|\(\d{1,3}\)\s*\w+)[^\w]*\s*){3,}")


def check_word_counter_leak(text: str, low: str) -> tuple[bool, str]:
    hit = WORD_COUNTER_RE.search(text)
    if hit:
        return False, f"Word Counter Leakage: обнаружена нумерация слов ({hit.group(0).strip()[:60]})"
    return True, "ок"


LOCAL_CHECKS = [
    ("контроль объёма (Word Count Gate)", check_length),
    ("проверка на обрыв (Truncation Gate)", check_truncation),
    ("ограничение тем в Digest (2-3 буллета)", check_digest_bullets),
    ("защита от утечек из шаблона и промпта (check_anti_template_bleed)", check_anti_template_bleed),
    ("защита от утечки счётчика слов (Word Counter Leakage)", check_word_counter_leak),
    ("есть хотя бы одно число", check_has_number),
    ("нет запрещённых слов", check_banned_words),
    ("нет запрещённых зачинов", check_banned_openers),
    ("нет engagement-bait в конце", check_engagement_bait),
    ("не заканчивается вопросом", check_no_closing_question),
    ("хэштегов 0-1, не generic", check_hashtags),
    ("нет ссылок в теле", check_no_links),
    ("не открывается риторическим вопросом", check_no_rhetorical_open),
    ("числа в английском формате", check_number_format),
    ("не проговаривает роль автора", check_role_phrases),
    ("не в вопросительной позиции", check_questioning_posture),
]


def run_local_checks(text: str, shape: str = "auto") -> tuple[list[tuple[str, bool, str]], bool]:
    import inspect
    low = text.lower()
    results = []
    for name, fn in LOCAL_CHECKS:
        sig = inspect.signature(fn)
        if "shape" in sig.parameters:
            ok, detail = fn(text, low, shape=shape)
        else:
            ok, detail = fn(text, low)
        results.append((name, ok, detail))
    return results, all(ok for _, ok, _ in results)


def print_local_results(results: list[tuple[str, bool, str]]) -> None:
    print("ЛОКАЛЬНЫЕ ПРОВЕРКИ")
    for name, ok, detail in results:
        mark = "PASS" if ok else "FAIL"
        print(f"  [{mark}] {name} - {detail}")


def print_deep_results(result: dict) -> None:
    print("\nСМЫСЛОВАЯ ПРОВЕРКА (Gemini)")
    reasons = result.get("reasons", {})
    labels = (("personal_stake", "личная ставка"), ("posture", "позиция"),
              ("voice", "голос"), ("human", "похоже на человека"))
    for key, label in labels:
        print(f"  {label}: {result.get(key, '?')} - {reasons.get(key, '')}")
    edits = result.get("edits") or []
    if edits:
        print("\nПРАВКИ:")
        for e in edits:
            print(f"  - {e}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("path", nargs="?", help="файл с черновиком; без аргумента - stdin")
    ap.add_argument("--shape", choices=["single", "digest", "auto"], default="auto", help="тип черновика")
    ap.add_argument("--deep", action="store_true", help="+ смысловая проверка Gemini")
    args = ap.parse_args()

    text = (pathlib.Path(args.path).read_text(encoding="utf-8") if args.path
            else sys.stdin.read()).strip()
    if not text:
        print("пустой ввод", file=sys.stderr)
        return 1

    results, passed = run_local_checks(text, shape=args.shape)
    print_local_results(results)

    if not passed:
        print("\nИТОГ: локальные проверки не пройдены, правь и запускай снова")
        return 1

    print("\nИТОГ: локальные проверки пройдены")

    if args.deep:
        print("\n--- запрос к Gemini ---")
        try:
            print_deep_results(brain.judge_draft(text))
        except Exception as exc:
            print(f"Gemini недоступен: {exc}", file=sys.stderr)
            return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())


_WORD_NUMS: dict[str, str] = {
    "1": "one", "2": "two", "3": "three", "4": "four", "5": "five",
    "6": "six", "7": "seven", "8": "eight", "9": "nine", "10": "ten",
    "11": "eleven", "12": "twelve", "13": "thirteen", "14": "fourteen",
    "15": "fifteen", "16": "sixteen", "17": "seventeen", "18": "eighteen",
    "19": "nineteen", "20": "twenty", "30": "thirty", "40": "forty",
    "50": "fifty", "60": "sixty", "70": "seventy", "80": "eighty",
    "90": "ninety", "100": "hundred",
}

_NUM_TOKEN_RE = re.compile(
    r'(?<![A-Za-z0-9])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:[.,]\d+)?)'
    r'(?=(?:%|(?:bn|mn|tn|mld|mln|bln|tys|bps|TWh|GWh|MWh|GW|MW|[BMTkx])(?![A-Za-z0-9]))|[^\w]|$)',
    re.IGNORECASE,
)
_RANGE_RE = re.compile(
    r'(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:[.,]\d+)?)\s*%?\s*(?:to|–|—|-)\s*(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:[.,]\d+)?)',
    re.IGNORECASE,
)
_SHORT_YEAR_RANGE_RE = re.compile(r'(?<!\d)((?:19|20)\d{2})\s*[-–—]\s*(\d{2})(?!\d)')


def _normalize_num_token(raw: str) -> str:
    if re.fullmatch(r'\d{1,3}(?:,\d{3})+(?:\.\d+)?', raw):
        return raw.replace(',', '')
    return raw.replace(',', '.')


def extract_numbers(text: str) -> list[str]:
    """Извлекает числовые токены (целые и десятичные), исключая маркеры списков в начале строк."""
    cleaned_lines = []
    for line in text.splitlines():
        cl = re.sub(r'^\s*(?:[•\-*]\s*)?(?:</?\w+>\s*)*(?:\d+[.)]\s*)?', '', line)
        cleaned_lines.append(cl)
    cleaned = "\n".join(cleaned_lines)
    matches = _NUM_TOKEN_RE.finditer(cleaned)
    return [_normalize_num_token(m.group(1)) for m in matches]


def check_number_preservation(stage1_text: str, stage2_text: str) -> tuple[bool, str]:
    """Сверяет сохранение ключевых числовых значений из Stage 1 в Stage 2 (Multiset Number Diff)."""
    if not stage1_text.strip():
        return True, "ок"

    s1_nums = extract_numbers(stage1_text)
    s2_nums = extract_numbers(stage2_text)
    s1_low = stage1_text.lower()
    s2_low = stage2_text.lower()

    # Editor разворачивает сокращённые диапазоны лет (напр., 2028-34 -> 2028 to 2034)
    # по правилу запрета тире в диапазонах; оба числа считаем сохранёнными.
    expanded_years: set[str] = set()
    for m in _SHORT_YEAR_RANGE_RE.finditer(stage1_text):
        start, short = m.group(1), m.group(2)
        full_end = start[:2] + short
        if re.search(rf'(?<!\d){start}\s*(?:to|through|until|and|-|–|—)\s*{full_end}(?!\d)', stage2_text, re.IGNORECASE):
            expanded_years.update({start, short})

    ranges = _RANGE_RE.findall(stage1_text)
    range_pairs = [(_normalize_num_token(r[0]), _normalize_num_token(r[1])) for r in ranges]

    missing = []
    for n_str in s1_nums:
        try:
            val = float(n_str)
        except ValueError:
            continue

        if n_str in expanded_years:
            continue

        matched = False
        for s2_val_str in s2_nums:
            try:
                if abs(float(s2_val_str) - val) < 1e-6:
                    matched = True
                    break
            except ValueError:
                pass
        if matched:
            continue

        in_range = False
        for low_r, high_r in range_pairs:
            if n_str in (low_r, high_r):
                other = high_r if n_str == low_r else low_r
                for s2_val_str in s2_nums:
                    try:
                        if abs(float(s2_val_str) - float(other)) < 1e-6:
                            in_range = True
                            break
                    except ValueError:
                        pass
            if in_range:
                break
        if in_range:
            continue

        if "bps" in s2_low or "basis point" in s2_low:
            bps_val = val * 100.0
            for s2_val_str in s2_nums:
                try:
                    if abs(float(s2_val_str) - bps_val) < 1e-4:
                        matched = True
                        break
                except ValueError:
                    pass
            if matched:
                continue

        if "bps" in s1_low or "basis point" in s1_low:
            pct_val = val / 100.0
            for s2_val_str in s2_nums:
                try:
                    if abs(float(s2_val_str) - pct_val) < 1e-4:
                        matched = True
                        break
                except ValueError:
                    pass
            if matched:
                continue

        if n_str in _WORD_NUMS and re.search(rf"\b{_WORD_NUMS[n_str]}\b", s2_low):
            continue

        missing.append(n_str)

    if missing:
        unique_missing = list(dict.fromkeys(missing))
        unique_s1 = list(dict.fromkeys(s1_nums))
        preserved_count = len(unique_s1) - len(unique_missing)
        preserved_ratio = (preserved_count / len(unique_s1)) if unique_s1 else 1.0

        if preserved_ratio >= 0.8:
            return True, "ок"

        # ЛИБО если все основные порядки величин (billion/million) сохранены,
        # чтобы единичные вспомогательные цифры (вроде "five-year" или второстепенных долей)
        # не приводили к ложному сбою редактора.
        major_s1_nums = {
            _normalize_num_token(m.group(1))
            for m in re.finditer(
                r'(?:\$|€|£|PLN\s*)?(?<![A-Za-z0-9])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:[.,]\d+)?)\s*(?:billion|million|trillion|mld|mln|bln|bn|mn|tn|[BMT])(?![A-Za-z0-9])',
                stage1_text,
                re.IGNORECASE,
            )
        }
        if major_s1_nums and all(m not in unique_missing for m in major_s1_nums):
            return True, "ок"

        return False, f"числа из Stage 1 отсутствуют в Stage 2: {', '.join(unique_missing)}"
    return True, "ок"


def lint_style_ticks(text: str) -> list[str]:
    """Детерминированный Style Linter (без LLM).
    Проверяет маркеры стиля:
    1. 'balance sheet' / 'balance-sheet' встречается > 1 раза -> [STYLE] duplicate balance sheet
    2. Слова-паразиты: 'structural', 'compress' / 'compressing', 'aggressive' / 'aggressively',
       'fundamentally reshaping', 'presents the illusion'
    3. Scaffolding-шаблоны: 'The mechanism is clear', 'introduces two critical', 'The takeaway is simple'
    4. Антитезы: 'isn\'t just', 'is not just ... it is'
    5. Менторские глаголы (Tone Ceiling): 'must now', 'will ultimately force', 'pivoting permanently'
    6. Детерминистские слова-усилители: 'inevitably', 'permanently', 'entirely', 'fundamentally',
       'directly', 'effectively', 'will force' -> absolutist tone
    7. Шаблонные зачины / жаргон: 'most investors assume', 'many investors assume',
       'everyone is watching', 'liquidity plumbing' -> cliche opener/jargon
    8. Тире и дефисы в диапазонах: любое '—' / '–' или числовой диапазон через дефис -> dash/range formatting
    9. Доп. шаблоны/слова: 'sits alongside', 'two critical figures', 'bottleneck', 'must'
    """
    flags: list[str] = []
    if not text:
        return flags
    low = text.lower()

    # 1. 'balance sheet' / 'balance-sheet' встречается > 1 раза
    bs_count = len(re.findall(r'\bbalance[-\s]sheet(?:s)?\b', low))
    if bs_count > 1:
        flags.append("[STYLE] duplicate balance sheet")

    # 2. Слова-паразиты
    parasite_patterns = [
        (r'\bstructural\b', "structural"),
        (r'\bcompress(?:ing)?\b', "compress/compressing"),
        (r'\baggressive(?:ly)?\b', "aggressive/aggressively"),
        (r'\bfundamentally\s+reshaping\b', "fundamentally reshaping"),
        (r'\bpresents\s+the\s+illusion\b', "presents the illusion"),
        (r'\bbottleneck(?:s)?\b', "bottleneck"),
    ]
    for pat, name in parasite_patterns:
        if re.search(pat, low):
            flags.append(f"[STYLE] parasite word: {name}")

    # 3. Scaffolding-шаблоны
    scaffolding_patterns = [
        (r'\bthe\s+mechanism\s+is\s+clear\b', "The mechanism is clear"),
        (r'\bintroduces\s+two\s+critical\b', "introduces two critical"),
        (r'\bthe\s+takeaway\s+is\s+simple\b', "The takeaway is simple"),
        (r'\bsits\s+alongside\b', "sits alongside"),
        (r'\btwo\s+critical\s+figures\b', "two critical figures"),
    ]
    for pat, name in scaffolding_patterns:
        if re.search(pat, low):
            flags.append(f"[STYLE] scaffolding: {name}")

    # 4. Антитезы
    if re.search(r"\bisn['\u2019]t\s+just\b", low) or re.search(r"\bis\s+not\s+just\b.*?\bit\s+is\b", low, re.DOTALL):
        flags.append("[STYLE] antithesis: isn't just / is not just ... it is")

    # 5. Менторские глаголы (нарушение Tone Ceiling)
    mentor_patterns = [
        (r'\bmust\s+now\b', "must now"),
        (r'\bwill\s+ultimately\s+force\b', "will ultimately force"),
        (r'\bpivoting\s+permanently\b', "pivoting permanently"),
        (r'\bmust\b', "must"),
    ]
    for pat, name in mentor_patterns:
        if re.search(pat, low):
            flags.append(f"[STYLE] mentor tone: {name}")

    # 6. Детерминистские слова-усилители (ложная категоричность)
    absolutist_patterns = [
        (r'\binevitably\b', "inevitably"),
        (r'\bpermanently\b', "permanently"),
        (r'\bentirely\b', "entirely"),
        (r'\bfundamentally\b', "fundamentally"),
        (r'\bdirectly\b', "directly"),
        (r'\beffectively\b', "effectively"),
        (r'\bwill\s+force\b', "will force"),
    ]
    for pat, name in absolutist_patterns:
        if re.search(pat, low):
            flags.append(f"[STYLE] absolutist tone: {name}")

    # 7. Шаблонные зачины / жаргон
    cliche_patterns = [
        (r'\bmost\s+investors\s+assume\b', "most investors assume"),
        (r'\bmany\s+investors\s+assume\b', "many investors assume"),
        (r'\beveryone\s+is\s+watching\b', "everyone is watching"),
        (r'\bliquidity\s+plumbing\b', "liquidity plumbing"),
    ]
    for pat, name in cliche_patterns:
        if re.search(pat, low):
            flags.append(f"[STYLE] cliche opener/jargon: {name}")

    # 8. Запрет всех длинных/средних тире (— / –) и дефисов в числовых диапазонах
    if "—" in text or "–" in text or re.search(r"\b\d+(?:[.,]\d+)?(?:%|[BMTk])?\s*[–—-]\s*[\$€£]?\d+(?:[.,]\d+)?", text):
        flags.append("[STYLE] dash/range formatting: use 'to' instead of dashes")

    return flags
