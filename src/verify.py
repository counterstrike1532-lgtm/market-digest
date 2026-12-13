"""Верификатор цифр в черновиках (T8d). Это НЕ редактор: не удаляет и не меняет ни
одного символа из того, что написала модель для SHAPE/BODY/FIGURES/SOURCE/
WHY_THIS_ONE/VERDICT/WHY/CHECK_FIRST. Только дописывает отчёт "ЦИФРЫ: ..." сразу
после каждого черновика. Модель, которая ошиблась при извлечении числа, не найдёт
свою же ошибку при повторном чтении - поэтому автокоррекции нет вообще, задача
верификатора только сузить ручную проверку владельца до одной конкретной цифры.

Два уровня:
  a) без LLM, бесплатно, всегда: посимвольная проверка того, что число из FIGURES
     действительно встречается в догруженном тексте нужного сюжета (найденного по
     SOURCE-ссылке черновика) либо в блоке FRESH DATA (эти числа верифицированы
     самим фактом, что пришли из numbers.py, - для них уровень b не нужен).
  b) один запрос Gemini на весь прогон, только для черновиков с их собственным
     VERDICT POST|MAYBE и только по числам со статусом FOUND-в-тексте статьи -
     ловит подмену контекста (не тот год, "на X%" против "до X%", квартал против
     года), которую посимвольная проверка пропускает.
"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
import json
import logging
import os
from pathlib import Path
import re

from . import brain, charts

log = logging.getLogger(__name__)

_DEFAULT_ENTITY_LEDGER_PATH = Path(__file__).resolve().parent.parent / "state" / "entity_ledger.json"
ENTITY_LEDGER_PATH = _DEFAULT_ENTITY_LEDGER_PATH

_DRAFT_RE = re.compile(
    r"(?i)SHAPE:\s*(?P<shape>.*?)\n"
    r"BODY:\s*(?P<body>.*?)\n"
    r"(?:FIGURES|FIGURES\s+USED|DIGITS|NUMBERS)[ \t]*:?[ \t]*(?P<figures>.*?)\n"
    r"(?:SOURCE|SOURCES|ИСТОЧНИК|ИСТОЧНИКИ)[ \t]*:?[ \t]*(?P<source>.*?)\n"
    r"WHY_THIS_ONE:\s*(?P<why_this_one>.*?)\n"
    r"VERDICT:\s*(?P<verdict>.*?)\n"
    r"WHY:\s*(?P<why>.*?)\n"
    # CHECK_FIRST - последнее поле блока, по формату одна строка. Раньше конец
    # определялся lookahead'ом "до следующего SHAPE:", а \s* в нём проглатывал
    # любой разделитель между черновиками (пустые строки, "---" от модели) ВНУТРЬ
    # CHECK_FIRST - аннотация вставлялась после разделителя, визуально прилипая
    # к следующему черновику. Явная граница по одной строке ("[^\n]*", перевод
    # строки не входит независимо от re.S) убирает саму возможность такого сдвига.
    r"CHECK_FIRST:[ \t]*(?P<check_first>[^\n]*)",
    re.S)


def parse_drafts(raw: str) -> list[dict]:
    """Разбирает вывод brain.draft() на отдельные черновики по полям формата.
    Черновик, не выдержавший формат целиком, просто выпадает - остальные
    разбираются независимо, ничего не подменяем."""
    out = []
    for m in _DRAFT_RE.finditer(raw):
        d = {k: (v or "").strip() for k, v in m.groupdict().items()}
        if d.get("body"):
            out.append(d)
    return out


# Порядковые слова-множители (англ. и польск.) - "$45 billion", "8.5 mln PLN".
# Разворачивать до "45,000,000,000" не нужно (T9 fix 3): достаточно, что
# число само по себе распознаётся как число, а искать в тексте источника
# будем словесной формой ("45 billion"), как источник и пишет.
_MAGNITUDE = {
    "thousand": 1e3, "tys": 1e3, "k": 1e3,
    "million": 1e6, "mln": 1e6, "m": 1e6,
    "billion": 1e9, "mld": 1e9, "miliard": 1e9, "miliardy": 1e9, "miliardów": 1e9, "miliardow": 1e9, "b": 1e9,
    "trillion": 1e12, "bln": 1e12, "bilion": 1e12, "biliony": 1e12, "bilionów": 1e12, "bilionow": 1e12, "t": 1e12,
}

_NUM_AND_SUFFIX = re.compile(r"^(\$?\d[\d,.%$]*)\s*(.*)$")


def _split_value(value: str) -> tuple[str, str]:
    """(числовое ядро, словесный хвост): "1.3 percentage points" -> ("1.3",
    "percentage points"), "$45 billion" -> ("$45", "billion"). Не начинается
    с цифры/$ - ядра нет, всё уходит в хвост (не распарсится дальше, честно)."""
    m = _NUM_AND_SUFFIX.match(value.strip())
    if not m:
        return "", value.strip()
    return m.group(1), m.group(2).strip()


_THOUSAND_SEPS = (" ", " ", " ")          # пробел, НБСП, узкий НБСП
_MAGNITUDE_WORDS = (("tys.", 1_000), ("mln", 1_000_000), ("mld", 1_000_000_000))


def _group_thousands(whole: str, sep: str) -> str:
    """"406000" -> "406 000" (или другим разделителем) - разряды по 3 цифры
    справа налево, последняя (левая) группа может быть короче."""
    parts = []
    s = whole
    while len(s) > 3:
        parts.insert(0, s[-3:])
        s = s[:-3]
    parts.insert(0, s)
    return sep.join(parts)


def _polish_thousand_forms(no_sep: str) -> list[str]:
    """no_sep - число без разделителя тысяч, "." - десятичная точка (английская
    форма), если есть. Возвращает польские формы того же числа: разряды
    пробелом / неразрывным пробелом (U+00A0) / узким неразрывным (U+202F) с
    десятичной запятой ("406 000", "15 019,5"), и для круглых целых - словесный
    порядок величины (tys./mln/mld): "406000" -> "406 tys." (T10c req 2)."""
    if "." in no_sep:
        whole, frac = no_sep.split(".", 1)
        dec_part = f",{frac}"
    else:
        whole, frac = no_sep, None
        dec_part = ""

    out = []
    if len(whole) > 3:
        out.extend(_group_thousands(whole, sep) + dec_part for sep in _THOUSAND_SEPS)

    if frac is None and whole.isdigit():
        n = int(whole)
        for word, mag in _MAGNITUDE_WORDS:
            if n and n % mag == 0:
                out.append(f"{n // mag} {word}")
    return out


def _core_number_variants(value: str) -> list[str]:
    """Числовые варианты БЕЗ хвоста-единицы: группа из 3 цифр после запятой -
    разделитель тысяч (английский формат), иначе запятая - десятичная (польский
    формат): "31,0" и "31.0" - одно и то же число.

    Для разделителя тысяч ищем ОБА варианта - "6,872" (как обычно и пишет
    источник) и "6872" (на случай, если источник запятую не ставит). Раньше
    искали только вариант без запятой, из-за чего число, буквально совпадающее
    с текстом источника, помечалось NOT_FOUND.

    Дополнительно (T10c req 2): польские формы разрядов (пробел/НБСП/узкий
    НБСП) и словесный порядок величины (tys./mln/mld) для круглых чисел -
    "406,000" по-польски источник пишет "406 tys.", не "406,000" ни в каком
    варианте разделителя. Это второй эшелон, после прямой цитаты из FIGURES
    (см. quoted_source_form) - но нужен и сам по себе, когда цитаты нет.

    Выделено из _to_search_variants отдельной функцией (T11b): единица
    измерения теперь проверяется отдельно, в окне предложения
    (_unit_matches_in_sentence), а не приклеена к самому искомому числу -
    "4.1 million tons" никогда не встретится в польском тексте дословно.

    T14b: core == "" (value не начинается с цифры/"$" - квалификатор словом
    "over 67 days" или числительное словом "four days longer", см. charts.py
    T14b шаг 1) обязан вернуть [], а не [core] ([""]). Пустая строка
    "находится" в НАЧАЛЕ любого текста через str.find(""), и вызывающий код
    (_find_first в verify_figures_local) принимал бы это за настоящее
    совпадение числового ядра в позиции 0 - реальный, а не гипотетический
    путь к ложному FOUND, см. test_empty_core_never_falsely_found_via_incidental_unit_word."""
    num_part, _suffix = _split_value(value)
    core = re.sub(r"\s+", "", num_part.replace("$", "").replace("%", ""))
    if not core:
        return []
    if re.fullmatch(r"\d+(,\d{3})+(\.\d+)?", core):
        no_sep = core.replace(",", "")
        num_variants = [core, no_sep]
        if "." in no_sep:
            # Тысячи без разделителя И десятичная точка одновременно
            # ("15,019.5" -> "15019.5") - это ещё не польская запись того же
            # числа. Источник в польском тексте пишет разряды слитно и
            # десятичную часть через запятую: "15019,5". Раньше этот вариант
            # не генерировался вовсе, и число, буквально присутствующее в
            # тексте, помечалось NOT_FOUND (боевой прогон 01.08.2026).
            num_variants.append(no_sep.replace(".", ","))
        num_variants += _polish_thousand_forms(no_sep)
    else:
        m = re.fullmatch(r"(\d+)[.,](\d+)", core)
        if m:
            whole, frac = m.groups()
            num_variants = [f"{whole}.{frac}", f"{whole},{frac}"]
        else:
            num_variants = [core]
            num_variants += _polish_thousand_forms(core)
    return num_variants


def _to_search_variants(value: str) -> list[str]:
    """Строковые варианты числа И его хвоста для посимвольного поиска - первый,
    самый строгий эшелон проверки (число и единица склеены в одну строку, как
    их пишет DRAFT_PROMPT). Не находит польскую запись с другим словом-единицей
    ("8.5 million tons" вместо "8,5 mln ton") - для этого второй эшелон,
    _unit_matches_in_sentence (T11b).

    Хвост (единица/порядок слова, "billion", "PLN", "percentage points")
    приклеивается назад с одним пробелом к каждому варианту числа - именно так
    источник и пишет, "45 billion", а не слитно "45billion" (T9 fix 3). "%"
    приклеен без пробела к числу в исходном значении и в _NUM_AND_SUFFIX
    попадает в числовое ядро, а не в хвост - явно выделяем его и добавляем
    польскую форму "23 proc." рядом с "23%" (T10c req 2)."""
    num_part, suffix = _split_value(value)
    is_percent = num_part.endswith("%")
    num_variants = _core_number_variants(value)

    tails = []
    if is_percent:
        tails += ["%", " proc."]
    if suffix:
        tails.append(f" {suffix}")
    if not tails:
        return num_variants
    return [v + t for v in num_variants for t in tails]


# T11b: 0/8 FOUND у польских сюжетов живого прогона 02.08 - _to_search_variants
# переводит ФОРМАТ числа (разряды, запятая, tys./mln/mld), но не слово-единицу
# рядом с ним, поэтому "4.1 million tons" никогда не совпадёт с "4,1 mln ton"
# дословно. Не полный переводчик единиц - таблица по живым случаям, расширять
# по факту следующих прогонов.
_UNIT_SYNONYMS: dict[str, list[str]] = {
    "ton": ["ton", "tony", "tona", "tys. ton", "mln ton"],
    "tons": ["ton", "tony", "tona", "tys. ton", "mln ton"],
    "tonne": ["ton", "tony", "tona", "tys. ton", "mln ton"],
    "tonnes": ["ton", "tony", "tona", "tys. ton", "mln ton"],
    "hectare": ["ha", "hektar", "hektara", "hektarów", "hektarow"],
    "hectares": ["ha", "hektar", "hektara", "hektarów", "hektarow"],
    # Оба варианта диакритики - фиды отдают польский текст без "ł"/"ó" не
    # реже, чем с ними (см. существующие фикстуры этого файла - "obnizyl",
    # не "obniżył").
    "pln": ["zł", "zl", "złotych", "zlotych", "złoty", "zloty", "PLN"],
    "zl": ["zł", "zl", "złotych", "zlotych", "złoty", "zloty", "PLN"],
    "eur": ["euro", "EUR"],
    "euro": ["euro", "EUR"],
    "euros": ["euro", "EUR"],
    "million": ["mln"],
    "m": ["mln", "million", "m"],
    "billion": ["mld", "miliard", "miliardy", "miliardów", "miliardow"],
    "b": ["mld", "billion", "b"],
    "trillion": ["bln", "bilion", "biliony", "bilionów", "bilionow"],
    "thousand": ["tys."],
    "percent": ["proc.", "%"],
    "points": ["pkt proc.", "pkt. proc.", "p.p.", "pp", "punktów procentowych", "punkty procentowe"],
    "percentage": ["pkt proc.", "pkt. proc.", "p.p.", "pp", "punktów procentowych", "punkty procentowe", "proc.", "%"],
    "pp": ["pkt proc.", "pkt. proc.", "p.p.", "pp", "punktów procentowych", "punkty procentowe"],
    "bps": ["pkt proc.", "pkt. proc.", "p.p.", "pp", "punktów procentowych", "punkty procentowe", "bps"],
}


def _unit_groups(value: str) -> list[list[str]]:
    """Синонимы единиц из хвоста value, по одной группе на распознанное слово
    (в т.ч. "%" из числового ядра). Слово не нашлось в таблице - молча
    пропускается, не глушит остальные группы."""
    num_part, suffix = _split_value(value)
    groups: list[list[str]] = []
    seen: set[str] = set()
    if num_part.rstrip().endswith("%"):
        seen.add("percent")
        groups.append(_UNIT_SYNONYMS["percent"])
    for word in suffix.split():
        key = word.strip(".,").lower()
        if key in _UNIT_SYNONYMS and key not in seen:
            seen.add(key)
            groups.append(_UNIT_SYNONYMS[key])
    return groups


def _unit_matches_in_sentence(value: str, sentence: str) -> bool:
    """T11b req 3: FOUND только когда совпало И числовое ядро (проверяется
    отдельно, см. verify_figures_local), И единица - в этом же предложении, не
    обязательно вплотную к числу. Хвост value не распознался в таблице синонимов
    (пустой groups) - единица не подтверждена, матч не засчитывается: молчаливое
    "любая единица подходит" наштамповало бы ложных FOUND, а планку ослаблять
    нельзя (T11 ТЗ)."""
    groups = _unit_groups(value)
    if not groups:
        return False
    low = sentence.lower()
    return all(any(syn.lower() in low for syn in group) for group in groups)


def _to_float(value: str) -> float | None:
    """Числа с тысячным разделителем И десятичной точкой одновременно
    ("15,019.5") раньше ломали конвертацию: код проверял "либо тысячи, либо
    десятичное" по отдельности, а сочетание обеих форм не матчило ни один из
    паттернов - "15,019.5" превращалось в "15.019.5" (две точки, float() падал)
    и число уходило в UNPARSED незаслуженно (найдено живым прогоном после
    T9 fix 3, тот же класс проблемы - см. _MAGNITUDE выше)."""
    num_part, suffix = _split_value(value)
    core = re.sub(r"\s+", "", num_part.replace("$", "").replace("%", ""))
    if re.fullmatch(r"\d+(,\d{3})*(\.\d+)?", core):
        core = core.replace(",", "")
    elif re.fullmatch(r"\d+,\d+", core):
        core = core.replace(",", ".")
    try:
        base = float(core)
    except ValueError:
        return None
    first_word = suffix.split()[0].lower().rstrip(".") if suffix else ""
    return base * _MAGNITUDE.get(first_word, 1.0)


# Единый токенизатор чисел. Десятичная дробь (точка ИЛИ польская запятая) -
# ОДИН токен: "59.6%", "7,2%", "36.58 TWh", "283.6 billion". Раньше номера
# сюжетов и числа вытаскивались через \d+ / \b\d{1,2}\b, и "59.6%" давало два
# целых - 59 и 6, "7.2%" - 7 и 2, отсюда ложные "несуществующие 0, 6, 59" в
# футере Telegram. Разряды тысяч (пробел/запятая + ровно 3 цифры) - тоже
# часть одного токена. Хвост-единица приклеивается, только если идёт вплотную.
_NUMBER_RE = re.compile(
    r"(?<!\w)(?P<num>(?:\d{1,3}(?:[ ,]\d{3})+|\d+)(?:[.,]\d+)?)"
    r"(?P<unit>%|млрд|млн|mld|bln|trillion|billion|million|k|TWh|EUR|PLN|USD|\$|€)?(?!\w)"
)
_TEXT_NUM = _NUMBER_RE


def _normalize_number(num: str) -> str:
    """Каноническая запись числового ядра токена _NUMBER_RE: разряды тысяч
    убираются, десятичная запятая (польский формат) -> точка.
    "7,2" -> "7.2", "1 234,5" -> "1234.5", "15,019.5" -> "15019.5",
    "6,872" -> "6872" (запятая + ровно 3 цифры - разделитель тысяч)."""
    s = num.replace(" ", "").replace("\u00a0", "").replace("\u202f", "")
    if "." in s:
        return s.replace(",", "")
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+", s):
        return s.replace(",", "")
    return s.replace(",", ".")


def extract_numbers(text: str) -> list[str]:
    """Все числа текста как неделимые нормализованные токены (с единицей,
    если она приклеена): "59.6%, 7,2% i 36.58 TWh" -> ["59.6%", "7.2%", "36.58"].
    Дробная часть никогда не становится отдельным числом."""
    return [_normalize_number(m.group("num")) + (m.group("unit") or "")
            for m in _NUMBER_RE.finditer(text or "")]


_SCALE_AFTER_RE = re.compile(
    r"\s*(tys\.?|thousand|mln|million|m|mld|miliard\w*|billion|bn|b|bln|bilion\w*|"
    r"trillion|t|млн|млрд)(?!\w)", re.IGNORECASE)
_SCALE_WORDS = {
    "tys": 1e3, "thousand": 1e3, "k": 1e3,
    "mln": 1e6, "million": 1e6, "m": 1e6, "млн": 1e6,
    "mld": 1e9, "billion": 1e9, "bn": 1e9, "b": 1e9, "млрд": 1e9,
    "bln": 1e12, "trillion": 1e12, "t": 1e12,
}


def _scale_of(word: str) -> float:
    w = word.lower().rstrip(".")
    if w.startswith("miliard"):
        return 1e9
    if w.startswith("bilion"):
        return 1e12
    return _SCALE_WORDS.get(w, 1.0)


def extract_figures(text: str) -> list[dict]:
    """Числа текста со значением: [{raw, base, value, percent}]. base - само
    число ("20" из "20 mld"), value - с учётом порядка величины (2e10), если
    сразу за числом стоит слово-множитель (mld/mln/billion/...). Голые годы
    (1900-2099 без единицы) пропускаются - это не слагаемые."""
    out = []
    text = text or ""
    for m in _NUMBER_RE.finditer(text):
        norm = _normalize_number(m.group("num"))
        unit = m.group("unit") or ""
        try:
            base = float(norm)
        except ValueError:
            continue
        scale = _scale_of(unit) if unit and unit not in ("%", "$", "€") else 1.0
        if scale == 1.0:
            sm = _SCALE_AFTER_RE.match(text, m.end())
            if sm:
                scale = _scale_of(sm.group(1))
        percent = unit == "%" or bool(re.match(r"\s*(?:proc\.|percent)", text[m.end():],
                                               re.IGNORECASE))
        if not unit and scale == 1.0 and _BARE_YEAR.fullmatch(norm):
            continue
        out.append({"raw": m.group(0), "base": base, "value": base * scale,
                    "percent": percent})
    return out


def _sum_of_two_in_text(value: str, text: str, max_terms: int = 400) -> tuple[str, str] | None:
    """Число черновика - явная сумма двух чисел источника (20 mld + 10 mld =
    30 billion)? Возвращает пару слагаемых (как они записаны в тексте) или
    None. Сравнение и по полному значению (с порядком величины), и по голому
    ядру - источник может написать множитель один раз на оба числа ("20 i 10
    mld"). Проценты складываются только с процентами."""
    target = _to_float(value)
    if not target:
        return None
    num_part, suffix = _split_value(value)
    target_base = _to_float(num_part.replace("%", "")) if suffix else target
    is_percent = num_part.endswith("%") or "percent" in suffix.lower()
    terms = [f for f in extract_figures(text) if f["percent"] == is_percent][:max_terms]

    def close(a: float, b: float) -> bool:
        return abs(a - b) <= max(abs(b) * 0.005, 1e-9)

    for i, a in enumerate(terms):
        for b in terms[i + 1:]:
            if close(a["value"] + b["value"], target):
                return a["raw"], b["raw"]
            if target_base and close(a["base"] + b["base"], target_base):
                return a["raw"], b["raw"]
    return None


def _closest_in_text(target: float, text: str) -> str | None:
    """Ближайшее по значению число из текста - для подсказки владельцу при
    NOT_FOUND, но только того же порядка величины (в пределах x10 в любую
    сторону). "closest: 2026" для цели 406000 - шум, не подсказка: год и
    число тысяч не могут быть опечаткой друг друга. Не нашлось ничего
    сопоставимого по порядку - None, а не первое попавшееся число (T10c req 5)."""
    if not target:
        return None
    best, best_diff = None, None
    for m in _TEXT_NUM.finditer(text):
        try:
            f = float(_normalize_number(m.group("num")))
        except ValueError:
            continue
        if not f:
            continue
        ratio = f / target
        if not (0.1 <= ratio <= 10):
            continue
        diff = abs(f - target)
        if best_diff is None or diff < best_diff:
            best, best_diff = m.group("num"), diff
    return best


# T11 ТЗ сам пишет и "Story [N]", и "Source [N]" как равноценные примеры, а
# живой прогон 02.08 после T11c показал третью форму - "Story 3 source text"
# вовсе без скобок. DRAFT_PROMPT не требует буквального формата для этой
# колонки FIGURES ("where it came from"), модель вольна в фразировке - якорное
# слово ловим в любом варианте, скобки опциональны. Перенесено из main.py в
# T11f (verify.py его тоже использует теперь, main → verify - существующее
# направление импорта, обратное дало бы цикл).
_FIGURES_HEADER_RE = re.compile(
    r"^\s*(?:FIGURES(?:\s+USED)?|DIGITS|NUMBERS)[ \t]*:?[ \t]*",
    re.IGNORECASE,
)
_SOURCE_HEADER_RE = re.compile(
    r"^\s*(?:SOURCE|SOURCES|ИСТОЧНИК|ИСТОЧНИКИ)[ \t]*:?[ \t]*",
    re.IGNORECASE,
)
_STORY_REF_RE = re.compile(
    r"(?i)(?:Story|Source|Study|Article|Item|сюжет[а-я]*|источник[а-я]*|в\s+сюжет[а-я]*)"
    # (?!...) после номера: \d+ не откусывает целую часть дроби/процента -
    # "Source 59.6%" не номер сюжета 59 (и не 5 после бэктрекинга).
    r"(?:\s*#?\s*\[?\d+(?![\d%]|[.,]\d)\]?"
    r"(?:\s*(?:,|and|&|и|\+)\s*#?\s*\[?\d+(?![\d%]|[.,]\d)\]?)*)"
)
_STORY_NUM_RE = _STORY_REF_RE

_QUALIFIERS = (
    "over", "about", "roughly", "nearly", "around", "almost",
    "under", "approximately",
)
_QUALIFIER = rf"(?:(?:{'|'.join(_QUALIFIERS)})\s+)?"
_NUM_WORD = "one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve"
_NUM_CORE = (
    rf"(?:{_QUALIFIER}[\$€£]?\d[\d,.%$]*(?:[A-Za-z]+)?(?:-\d[\d,.%$]*(?:[A-Za-z]+)?)?"
    rf"|(?:{_NUM_WORD}))"
)
_NUM_VALUE = rf"{_NUM_CORE}(?:\s+[A-Za-z][\w.]*){{0,3}}"
_MONTH = (
    r"(?:January|February|March|April|May|June|July|August|"
    r"September|October|November|December)"
)
_DATE_VALUE = rf"{_MONTH}\s+\d{{1,2}},?\s+\d{{4}}"
_VALUE = rf"(?:{_DATE_VALUE}|{_NUM_VALUE}(?:\s+(?:to|and)\s+{_NUM_VALUE})?)"

_FIGURE_PAREN = re.compile(rf"^(?P<value>{_VALUE})\s*\(\s*(?P<source>[^()]+?)\s*\)$", re.IGNORECASE)
_FIGURE_SEP = re.compile(
    rf"^(?P<value>{_VALUE})\s*(?:->|—|–|\s+-\s+|:\s*|\s*:\s+|\s+в\s+сюжет[а-я]*\s+)(?P<source>\S.*)$",
    re.IGNORECASE,
)


def parse_figures(text: str) -> list[tuple[str, str]] | None:
    """Парсит блок/поле FIGURES в пары (значение, источник).

    Поддерживает:
      - Регистронезависимый поиск заголовков: FIGURES, FIGURES USED, DIGITS, NUMBERS (с/без двоеточия)
      - Разделители: ->, —, –, -, :, в сюжете
      - Запись величин с буквенными множителями: 24M, $50B
      - Форматы ссылок: Story 1, Story [1], сюжет [1], источник 1, Story [1] and [2], сюжеты 1, 2
      - Возвращает None, если блок отсутствует/пуст или начинается с 'none used'
      - Возвращает [], если текст непустой, но ни одна пара не распарсилась
    """
    text = (text or "").strip()
    if not text:
        return None

    m_hdr = _FIGURES_HEADER_RE.match(text)
    content = text[m_hdr.end():].strip() if m_hdr else text

    if not content or content.lower().startswith("none used"):
        return None

    pairs = []
    for entry in re.split(r"[;\n]", content):
        entry = entry.strip().lstrip("-*•").strip()
        if not entry:
            continue

        m = _FIGURE_PAREN.match(entry) or _FIGURE_SEP.match(entry)
        if m:
            val, src = m.group("value").strip(), m.group("source").strip()
            if "в сюжет" in entry.lower() and not re.search(r"сюжет|story", src, re.IGNORECASE):
                src = f"сюжет {src}"
            if val and src:
                pairs.append((val, src))
            continue

        # Фолбэк для нестандартных числовых записей с явным разделителем
        matched_fallback = False
        for sep_pat in (r"\s*(?:->|—|–)\s*", r"\s+-\s+", r"\s*:\s+", r"\s+в\s+сюжет[а-я]*\s+"):
            parts = re.split(sep_pat, entry, maxsplit=1, flags=re.IGNORECASE)
            if len(parts) == 2 and parts[0].strip() and parts[1].strip():
                v_cand, s_cand = parts[0].strip(), parts[1].strip()
                if re.search(r"\d", v_cand) or any(w in v_cand.lower().split() for w in _NUM_WORD.split("|")):
                    if "в сюжет" in sep_pat and not re.search(r"сюжет|story", s_cand, re.IGNORECASE):
                        s_cand = f"сюжет {s_cand}"
                    pairs.append((v_cand, s_cand))
                    matched_fallback = True
                    break
        if matched_fallback:
            continue

    return pairs


_UNIT_AFTER_RE = re.compile(
    r"\s*(?:%|proc\b|percent\b|pp\b|bps\b|TWh\b|GWh\b|mld\b|mln\b|bln\b|tys\b|"
    r"billion\b|million\b|trillion\b|PLN\b|EUR\b|USD\b|zł)",
    re.IGNORECASE,
)


def parse_sources(text: str) -> list[int]:
    """Извлекает все номера сюжетов из строки или блока SOURCE / SOURCES / ИСТОЧНИК."""
    text = (text or "").strip()
    if not text:
        return []

    header_m = _SOURCE_HEADER_RE.search(text)
    content = text[header_m.end():] if header_m else text
    content = re.split(r"\n[A-Z_]+:\s*", content)[0]

    no_urls = re.sub(r"https?://\S+", "", content)

    numbers: list[int] = []

    # 1. Поиск по фразам: "Story 1", "сюжет [1]", "Story [1] and [2]", "сюжеты 1, 2", "источник 1", "в сюжете 1"
    for m in _STORY_REF_RE.finditer(no_urls):
        span = m.group(0)
        for num_str in re.findall(r"\d+", span):
            n = int(num_str)
            if n not in numbers:
                numbers.append(n)

    # 2. Поиск номеров в квадратных скобках: [1], [2]
    for num_str in re.findall(r"\[(\d+)\]", no_urls):
        n = int(num_str)
        if n not in numbers:
            numbers.append(n)

    # 3. Если был явный заголовок SOURCE:, а ключевых слов "Story/сюжет" внутри не было (например "Source: 1, 2")
    # Токены берём через _NUMBER_RE: дробь/процент/число с единицей - не номер
    # сюжета ("59.6%" раньше давало 59 и 6, "36.58 TWh" - 36 и 58).
    if header_m and not numbers:
        for m in _NUMBER_RE.finditer(no_urls):
            num_str = m.group("num")
            if m.group("unit") or _UNIT_AFTER_RE.match(no_urls, m.end()):
                continue
            # "Source: 1,2" без единицы - список сюжетов, не польская дробь
            if re.fullmatch(r"\d{1,2},\d{1,2}", num_str):
                parts = num_str.split(",")
            elif re.fullmatch(r"\d{1,2}", num_str):
                parts = [num_str]
            else:
                continue
            for p in parts:
                n = int(p)
                if n not in numbers:
                    numbers.append(n)

    return numbers


def _referenced_story_numbers(figures_raw: str) -> list[int]:
    """Номера сюжетов, на которые в FIGURES реально ссылается черновик."""
    pairs = parse_figures(figures_raw) or []
    numbers = []
    for _, source in pairs:
        for n in parse_sources(source):
            if n not in numbers:
                numbers.append(n)
    if not numbers and figures_raw:
        numbers = parse_sources(figures_raw)
    return numbers


def normalize_polish_source_text(text: str) -> str:
    """Нормализует польские десятичные запятые в текстах источников:
    '82,7 proc.' -> '82.7%', '5,0%' -> '5.0%', '4,2 mld' -> '4.2 mld',
    чтобы исключить ложные расхождения из-за разницы разделителей."""
    if not text:
        return ""
    # '82,7 proc.' / '82,7 percent' -> '82.7%'
    text = re.sub(r"(\d+),(\d+)\s*(?:proc\.?|percent)", r"\1.\2%", text, flags=re.IGNORECASE)
    # '5,0%' -> '5.0%'
    text = re.sub(r"(\d+),(\d+)%", r"\1.\2%", text)
    # '4,2 mld' / '4,2 mln' / etc.
    text = re.sub(
        r"(\d+),(\d+)(\s*(?:mld|mln|bln|tys|trillion|billion|million|k|TWh|GWh|EUR|PLN|USD|\$|€|zł))",
        r"\1.\2\3",
        text,
        flags=re.IGNORECASE,
    )
    return text


_MONTH_RE_STR = (
    r"(?:January|February|March|April|May|June|July|August|"
    r"September|October|November|December|"
    r"Jan\.?|Feb\.?|Mar\.?|Apr\.?|Jun\.?|Jul\.?|Aug\.?|Sep\.?|Sept\.?|Oct\.?|Nov\.?|Dec\.?)"
)
_BODY_DATE_RE = re.compile(
    rf"\b(?:{_MONTH_RE_STR}\s+\d{{1,2}}(?:st|nd|rd|th)?,\s*\d{{4}}"
    rf"|{_MONTH_RE_STR}\s+\d{{1,2}}(?:st|nd|rd|th)?\s+\d{{4}}"
    rf"|\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH_RE_STR},?\s+\d{{4}}"
    rf"|(?:January|February|March|April|June|July|August|September|October|November|December)\s+\d{{1,2}}(?:st|nd|rd|th)?"
    rf"|\d{{1,2}}(?:st|nd|rd|th)?\s+(?:January|February|March|April|June|July|August|September|October|November|December))\b",
    re.IGNORECASE,
)


def extract_body_figures(text: str) -> list[str]:
    """Извлекает все числовые конструкции из фактического текста черновика
    с помощью _NUMBER_RE и слов-множителей/единиц. Исключает нумерацию списков
    в начале строк, даты (<Month> <Day>, <Year>, <Day> <Month> <Year>) и
    отдельно стоящие четырехзначные годы (1900-2099) без единиц/валюты."""
    seen: set[str] = set()
    out: list[str] = []
    _UNIT_RE = re.compile(
        r"\s*(tys\.?|thousand|mln|million|m|mld|miliard\w*|billion|bn|b|bln|bilion\w*|"
        r"trillion|t|млн|млрд|TWh|GWh|PLN|EUR|USD|zł|bps|basis\s+points|p\.p\.|pkt\s*proc\.?)\b",
        re.IGNORECASE,
    )
    for line in (text or "").splitlines():
        cl = re.sub(r"^\s*(?:[•\-*]\s*)?(?:<\w+>\s*)?(?:\d+[.)]\s*)?", "", line)
        cl = _BODY_DATE_RE.sub(" ", cl)
        for m in _NUMBER_RE.finditer(cl):
            raw_val = m.group(0)
            num_part = m.group("num")
            unit = m.group("unit")
            after = cl[m.end():]
            sm = _UNIT_RE.match(after)
            has_currency_prefix = m.start() > 0 and cl[m.start() - 1] in "$€£"
            if not unit and not sm and not has_currency_prefix and _BARE_YEAR.fullmatch(_normalize_number(num_part)):
                continue
            if has_currency_prefix and not unit and not sm and _BARE_YEAR.fullmatch(_normalize_number(num_part)):
                val = f"{cl[m.start() - 1]}{raw_val}"
            elif sm and not unit:
                val = f"{raw_val} {sm.group(1)}"
            else:
                val = raw_val
            if val not in seen:
                seen.add(val)
                out.append(val)
    return out


def bodies_for_source(source_field: str, selected: list[dict],
                      figures_raw: str = "") -> list[str]:
    """Тексты сюжетов для верификации (T11f). Сначала - по номеру сюжета из
    FIGURES, затем по номеру из SOURCE. Строковое сопоставление SOURCE-поля
    с URL - только фолбэк, когда номер не разрешился: SOURCE пишет модель
    САМА, отдельно от FIGURES, и опечатка в одну букву URL даёт False в обе
    стороны у подстрочного сравнения."""
    raw_bodies: list[str] = []
    if selected:
        numbers = [n for n in _referenced_story_numbers(figures_raw) if 1 <= n <= len(selected)]
        if not numbers:
            numbers = [n for n in parse_sources(source_field) if 1 <= n <= len(selected)]
        if numbers:
            raw_bodies = [selected[n - 1].get("body") or "" for n in numbers]
        else:
            urls = [u.strip() for u in re.split(r"[,\n]", source_field) if u.strip()]
            if urls:
                for s in selected:
                    item_url = s["item"].url
                    if item_url and any(item_url in u or u in item_url for u in urls):
                        raw_bodies.append(s.get("body") or "")
    else:
        urls = [u.strip() for u in re.split(r"[,\n]", source_field) if u.strip()]
        if urls:
            for s in selected:
                item_url = s["item"].url
                if item_url and any(item_url in u or u in item_url for u in urls):
                    raw_bodies.append(s.get("body") or "")

    return [normalize_polish_source_text(b) for b in raw_bodies]


_BARE_YEAR = re.compile(r"^(19|20)\d{2}$")
_QUOTED = re.compile(r'"([^"]+)"')


def quoted_source_form(source: str) -> str | None:
    """Фрагмент в кавычках из поля FIGURES ("406 tys.") - модель уже указала,
    в какой форме число стоит в источнике. Посимвольный поиск этой цитаты -
    первый и самый дешёвый и надёжный эшелон проверки, до любой реконструкции
    форм (T10c req 1)."""
    m = _QUOTED.search(source)
    return m.group(1) if m else None


def _find_first(text: str, variants: list[str]) -> tuple[int, str] | None:
    """Первое совпадение любого из variants в text - (позиция, сама строка) или
    None. Позиция нужна отдельно от факта совпадения (T11b: чтобы найти
    предложение вокруг числового ядра для проверки единицы), а не только
    да/нет, как раньше давал плоский `any(v in text for v in variants)`."""
    for v in variants:
        idx = text.find(v)
        if idx != -1:
            return idx, v
    return None


_POLISH_MLD_RE = re.compile(r'\b(?:mld|miliard(?:y|ów|ow|a|em|zie)?)\b', re.IGNORECASE)
_POLISH_BLN_RE = re.compile(r'\b(?:bln|bilion(?:y|ów|ow|a|em|zie)?)\b', re.IGNORECASE)
_POLISH_PKT_PROC_RE = re.compile(r'\b(?:pkt\s*proc\.?|punkt(?:y|ów|ow)?\s*procentow(?:ych|e|y)|p\.p\.)\b', re.IGNORECASE)

_ENGLISH_TRILLION_RE = re.compile(r'\b(?:trillion|trill|T)\b', re.IGNORECASE)
_ENGLISH_BILLION_RE = re.compile(r'\b(?:billion|bill|B)\b', re.IGNORECASE)
_ENGLISH_PERCENT_RE = re.compile(r'%|\bpercent\b', re.IGNORECASE)
_ENGLISH_PP_CONTEXT_RE = re.compile(r'\b(?:pkt|point|points|pp|p\.p\.|bps|basis|spread|change|chg|margin|widened|narrowed|difference)\b', re.IGNORECASE)


def _check_polish_scale(value: str, sentence: str) -> tuple[str, str] | None:
    """Проверяет соответствие масштаба и единиц между польским источником и черновиком."""
    # 1. mld ($10^9) в польском -> английский обязан использовать billion / B, trillion -> MISMATCH
    if _POLISH_MLD_RE.search(sentence):
        if _ENGLISH_TRILLION_RE.search(value):
            return "MISMATCH", "Polish source has 'mld' (10^9), draft uses trillion (10^12)"

    # 2. bln ($10^12) в польском -> английский обязан использовать trillion / T, billion -> MISMATCH
    if _POLISH_BLN_RE.search(sentence):
        if _ENGLISH_BILLION_RE.search(value):
            return "MISMATCH", "Polish source has 'bln' (10^12), draft uses billion (10^9)"

    # 3. pkt proc. в польском -> чистый процент без контекста изменения/спреда/bps -> MAYBE
    if _POLISH_PKT_PROC_RE.search(sentence):
        if _ENGLISH_PERCENT_RE.search(value) and not _ENGLISH_PP_CONTEXT_RE.search(value):
            return "MAYBE", "Polish source uses percentage points (pkt proc.), draft uses plain percent without change/spread context"

    return None


def verify_figures_local(pairs: list[tuple[str, str]] | None, bodies: list[str],
                         data_text: str) -> list[dict]:
    """Уровень a. Каждая запись: {value, source, status, matched_in?, closest?}.
    status: FOUND | NOT_FOUND | NO_SOURCE_TEXT | UNPARSED | YEAR.

    Порядок поиска (T10c req 1-2): сначала цитата из FIGURES, если она есть
    ("406 tys.") - её пишет сама модель, форма источника дана прямо в тексте.
    Не нашлось цитаты или она не совпала - реконструированные формы значения
    (_to_search_variants: польские разряды, tys./mln/mld, "23 proc." для
    "23%"). Цитата проверяется ДО проверки "приводится ли value к float" -
    диапазон ("80,000 to 120,000") или дата ("August 1, 2026") не приводятся
    к одному числу, но с цитатой всё равно могут быть найдены посимвольно.

    T11b, третий эшелон (после цитаты и склеенного числа+хвоста): числовое
    ядро БЕЗ хвоста (_core_number_variants) ищется отдельно, и если нашлось -
    единица проверяется в окне того же предложения (_unit_matches_in_sentence),
    не как часть искомой строки. Живой прогон 02.08 дал 0/8 FOUND именно на
    польских сюжетах - "4.1 million tons" не совпадает с "4,1 mln ton"
    посимвольно ни в каком виде, а раздельная проверка числа и единицы это
    ловит. Планка не ослаблена: без совпадения единицы в предложении статус
    остаётся NOT_FOUND, как и раньше.

    UNPARSED - значение структурно распозналось как пара (value, source), но не
    приводится к числу и цитата не нашлась. Раньше такая пара (а также пары
    вроде диапазонов/дат, которые charts.parse_figures вообще не распознавал
    структурно) не долетала до этой функции - знаменатель в отчёте занижался
    без следа (T9b, T10c req 3). Голый год ("2012") - YEAR, не считается
    проверяемым числом вовсе и не входит в знаменатель, но это видно в отчёте
    отдельной пометкой."""
    if not pairs:
        return []
    combined_body = "\n".join(b for b in bodies if b)
    out = []
    for value, source in pairs:
        if _BARE_YEAR.fullmatch(value.strip()):
            out.append({"value": value, "source": source, "status": "YEAR"})
            continue

        quote = quoted_source_form(source)
        variants = ([quote] if quote else []) + _to_search_variants(value)

        if any(v in data_text for v in variants):
            out.append({"value": value, "source": source, "status": "FOUND",
                       "matched_in": "data"})
            continue
        if combined_body and any(v in combined_body for v in variants):
            hit_v = next(v for v in variants if v in combined_body)
            idx = combined_body.find(hit_v)
            start = _sentence_start(combined_body, idx)
            end = _sentence_end(combined_body, idx + len(hit_v))
            sentence = combined_body[start:end]
            scale_issue = _check_polish_scale(value, sentence)
            if scale_issue:
                status, reason = scale_issue
                out.append({"value": value, "source": source, "status": status,
                           "reason": reason, "matched_in": "body"})
                continue
            out.append({"value": value, "source": source, "status": "FOUND",
                       "matched_in": "body"})
            continue

        if combined_body:
            core_hit = _find_first(combined_body, _core_number_variants(value))
            if core_hit is not None:
                idx, matched = core_hit
                start = _sentence_start(combined_body, idx)
                end = _sentence_end(combined_body, idx + len(matched))
                sentence = combined_body[start:end]
                scale_issue = _check_polish_scale(value, sentence)
                if scale_issue:
                    status, reason = scale_issue
                    out.append({"value": value, "source": source, "status": status,
                               "reason": reason, "matched_in": "body"})
                    continue
                if _unit_matches_in_sentence(value, sentence):
                    out.append({"value": value, "source": source, "status": "FOUND",
                               "matched_in": "body"})
                    continue

        if _to_float(value) is None:
            out.append({"value": value, "source": source, "status": "UNPARSED"})
            continue
        if not combined_body:
            out.append({"value": value, "source": source, "status": "NO_SOURCE_TEXT"})
            continue
        # Явная сумма двух чисел источника (20 mld + 10 mld = 30 billion) - не
        # галлюцинация: оба слагаемых в тексте есть, модель только сложила.
        addends = _sum_of_two_in_text(value, combined_body)
        if addends:
            out.append({"value": value, "source": source, "status": "FOUND",
                       "matched_in": "sum", "addends": list(addends)})
            continue
        target = _to_float(value)
        closest = _closest_in_text(target, combined_body)
        # T11b (ГИПОТЕЗА): окно вокруг ближайшего кандидата в digest.log -
        # следующий живой прогон покажет причину NOT_FOUND, а не догадку.
        # Часть значений (пересчёт модели, а не цитата) честно не обязана
        # встречаться в источнике дословно - это не всегда баг верификатора.
        window = _fragment_around(combined_body, [closest], window=80) if closest else None
        out.append({"value": value, "source": source, "status": "NOT_FOUND",
                   "closest": closest, "search_window": window})
    return out


def _is_decimal_dot(text: str, pos: int) -> bool:
    """"." на позиции pos - десятичная точка числа (окружена цифрами с обеих
    сторон), не конец предложения."""
    before = text[pos - 1] if pos > 0 else ""
    after = text[pos + 1] if pos + 1 < len(text) else ""
    return before.isdigit() and after.isdigit()


def _sentence_start(text: str, idx: int) -> int:
    """Начало предложения, содержащего позицию idx - ищем "." назад от idx,
    пропуская десятичные точки ПРЕДЫДУЩИХ чисел. T9 починил границу конца
    (см. _sentence_end), начало оставалось кривым: "GDP grew 3.5 percent and
    inflation hit 4.60%." при поиске "4.60%" - text.rfind(".", 0, idx) цеплялся
    за точку в "3.5" (она же последняя "." перед idx), обрывая фрагмент
    серединой предыдущего предложения - "5 percent and inflation hit 4.60%."
    вместо "GDP grew 3.5 percent and inflation hit 4.60%." (T10c req 4)."""
    pos = idx
    while True:
        dot = text.rfind(".", 0, pos)
        if dot == -1:
            return 0
        if _is_decimal_dot(text, dot):
            pos = dot
            continue
        return dot + 1


def _sentence_end(text: str, idx: int) -> int:
    """Симметрично _sentence_start: ищем "." вперёд от idx, пропуская
    десятичные точки СЛЕДУЮЩИХ чисел в том же предложении."""
    pos = idx
    while True:
        dot = text.find(".", pos)
        if dot == -1:
            return len(text)
        if _is_decimal_dot(text, dot):
            pos = dot + 1
            continue
        return dot + 1


def _sentence_containing(text: str, needle_variants: list[str]) -> str:
    for v in needle_variants:
        idx = text.find(v)
        if idx != -1:
            start = _sentence_start(text, idx)
            # Конец ищем НАЧИНАЯ ПОСЛЕ самого needle, не с его начала - у
            # десятичного числа ("4.60") первая же "." это его собственная
            # точка, а не конец предложения (T9).
            end = _sentence_end(text, idx + len(v))
            return text[start:end].strip()
    return text[:200].strip()


def _fragment_around(text: str, needle_variants: list[str], window: int = 150) -> str:
    for v in needle_variants:
        idx = text.find(v)
        if idx != -1:
            start = max(0, idx - window)
            end = min(len(text), idx + len(v) + window)
            return text[start:end].strip()
    return ""


CONTEXT_PROMPT = """Check whether numbers used in draft social media posts match the context
of their source, not just the digit string. For each pair below: the first line is the
sentence from the draft that uses the number, the second is the surrounding text from the
original source where that same number appears.

Answer MATCH if the draft's use of the number is consistent with the source context: same
year, same period, same unit, same direction ("up to X" is a different claim from "up by X",
a quarter is not a year, a nominal figure is not a real one).
Answer MISMATCH if the context differs in a way that would mislead a reader. Give one reason
under 15 words either way.

PAIRS:
{pairs}

Return JSON only: an array of objects with keys id, verdict ("MATCH" or "MISMATCH"), why.
"""


def _verify_context_llm(candidates: list[dict]) -> dict[int, dict]:
    """Один вызов на весь прогон. candidates: [{"id", "draft_sentence", "source_fragment"}].
    Возвращает {id: {"verdict": "MATCH"|"MISMATCH", "why": "..."}}."""
    if not candidates:
        return {}
    pairs_txt = "\n\n".join(
        f'id={c["id"]}\ndraft: "{c["draft_sentence"]}"\nsource: "{c["source_fragment"]}"'
        for c in candidates)
    try:
        raw = brain._call(CONTEXT_PROMPT.format(pairs=pairs_txt), as_json=True,
                          temperature=0.1, no_thinking=True)
        res = brain._parse_json(raw)
        return {int(r["id"]): r for r in res if "id" in r}
    except Exception as exc:
        log.warning("контекстная проверка цифр (уровень b) упала: %s", exc)
        return {}


def _render(level_a: list[dict], level_b: dict[str, dict]) -> tuple[str, bool, list[str]]:
    """Возвращает (строка отчёта ЦИФРЫ с эмодзи, downgrade_to_maybe, спорные значения).

    Знаменатель - число ПАР в FIGURES (countable), а не число распознанных как
    число значений. YEAR исключается из знаменателя явно (голый год - легитимно
    не проверяемое число), UNPARSED - нет: это реальная пара, просто без единицы
    измерения, которую мы умеем сверять, и её обязаны показать честно (T9b).

    downgrade=True при ЛЮБОМ NOT_FOUND, MISMATCH или UNPARSED (T9 fix 6):
    непроверенное число - это не проверенное число, POST с непроверенной цифрой
    не может остаться чистым POST. offending перечисляет ВСЕ такие значения
    сразу, не только первое найденное - иначе владелец узнаёт про остальные
    только после ручной проверки первого."""
    if not level_a:
        return "✅ verified (no figures used)", False, []

    countable = [r for r in level_a if r["status"] != "YEAR"]
    year_n = len(level_a) - len(countable)
    year_note = f" (+{year_n} year{'s' if year_n != 1 else ''} not counted)" if year_n else ""

    if not countable:
        return f"✅ verified (no checkable figures{year_note})", False, []

    not_found = [r for r in countable if r["status"] == "NOT_FOUND"]
    no_source = [r for r in countable if r["status"] == "NO_SOURCE_TEXT"]
    unparsed = [r for r in countable if r["status"] == "UNPARSED"]

    mismatches = []
    mismatched_values = set()
    for r in countable:
        if r["status"] == "MISMATCH":
            mismatches.append((r, {"why": r.get("reason", "scale mismatch")}))
            mismatched_values.add(r["value"])
            continue
        if r["status"] != "FOUND":
            continue
        lb = level_b.get(r["value"])
        if lb and lb.get("verdict") == "MISMATCH":
            mismatches.append((r, lb))
            mismatched_values.add(r["value"])

    maybes = [r for r in countable if r["status"] == "MAYBE"]
    maybe_values = {r["value"] for r in maybes}

    found = [r for r in countable
             if r["status"] == "FOUND" and r["value"] not in mismatched_values]
    denom = len(countable)

    if no_source and not (found or not_found or mismatches or unparsed):
        return f"❌ source text not fetched - figures are on you to verify{year_note}", \
            False, []

    offending = ([r["value"] for r in not_found] + [v for v in mismatched_values]
                + [r["value"] for r in unparsed] + [v for v in maybe_values])
    downgrade = bool(offending)

    problems = []
    if not_found:
        r = not_found[0]
        closest = f' (closest: "{r["closest"]}")' if r.get("closest") else ""
        # T11b: окно вокруг ближайшего кандидата - в digest.log (это уходит
        # только в build_message()/полный отчёт, не в Telegram), не догадка,
        # а то, что реально стояло в тексте источника рядом с искомым числом.
        window = f' [window: "{r["search_window"]}"]' if r.get("search_window") else ""
        extra = f" +{len(not_found) - 1} more" if len(not_found) > 1 else ""
        problems.append(f'"{r["value"]}" not found{closest}{window}{extra}')
    if mismatches:
        r, lb = mismatches[0]
        why = (lb.get("why") or "").strip()
        extra = f" +{len(mismatches) - 1} more" if len(mismatches) > 1 else ""
        problems.append(f'"{r["value"]}" context mismatch - {why}{extra}')
    if maybes:
        r = maybes[0]
        why = (r.get("reason") or "verify percentage points").strip()
        extra = f" +{len(maybes) - 1} more" if len(maybes) > 1 else ""
        problems.append(f'"{r["value"]}" - {why}{extra}')
    if unparsed:
        vals = ", ".join(f'"{r["value"]}"' for r in unparsed)
        problems.append(f"{len(unparsed)} unparsed ({vals})")
    if no_source:
        problems.append(f"{len(no_source)} from an unfetched source")

    if problems:
        return (f"⚠️ {len(found)}/{denom} found{year_note} - " + "; ".join(problems)
                + " - fix/verify by hand"), downgrade, offending

    ctx_note = ", context ok" if level_b else ""
    return f"✅ verified ({len(found)}/{denom} found{ctx_note}){year_note}", False, []


_MODEL_DRAFT_HEADER = re.compile(r"^[ \t]*\**\s*DRAFT\s*\d*\s*\**[ \t]*:?[ \t]*$",
                                 re.IGNORECASE)


def _strip_model_header(segment: str) -> str:
    """Модель иногда сама печатает "DRAFT n" прямо перед SHAPE: - рендерер всегда
    подписывает заголовок сам, в каноническом формате "DRAFT n (shape)", поэтому
    чужой заголовок вырезается, а не дублируется. Раньше он просто дописывался
    следом без разделителя - "DRAFT 2DRAFT 2 (A)" (T9e)."""
    lines = segment.rstrip().splitlines()
    if lines and _MODEL_DRAFT_HEADER.match(lines[-1]):
        lines.pop()
    return "\n".join(lines).rstrip()


_LEDGER_ENTITY_STOPWORDS = {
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
    "Thursday", "Friday", "Saturday", "Sunday", "Annual", "Quarterly", "Monthly",
    "Daily", "Weekly", "First", "Second", "Third", "Fourth", "Half", "Full", "Nine",
    "PLN", "EUR", "USD", "GDP", "NIM", "WACC", "ROIC", "GAAP", "EBITDA", "CAPEX",
    "IPO", "ETF", "US", "EU", "UK", "AI", "Q1", "Q2", "Q3", "Q4", "H1", "H2", "FY",
    "9M", "YTD", "TTM", "ESA",
    "TWh", "GWh", "MWh", "Yield", "Yields", "Export", "Exports", "Import", "Imports",
    "Revenue", "Debt", "Capex", "Profit", "Loss", "Spending", "Credit", "Lending",
    "Rates", "Spreads", "Margins",
}

_LEDGER_METRIC_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("loss", re.compile(r"\b(?:net\s+)?loss(?:es)?\b", re.IGNORECASE)),
    ("revenue", re.compile(r"\b(?:revenue|revenues|sales|ARR)\b", re.IGNORECASE)),
    ("yield", re.compile(r"\b(?:yield|yields|coupon|interest\s+rate|borrowing\s+rate|borrowing\s+cost)\b", re.IGNORECASE)),
    ("debt", re.compile(r"\b(?:debt|loan|credit\s+line|credit\s+facility|borrowings?)\b", re.IGNORECASE)),
    ("capex", re.compile(r"\b(?:capex|capital\s+expenditures?)\b", re.IGNORECASE)),
    ("backlog", re.compile(r"\b(?:backlog|commitments?)\b", re.IGNORECASE)),
    ("profit", re.compile(r"\b(?:net\s+profit|profit|net\s+income|EBITDA)\b", re.IGNORECASE)),
)

_LEDGER_PERIOD_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("H1", re.compile(r"\b(?:H1|first[-\s]+half)\b", re.IGNORECASE)),
    ("9M", re.compile(r"\b(?:9M|nine[-\s]+month)\b", re.IGNORECASE)),
    ("quarterly", re.compile(r"\b(?:Q[1-4]|quarter(?:ly)?)\b", re.IGNORECASE)),
    ("annual", re.compile(r"\b(?:annual(?:ly)?|full[-\s]+year|FY\d*)\b", re.IGNORECASE)),
)

_LEDGER_NUM_RE = re.compile(
    r"(?P<val>[\$€£]?\d+(?:,\d{3})*(?:\.\d+)?\s*"
    r"(?:trillion|billion|million|thousand|mld|mln|bln|tys\.?|%|B\b|M\b|T\b|PLN\b|EUR\b|USD\b)?)",
    re.IGNORECASE,
)


def _ledger_parse_numeric(val_str: str) -> float | None:
    s = (val_str or "").strip()
    if not s:
        return None
    m = re.match(r"^[\$€£]?(\d+(?:,\d{3})*(?:\.\d+)?)\s*([A-Za-z.%]+)?$", s)
    if not m:
        return _to_float(s)
    num_core = m.group(1).replace(",", "")
    suffix = (m.group(2) or "").strip()
    if suffix.upper() == "B":
        return _to_float(f"{num_core} billion")
    if suffix.upper() == "M":
        return _to_float(f"{num_core} million")
    if suffix.upper() == "T":
        return _to_float(f"{num_core} trillion")
    if suffix == "%":
        return _to_float(num_core)
    return _to_float(f"{num_core} {suffix}".strip())


def _bind_nearest_to_numbers(
    matches: list[tuple[str, re.Match]],
    num_matches: list[tuple[re.Match, str, float]],
    max_dist: int = 35,
) -> dict[int, tuple[int, str]]:
    """Привязывает каждый маркер к ближайшему числу в окне не более max_dist символов."""
    bound: dict[int, tuple[int, str]] = {}
    for label, m in matches:
        m_start, m_end = m.start(), m.end()
        nearest_idx = None
        nearest_dist = None
        for idx, (nm, _, _) in enumerate(num_matches):
            dist = max(0, m_start - nm.end(), nm.start() - m_end)
            if nearest_dist is None or dist < nearest_dist:
                nearest_dist = dist
                nearest_idx = idx
        if nearest_idx is not None and nearest_dist is not None and nearest_dist <= max_dist:
            prev_best = bound.get(nearest_idx)
            if prev_best is None or nearest_dist < prev_best[0]:
                bound[nearest_idx] = (nearest_dist, label)
    return bound


def extract_entity_metrics(text: str) -> list[dict]:
    """Извлекает (entity, metric, period, value, numeric_value) из предложений черновика."""
    clean = re.sub(r"<[^>]+>", " ", text or "")
    if not clean.strip():
        return []
    clean = _BODY_DATE_RE.sub(" ", clean)

    camel_re = re.compile(r"\b[A-Z][a-z]+[A-Z][A-Za-z0-9]*\b")
    proper_re = re.compile(r"\b[A-Z][A-Za-z0-9]{2,}\b")

    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", clean) if s.strip()]
    primary_entity = ""
    for sent in sentences:
        camels = [t for t in camel_re.findall(sent) if t not in _LEDGER_ENTITY_STOPWORDS]
        if camels:
            primary_entity = camels[0]
            break
        propers = [t for t in proper_re.findall(sent) if t not in _LEDGER_ENTITY_STOPWORDS]
        if propers:
            primary_entity = propers[0]
            break

    extracted: list[dict] = []
    entity_tok_re = re.compile(r"\b(?:[A-Z][a-z]+[A-Z][A-Za-z0-9]*|[A-Z][A-Za-z0-9]{2,})\b")
    for sent in sentences:
        sent_entities = [
            tok for tok in entity_tok_re.findall(sent)
            if tok not in _LEDGER_ENTITY_STOPWORDS
        ]
        sent_entity = sent_entities[0] if sent_entities else primary_entity
        if not sent_entity:
            continue

        clauses = [c.strip() for c in re.split(r"\s*(?:;|,\s*(?:while|whereas|and|but))\s+", sent) if c.strip()]
        for clause in clauses:
            clause_ents = [
                tok for tok in entity_tok_re.findall(clause)
                if tok not in _LEDGER_ENTITY_STOPWORDS
            ]
            clause_entity = clause_ents[0] if clause_ents else sent_entity

            period_hits: list[tuple[str, re.Match]] = []
            for p_name, p_pat in _LEDGER_PERIOD_PATTERNS:
                for pm in p_pat.finditer(clause):
                    period_hits.append((p_name, pm))

            num_matches = []
            for nm in _LEDGER_NUM_RE.finditer(clause):
                raw_val = nm.group("val").strip()
                if not raw_val or _BARE_YEAR.fullmatch(raw_val):
                    continue
                # Исключаем цифры внутри буквенно-цифровых кодов (H1, Q3, FY26) и голые маркеры периода (9M)
                if nm.start() > 0 and clause[nm.start() - 1].isalpha():
                    continue
                if raw_val[0] not in "$€£" and any(
                    pm.start() <= nm.start() and nm.end() <= pm.end()
                    for _, pm in period_hits
                ):
                    continue
                num_val = _ledger_parse_numeric(raw_val)
                if num_val is None:
                    continue
                num_matches.append((nm, raw_val, num_val))

            if not num_matches:
                continue

            metric_hits = [
                (metric_name, mm)
                for metric_name, pat in _LEDGER_METRIC_PATTERNS
                for mm in pat.finditer(clause)
            ]
            bound_metrics = _bind_nearest_to_numbers(metric_hits, num_matches)
            bound_periods = _bind_nearest_to_numbers(period_hits, num_matches)

            for idx, (nm, raw_val, num_val) in enumerate(num_matches):
                metric_hit = bound_metrics.get(idx)
                if not metric_hit:
                    continue
                matched_metric = metric_hit[1]
                period_hit = bound_periods.get(idx)
                period = period_hit[1] if period_hit else ""

                # Уточняем сущность по ближайшему упоминанию до числа в той же клаузе
                local_ents = [
                    t for t in entity_tok_re.findall(clause[:nm.start() + 10])
                    if t not in _LEDGER_ENTITY_STOPWORDS
                ]
                row_entity = local_ents[-1] if local_ents else clause_entity

                extracted.append({
                    "entity": row_entity,
                    "metric": matched_metric,
                    "period": period,
                    "value": raw_val,
                    "numeric_value": num_val,
                })
    return extracted


def load_entity_ledger(
    days: int = 14,
    now: datetime | None = None,
    path: Path | None = None,
) -> list[dict]:
    """Читает записи из state/entity_ledger.json за скользящее окно `days` (14 дней)."""
    target = path or ENTITY_LEDGER_PATH
    if not target.exists():
        return []
    try:
        raw = target.read_text(encoding="utf-8")
        data = json.loads(raw) if raw.strip() else []
    except Exception as exc:
        log.warning("Ошибка чтения entity_ledger (%s): %s", target, exc)
        return []
    if not isinstance(data, list):
        return []

    ref_now = now or datetime.now(timezone.utc)
    cutoff_date = (ref_now - timedelta(days=days)).strftime("%Y-%m-%d")
    kept: list[dict] = []
    for row in data:
        if not isinstance(row, dict):
            continue
        row_date = str(row.get("date") or "")
        if row_date >= cutoff_date:
            kept.append(row)
    return kept


def check_and_update_entity_ledger(
    text: str,
    now: datetime | None = None,
    path: Path | None = None,
    days: int = 14,
) -> list[str]:
    """Сверяет ключевые метрики по сущности с 14-дневным реестром и обновляет его."""
    target = path or ENTITY_LEDGER_PATH
    ref_now = now or datetime.now(timezone.utc)
    today_str = ref_now.strftime("%Y-%m-%d")

    ledger = load_entity_ledger(days=days, now=ref_now, path=target)
    current_items = extract_entity_metrics(text)
    if not current_items:
        return []

    conflicts: list[str] = []
    seen_conflicts: set[str] = set()
    flow_metrics = {"loss", "revenue", "profit", "capex"}

    for item in current_items:
        ent = item["entity"]
        metric = item["metric"]
        new_period = item["period"]
        new_num = item["numeric_value"]

        for prev in ledger:
            if str(prev.get("entity") or "").lower() != ent.lower():
                continue
            if str(prev.get("metric") or "").lower() != metric.lower():
                continue

            old_date = str(prev.get("date") or "")
            if old_date == today_str:
                continue
            old_val = str(prev.get("value") or "")
            old_period = str(prev.get("period") or "")
            old_num = prev.get("numeric_value")
            if old_num is None:
                old_num = _ledger_parse_numeric(old_val)
            if old_num is None:
                continue

            is_conflict = False
            # 1. Накопительная инверсия: H1 > 9M
            if metric in flow_metrics and {old_period, new_period} == {"H1", "9M"}:
                h1_val = old_num if old_period == "H1" else new_num
                m9_val = new_num if new_period == "9M" else old_num
                if m9_val < h1_val:
                    is_conflict = True
            # 2. Годовая vs квартальная: квартальная >= 40% от годовой (сопоставимый масштаб)
            elif metric in flow_metrics and {old_period, new_period} == {"annual", "quarterly"}:
                ann_val = old_num if old_period == "annual" else new_num
                q_val = new_num if new_period == "quarterly" else old_num
                if ann_val > 0 and q_val >= 0.4 * ann_val:
                    is_conflict = True
            # 3. Расхождение значений по той же метрике/периоду
            elif old_period == new_period or not old_period or not new_period:
                if abs(new_num - old_num) > max(abs(old_num) * 0.01, 1e-6):
                    is_conflict = True

            if is_conflict:
                msg = f"⚠️ CROSS-DAY CONFLICT: {ent} {metric} differs from {old_date} ({old_val})"
                if msg not in seen_conflicts:
                    seen_conflicts.add(msg)
                    conflicts.append(msg)

    for item in current_items:
        ledger.append({
            "entity": item["entity"],
            "metric": item["metric"],
            "period": item["period"],
            "value": item["value"],
            "numeric_value": item["numeric_value"],
            "date": today_str,
        })

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(ledger, indent=2, ensure_ascii=False), encoding="utf-8")
    return conflicts


def _report_lines(b: dict) -> list[str]:
    if b.get("_parse_failed"):
        lines = ["ЦИФРЫ: ⚠️ FIGURES не распарсился - проверь числа руками"]
    else:
        lines = [f"ЦИФРЫ: {b['_report']}"]
        if b["_downgrade"] and b["verdict"].strip().upper() == "POST":
            values = ", ".join(f'"{v}"' for v in b["_offending"])
            lines.append(f'  ! верификатор: VERDICT эффективно MAYBE - '
                        f'сверь {values} перед публикацией')
    for conflict in b.get("_cross_day_conflicts") or []:
        lines.append(conflict)
    return lines


def _empty_stats() -> dict:
    return {"drafted": 0, "verdicts": {"POST": 0, "MAYBE": 0, "SKIP": 0},
           "figures": {"found": 0, "not_found": 0, "mismatch": 0,
                       "unparsed": 0, "no_source": 0}}


def _stats_from_blocks(blocks: list[dict]) -> dict:
    """Метрики прогона (T9d): вердикты С УЧЁТОМ понижения верификатором (не
    сырой VERDICT черновика) и статусы цифр по всем блокам сразу. Годы (status
    YEAR) не считаются - это не проверяемое число, см. verify_figures_local."""
    stats = _empty_stats()
    stats["drafted"] = len(blocks)
    for b in blocks:
        v = b["verdict"].strip().upper()
        if v in stats["verdicts"]:
            if b.get("_downgrade") and v == "POST":
                v = "MAYBE"
            stats["verdicts"][v] += 1

        if b.get("_parse_failed"):
            continue
        for r in b["_level_a"]:
            status = r["status"]
            if status == "YEAR":
                continue
            if status == "FOUND":
                lb = b["_level_b"].get(r["value"])
                key = "mismatch" if lb and lb.get("verdict") == "MISMATCH" else "found"
            elif status in ("MISMATCH", "MAYBE"):
                key = "mismatch"
            elif status == "NOT_FOUND":
                key = "not_found"
            elif status == "UNPARSED":
                key = "unparsed"
            elif status == "NO_SOURCE_TEXT":
                key = "no_source"
            else:
                continue
            stats["figures"][key] += 1
    return stats


def verify_drafts(drafts_text: str, selected: list[dict],
                  data_text: str,
                  ledger_path: Path | None = None,
                  now: datetime | None = None) -> tuple[str, dict, list[dict]]:
    """Точка входа. Дописывает под каждым черновиком строку "ЦИФРЫ: ..." и, если
    хоть одно число NOT_FOUND или MISMATCH, явную пометку о принудительном
    понижении VERDICT до MAYBE - саму строку VERDICT черновика не трогает, только
    добавляет новые строки следом. Формат не разобрался - возвращает исходный
    текст как есть, ничего не теряя.

    Один проход regex.finditer по тексту: и данные для проверки, и позиция для
    вставки берутся из ОДНИХ И ТЕХ ЖЕ match-объектов, поэтому аннотация физически
    не может уехать не к своему черновику (раньше data и место вставки собирались
    двумя независимыми проходами, синхронизированными только счётчиком по индексу -
    один непарный матч расходил их на весь оставшийся текст).

    Третье значение - blocks: те же структуры, что использовались для сборки
    текста (shape/body/figures/source/verdict/why/check_first/_level_a/_report/
    _downgrade/_offending), без повторного захода в Gemini. Нужны T10d-рендереру
    Telegram-сообщений - разбирать заново уже готовый плоский текст обратно в
    поля было бы хрупко и дублировало бы эту же работу."""
    blocks = []
    for m in _DRAFT_RE.finditer(drafts_text):
        d = {k: (v or "").strip() for k, v in m.groupdict().items()}
        d["_match"] = m
        blocks.append(d)

    if not blocks:
        log.warning("verify: не удалось разобрать черновики по формату - цифры не проверены")
        return drafts_text, _empty_stats(), []

    for b in blocks:
        raw_figures = b["figures"].strip()
        raw_declared = parse_figures(raw_figures) or []
        declared_figures = [
            (v, s) for v, s in raw_declared
            if re.search(r"\d", v) and (quoted_source_form(s) or not _BODY_DATE_RE.fullmatch(v.strip()))
        ]
        no_figures_declared = (not raw_figures) or raw_figures.lower().startswith("none used")
        b["_parse_failed"] = (not no_figures_declared) and not raw_declared and bool(raw_figures)
        bodies = bodies_for_source(b["source"], selected, raw_figures)
        b["_bodies"] = bodies

        # Сквозная верификация всех чисел из body черновика (ликвидация слепоты знаменателя):
        # извлекаем ВСЕ числа из body, объединяем с объявленными в FIGURES
        body_nums = extract_body_figures(b.get("body", ""))
        default_src = declared_figures[0][1] if declared_figures else (b.get("source") or "body")
        declared_forms = set()
        for v, _ in declared_figures:
            declared_forms.add(v)
            c, s = _split_value(v)
            if c:
                declared_forms.add(c)
                if s:
                    declared_forms.add(f"{c} {s.split()[0]}")
        combined_pairs = list(declared_figures)
        for bn in body_nums:
            c_bn, _ = _split_value(bn)
            if bn not in declared_forms and (not c_bn or c_bn not in declared_forms):
                combined_pairs.append((bn, default_src))

        # Если парсер блока FIGURES упал, но в body есть числа, не прячем их
        figures_to_verify = combined_pairs if combined_pairs else (declared_figures if declared_figures else None)
        b["_level_a"] = verify_figures_local(figures_to_verify, bodies, data_text)

        use_ledger = (
            ledger_path is not None
            or ENTITY_LEDGER_PATH != _DEFAULT_ENTITY_LEDGER_PATH
            or ENTITY_LEDGER_PATH.exists()
            or os.environ.get("NEWSBOT_ALLOW_LIVE") == "1"
            or os.environ.get("NEWSBOT_PERSIST_STATE") == "1"
        )
        if use_ledger:
            b["_cross_day_conflicts"] = check_and_update_entity_ledger(
                b.get("body", ""),
                now=now,
                path=ledger_path or ENTITY_LEDGER_PATH,
            )
        else:
            b["_cross_day_conflicts"] = []

    candidates = []
    for i, b in enumerate(blocks):
        if b["_parse_failed"] or b["verdict"].strip().upper() not in ("POST", "MAYBE"):
            continue
        combined_body = "\n".join(x for x in b["_bodies"] if x)
        for r in b["_level_a"]:
            if r["status"] != "FOUND" or r.get("matched_in") != "body":
                continue          # FRESH DATA уже верифицирован по построению
            # фрагмент источника ищем теми же вариантами, что нашли значение в
            # verify_figures_local (с цитатой из FIGURES, если она есть) -
            # иначе матч, найденный только по цитате, здесь не находился бы
            # вовсе, и candidate тихо терялся (T10c).
            quote = quoted_source_form(r["source"])
            source_variants = ([quote] if quote else []) + _to_search_variants(r["value"])
            fragment = _fragment_around(combined_body, source_variants)
            if not fragment:
                continue
            # предложение черновика ищем английскими вариантами value - BODY
            # черновика пишет модель по-английски (DRAFT_PROMPT), польская
            # цитата там искать нечего. Если значения в BODY дословно нет,
            # _sentence_containing тихо откатится на первые 200 символов текста -
            # случайное предложение, не имеющее отношения к этой цифре, уйдёт
            # в LLM как "то самое" и получит MISMATCH не по делу (боевой прогон:
            # претензия про год приклеилась к "0.50%" - разъезжающаяся пара).
            # Не находится дословно - не строим кандидата вовсе (T10c req 6).
            draft_variants = _to_search_variants(r["value"])
            if not any(v in b["body"] for v in draft_variants):
                continue
            candidates.append({
                "id": len(candidates), "draft_idx": i, "value": r["value"],
                "draft_sentence": _sentence_containing(b["body"], draft_variants),
                "source_fragment": fragment,
            })

    level_b_raw = _verify_context_llm(candidates) if candidates else {}
    for i, b in enumerate(blocks):
        b["_level_b"] = {c["value"]: level_b_raw[c["id"]]
                         for c in candidates
                         if c["draft_idx"] == i and c["id"] in level_b_raw}
        if not b["_parse_failed"]:
            b["_report"], b["_downgrade"], b["_offending"] = \
                _render(b["_level_a"], b["_level_b"])

    stats = _stats_from_blocks(blocks)

    out_parts, pos = [], 0
    for i, b in enumerate(blocks, 1):
        m = b["_match"]
        # заголовок "DRAFT n" печатает рендерер, не модель: в одном прогоне модель
        # сама подписала черновики "DRAFT 1/2/3", в другом - нет, промпт этого не
        # требует буквально. Нумерация не должна зависеть от того, вставит ли
        # модель такую строку в конкретном ответе - свою, если есть, вырезаем.
        segment = _strip_model_header(drafts_text[pos:m.start()])
        if segment:
            out_parts.append(segment + "\n\n")
        elif i > 1:
            # гарантируем пустую строку между черновиками, даже если в сырых
            # данных модели её не было - иначе соседние черновики слипаются (T9e)
            out_parts.append("\n\n")
        out_parts.append(f"DRAFT {i} ({b['shape'] or '?'})\n")
        out_parts.append(drafts_text[m.start():m.end()])
        out_parts.append("\n" + "\n".join(_report_lines(b)))
        pos = m.end()
    out_parts.append(drafts_text[pos:])
    return "".join(out_parts), stats, blocks
