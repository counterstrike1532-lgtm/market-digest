"""Тесты для hugs_parser и hugs_workflow (на моках, без живой сети и ключей)."""
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch

import bs4
import pytest

from src import brain
from src.hugs_parser import (
    HugsPost,
    clean_post_text,
    fetch_channel_posts,
    filter_posts,
    get_prev_page_before_id,
    is_promo_post,
    parse_page_posts,
    parse_post_from_html,
)
from src.hugs_workflow import (
    build_final_message,
    format_posts_for_prompt,
    run_llm_analysis,
    run_workflow,
)

# Образец HTML Telegram-канала с разными типами сообщений
SAMPLE_HTML = """
<div class="tgme_channel_history js-message_history">
  <!-- Обычный пост с новостью -->
  <div class="tgme_widget_message_wrap js-widget_message_wrap">
    <div class="tgme_widget_message js-widget_message" data-post="HugsFund/101">
      <div class="tgme_widget_message_bubble">
        <div class="tgme_widget_message_text js-message_text" dir="auto">
          <b>Мінфін США</b> провів аукціон 30-річних облігацій.<br/>
          Дохідність склала 5.216%, що є максимумом з 2001 року.<br/><br/>
          <a href="https://www.bloomberg.com/news/articles/sample">Bloomberg</a>
          <br/><br/>
          Сайт | LifeHUGS | AgentHUGS | YouTUBE Еріка Наймана
        </div>
      </div>
      <div class="tgme_widget_message_footer">
        <div class="tgme_widget_message_info">
          <a class="tgme_widget_message_date" href="https://t.me/HugsFund/101">
            <time class="time" datetime="2026-08-20T14:00:00+00:00">16:00</time>
          </a>
        </div>
      </div>
    </div>
  </div>

  <!-- Пост с видео (где есть тег time для длительности) -->
  <div class="tgme_widget_message_wrap js-widget_message_wrap">
    <div class="tgme_widget_message js-widget_message" data-post="HugsFund/102">
      <div class="tgme_widget_message_bubble">
        <time class="message_video_duration">0:45</time>
        <div class="tgme_widget_message_text js-message_text" dir="auto">
          Anthropic готує новий клас акцій із посиленим правом голосу.<br/>
          Джерело: The Information.
        </div>
      </div>
      <div class="tgme_widget_message_footer">
        <div class="tgme_widget_message_info">
          <time class="time" datetime="2026-08-20T12:30:00+00:00">14:30</time>
        </div>
      </div>
    </div>
  </div>

  <!-- Рекламный пост (ссылка на Google Forms) -->
  <div class="tgme_widget_message_wrap js-widget_message_wrap">
    <div class="tgme_widget_message js-widget_message" data-post="HugsFund/103">
      <div class="tgme_widget_message_bubble">
        <div class="tgme_widget_message_text js-message_text" dir="auto">
          Запрошуємо на відкритий вебінар по інвестиціям!<br/>
          Реєстрація за посиланням: <a href="https://forms.gle/sample123">forms.gle</a>
        </div>
      </div>
      <div class="tgme_widget_message_footer">
        <time class="time" datetime="2026-08-20T11:00:00+00:00">13:00</time>
      </div>
    </div>
  </div>

  <!-- Пост без текста (только картинка/стикер) -->
  <div class="tgme_widget_message_wrap js-widget_message_wrap">
    <div class="tgme_widget_message js-widget_message" data-post="HugsFund/104">
      <div class="tgme_widget_message_bubble"></div>
      <div class="tgme_widget_message_footer">
        <time class="time" datetime="2026-08-20T10:00:00+00:00">12:00</time>
      </div>
    </div>
  </div>
</div>
<link rel="prev" href="/s/HugsFund?before=101" />
"""


def test_parse_page_posts():
    posts = parse_page_posts(SAMPLE_HTML)
    # Из 4 элементов 1 без текста -> должно быть 3 поста
    assert len(posts) == 3

    p1 = posts[0]
    assert p1.post_id == "HugsFund/101"
    assert p1.url == "https://t.me/HugsFund/101"
    assert p1.published_at == datetime(2026, 8, 20, 14, 0, 0, tzinfo=timezone.utc)
    assert "Мінфін США" in p1.text
    assert "5.216%" in p1.text
    assert "https://www.bloomberg.com/news/articles/sample" in p1.links
    assert not p1.is_promo
    # Проверка очистки подвала канала
    assert "LifeHUGS" not in p1.clean_text
    assert "Мінфін США" in p1.clean_text

    p2 = posts[1]
    assert p2.post_id == "HugsFund/102"
    # Должен взять правильное время публикации, а не длительность видео (0:45)
    assert p2.published_at == datetime(2026, 8, 20, 12, 30, 0, tzinfo=timezone.utc)
    assert "Anthropic" in p2.text

    p3 = posts[2]
    assert p3.post_id == "HugsFund/103"
    assert p3.is_promo is True


def test_get_prev_page_before_id():
    before_id = get_prev_page_before_id(SAMPLE_HTML)
    assert before_id == 101

    html_no_prev = "<div>no links</div>"
    assert get_prev_page_before_id(html_no_prev) is None


def test_is_promo_post_links():
    assert is_promo_post("Обычный текст", ["https://forms.gle/abc"]) is True
    assert is_promo_post("Обычный текст", ["https://docs.google.com/forms/d/e/123/viewform"]) is True
    assert is_promo_post("Обычный текст", ["https://lu.ma/event-123"]) is True
    assert is_promo_post("Обычный текст", ["https://zoom.us/webinar/register/123"]) is True
    assert is_promo_post("Обычный текст", ["https://bloomberg.com/news/123"]) is False


def test_is_promo_post_text():
    assert is_promo_post("Зареєструватися на вебінар можна тут", []) is True
    assert is_promo_post("Спеціальна ціна та знижка на курс з аналітики", []) is True
    assert is_promo_post("Приєднуйтесь до закритого клубу інвесторів", []) is True
    assert is_promo_post("Купити підписку на аналітику зі знижкою", []) is True
    assert is_promo_post("Реєстрація на інтенсив відкрита", []) is True
    assert is_promo_post("ФРС США зберегла ставку на рівні 5.25-5.50% [Reuters]", []) is False


def test_filter_posts():
    now = datetime(2026, 8, 20, 18, 0, 0, tzinfo=timezone.utc)
    p_fresh = HugsPost(
        post_id="HugsFund/1",
        url="https://t.me/HugsFund/1",
        published_at=now - timedelta(hours=5),
        text="Свежая новость о рынке акций",
    )
    p_old = HugsPost(
        post_id="HugsFund/2",
        url="https://t.me/HugsFund/2",
        published_at=now - timedelta(hours=35),
        text="Старая новость 35 часов назад",
    )
    p_promo = HugsPost(
        post_id="HugsFund/3",
        url="https://t.me/HugsFund/3",
        published_at=now - timedelta(hours=2),
        text="Реєстрація на новий курс з інвестицій",
        is_promo=True,
    )
    p_empty = HugsPost(
        post_id="HugsFund/4",
        url="https://t.me/HugsFund/4",
        published_at=now - timedelta(hours=1),
        text="Сайт | LifeHUGS | AgentHUGS",  # После clean_text станет пустым
    )

    filtered = filter_posts([p_fresh, p_old, p_promo, p_empty], hours=30, now=now)
    assert len(filtered) == 1
    assert filtered[0].post_id == "HugsFund/1"


def test_fetch_channel_posts_pagination():
    mock_client = MagicMock()
    now = datetime.now(timezone.utc)
    t1 = (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    t2 = (now - timedelta(hours=35)).strftime("%Y-%m-%dT%H:%M:%S+00:00")

    # Страница 1: свежие посты + ссылка на before=50
    p1_html = f"""
    <div class="tgme_widget_message_wrap">
      <div class="tgme_widget_message" data-post="HugsFund/51">
        <div class="tgme_widget_message_text">Новость 51</div>
        <div class="tgme_widget_message_footer">
          <time class="time" datetime="{t1}"></time>
        </div>
      </div>
    </div>
    <link rel="prev" href="/s/HugsFund?before=50" />
    """

    # Страница 2: старые посты за пределами 30 часов
    p2_html = f"""
    <div class="tgme_widget_message_wrap">
      <div class="tgme_widget_message" data-post="HugsFund/49">
        <div class="tgme_widget_message_text">Новость 49</div>
        <div class="tgme_widget_message_footer">
          <time class="time" datetime="{t2}"></time>
        </div>
      </div>
    </div>
    """

    resp1 = MagicMock()
    resp1.status_code = 200
    resp1.text = p1_html

    resp2 = MagicMock()
    resp2.status_code = 200
    resp2.text = p2_html

    mock_client.get.side_effect = [resp1, resp2]

    posts = fetch_channel_posts(channel="HugsFund", hours=30, max_pages=3, client=mock_client)
    assert len(posts) == 2
    assert posts[0].post_id == "HugsFund/49"
    assert posts[1].post_id == "HugsFund/51"


def test_format_posts_for_prompt():
    p = HugsPost(
        post_id="HugsFund/999",
        url="https://t.me/HugsFund/999",
        published_at=datetime(2026, 8, 20, 10, 0, 0, tzinfo=timezone.utc),
        text="S&P 500 вырос на 1.2% на фоне отчетов [WSJ]\nСайт | LifeHUGS",
        links=["https://wsj.com/sample"],
    )
    formatted = format_posts_for_prompt([p])
    assert "POST 1 (ID: HugsFund/999" in formatted
    assert "Links: https://wsj.com/sample" in formatted
    assert "S&P 500 вырос на 1.2%" in formatted
    assert "LifeHUGS" not in formatted  # clean_text


def test_build_final_message():
    msg = build_final_message("Briefing analysis text", posts_count=5, hours=30)
    assert "📊 <b>HUGS FUND BRIEFING |" in msg
    assert "Filtered top stories from 5 posts (30h window)" in msg
    assert "Briefing analysis text" in msg


@patch("src.brain._call")
def test_run_llm_analysis(mock_call):
    mock_call.return_value = "• Treasury buybacks [Bloomberg]\n\n<b>DRAFT 1:</b> Digest text"
    p = HugsPost(
        post_id="HugsFund/1",
        url="https://t.me/HugsFund/1",
        published_at=datetime(2026, 8, 20, 12, 0, 0, tzinfo=timezone.utc),
        text="Inflation in eurozone 2.5%",
    )
    result = run_llm_analysis([p])
    assert "Treasury buybacks" in result
    assert "DRAFT 1" in result
    assert mock_call.called


@patch("src.hugs_workflow.fetch_channel_posts")
@patch("src.hugs_workflow.brain._call")
@patch("src.deliver.send")
def test_run_workflow_dry_run(mock_send, mock_brain, mock_fetch):
    now = datetime.now(timezone.utc)
    mock_fetch.return_value = [
        HugsPost(
            post_id="HugsFund/10",
            url="https://t.me/HugsFund/10",
            published_at=now - timedelta(hours=3),
            text="Equities rose [Bloomberg]",
        )
    ]
    mock_brain.return_value = "• Equities rose on tech earnings [Bloomberg]"

    out = run_workflow(hours=30, dry_run=True, send_telegram=False)
    assert out is not None
    assert "HUGS FUND BRIEFING" in out
    assert "Equities rose" in out
    # В dry_run отправка в Telegram не вызывается
    assert not mock_send.called


@patch("src.hugs_workflow.fetch_channel_posts")
@patch("src.hugs_workflow.brain._call")
@patch("src.deliver.send")
def test_run_workflow_send(mock_send, mock_brain, mock_fetch):
    now = datetime.now(timezone.utc)
    mock_fetch.return_value = [
        HugsPost(
            post_id="HugsFund/20",
            url="https://t.me/HugsFund/20",
            published_at=now - timedelta(hours=2),
            text="Brent crude prices dropped to $78 [Reuters]",
        )
    ]
    mock_brain.return_value = "• Brent crude at $78 [Reuters]"

    out = run_workflow(hours=30, dry_run=False, send_telegram=True)
    assert out is not None
    assert mock_send.called


def test_humanize_hugs_briefing(monkeypatch):
    from src.hugs_workflow import humanize_hugs_briefing

    humanize_calls = []

    def fake_edit(draft, draft_type="single", context_summary=""):
        humanize_calls.append((draft, draft_type))
        return f"HUMANIZED_{draft_type.upper()}: {draft}"

    monkeypatch.setattr("src.brain.edit_and_humanize_draft", fake_edit)

    sample_briefing = (
        "📌 <b>KEY HIGHLIGHTS</b>\n\n"
        "• Story 1 [Bloomberg]\n\n"
        "───────────────\n\n"
        "📝 <b>DRAFT 1 — DIGEST</b> (110-130 words)\n\n"
        "Raw digest body text here.\n\n"
        "───────────────\n\n"
        "💡 <b>DRAFT 2 — SINGLE TOPIC</b> (100-120 words)\n\n"
        "Raw single topic body text here.\n"
    )

    result = humanize_hugs_briefing(sample_briefing)
    assert len(humanize_calls) == 2
    assert humanize_calls[0] == ("Raw digest body text here.", "digest")
    assert humanize_calls[1] == ("Raw single topic body text here.", "single")
    assert "HUMANIZED_DIGEST: Raw digest body text here." in result
    assert "HUMANIZED_SINGLE: Raw single topic body text here." in result


def test_prune_digest_bullets_normalizes_four_to_three():
    four_bullet_draft = (
        "Persistent energy inflation is breaking rate-cut bets:\n\n"
        "• <b>1. Fuel reserve drain:</b> SPR fell to historic lows under 350M barrels.\n"
        "• <b>2. Sovereign debt surge:</b> Deficit widened to $1.8T while yields hit 4.8%.\n"
        "• <b>3. Corporate margin squeeze:</b> Refinancing costs rose by 150 bps.\n"
        "• <b>4. AI hardware commitments:</b> Cloud capex jumped to $52B annually.\n\n"
        "Higher discount rates will force equity multiple compression across the board."
    )
    pruned = brain.prune_digest_bullets(four_bullet_draft, max_bullets=3)

    assert "1. Fuel reserve drain" in pruned
    assert "2. Sovereign debt surge" in pruned
    assert "3. Corporate margin squeeze" in pruned
    assert "4. AI hardware commitments" not in pruned
    assert "$52B" not in pruned
    assert "Higher discount rates will force equity multiple compression across the board." in pruned
    assert "Persistent energy inflation is breaking rate-cut bets:" in pruned

    # Проверка, что 2-3 буллета не затрагиваются
    two_bullet_draft = (
        "Hook line:\n\n"
        "• <b>1. One:</b> $10B.\n"
        "• <b>2. Two:</b> $20B.\n\n"
        "Closing line."
    )
    assert brain.prune_digest_bullets(two_bullet_draft, max_bullets=3) == two_bullet_draft


def test_humanize_hugs_briefing_prunes_four_bullets_before_editor(monkeypatch):
    from src.hugs_workflow import humanize_hugs_briefing

    passed_drafts = []

    def fake_edit(draft, draft_type="single", context_summary=""):
        passed_drafts.append((draft, draft_type))
        return f"EDITED: {draft}"

    monkeypatch.setattr("src.brain.edit_and_humanize_draft", fake_edit)

    sample_briefing = (
        "📌 <b>KEY HIGHLIGHTS</b>\n\n"
        "• Story 1 [Bloomberg]\n\n"
        "───────────────\n\n"
        "📝 <b>DRAFT 1 — DIGEST</b> (110-130 words)\n\n"
        "Persistent energy inflation is breaking rate-cut bets:\n\n"
        "• <b>1. Topic one:</b> $10B.\n"
        "• <b>2. Topic two:</b> $20B.\n"
        "• <b>3. Topic three:</b> $30B.\n"
        "• <b>4. Topic four:</b> $40B.\n\n"
        "Terminal conclusion.\n\n"
        "───────────────\n\n"
        "💡 <b>DRAFT 2 — SINGLE TOPIC</b> (100-120 words)\n\n"
        "Single topic text.\n"
    )

    result = humanize_hugs_briefing(sample_briefing)
    assert len(passed_drafts) == 2
    d1_text, d1_type = passed_drafts[0]
    assert d1_type == "digest"
    assert "Topic one" in d1_text
    assert "Topic two" in d1_text
    assert "Topic three" in d1_text
    assert "Topic four" not in d1_text
    assert "$40B" not in d1_text
    assert "Terminal conclusion." in d1_text





# ---------------------------------------------------------------- verification in hugs workflow

def test_hugs_workflow_applies_verifier_footer(monkeypatch):
    from src.hugs_workflow import humanize_hugs_briefing, HugsPost

    post = HugsPost(
        post_id="HugsFund/50",
        url="https://t.me/HugsFund/50",
        published_at=datetime(2026, 8, 20, 12, 0, 0, tzinfo=timezone.utc),
        text="US sovereign debt rose by 1.8 trillion while yields widened 25 bps.",
    )

    sample_briefing = (
        "📌 <b>KEY HIGHLIGHTS</b>\n\n"
        "• Story 1 [Bloomberg]\n\n"
        "───────────────\n\n"
        "📝 <b>DRAFT 1 — DIGEST</b> (110-130 words)\n\n"
        "US sovereign debt rose by 1.8 trillion while yields widened 25 bps.\n\n"
        "───────────────\n\n"
        "💡 <b>DRAFT 2 — SINGLE TOPIC</b> (100-120 words)\n\n"
        "Yields widened 25 bps following sovereign debt expansion of 1.8 trillion.\n"
    )

    # edit_and_humanize_draft возвращает переданный черновик
    monkeypatch.setattr("src.brain.edit_and_humanize_draft", lambda d, draft_type="single", context_summary="": d)

    result = humanize_hugs_briefing(sample_briefing, posts=[post])
    assert "DRAFT 1 — DIGEST" in result
    assert "DRAFT 2 — SINGLE TOPIC" in result
    assert "цифры 2/2 ✅" in result


def test_verify_hugs_draft_section_counts_key_highlights_and_all_posts_in_numerator(monkeypatch):
    from src.hugs_workflow import humanize_hugs_briefing, verify_hugs_draft_section

    post1 = HugsPost(
        post_id="HugsFund/201",
        url="https://t.me/HugsFund/201",
        published_at=datetime(2026, 11, 13, 10, 0, 0, tzinfo=timezone.utc),
        text="CoreWeave Q3 revenue reached $1.25 billion while gross debt rose to 17.8 billion.",
    )
    post2 = HugsPost(
        post_id="HugsFund/202",
        url="https://t.me/HugsFund/202",
        published_at=datetime(2026, 11, 13, 11, 0, 0, tzinfo=timezone.utc),
        text="Corporate high-yield spreads remain at 13% while leasing borrowing grew 15%.",
    )

    key_highlights = (
        "📌 <b>KEY HIGHLIGHTS</b>\n\n"
        "• <b>CoreWeave funding gap</b> — Revenue hit 1.25 billion against 17.8 billion debt, "
        "while spreads sit at 13% and leasing costs jumped 15%. [FT]"
    )

    draft_body = (
        "CoreWeave posted 1.25 billion in revenue against 17.8 billion in obligations, "
        "while credit costs sit at 13% and borrowing climbed 15%."
    )

    # 1. Прямой вызов с key_highlights (без постов) -> 4/4 ✅
    footer_kh = verify_hugs_draft_section(draft_body, posts=[], key_highlights=key_highlights)
    assert footer_kh == "POST · цифры 4/4 ✅"

    # 2. Прямой вызов по нескольким постам (числа из post2 тоже в числителе) -> 4/4 ✅
    footer_posts = verify_hugs_draft_section(draft_body, posts=[post1, post2], key_highlights="")
    assert footer_posts == "POST · цифры 4/4 ✅"

    # 3. Полный цикл humanize_hugs_briefing склеивает KEY HIGHLIGHTS + все посты
    sample_briefing = (
        f"{key_highlights}\n\n"
        "───────────────\n\n"
        "📝 <b>DRAFT 1 — DIGEST</b> (110-130 words)\n\n"
        f"{draft_body}\n\n"
        "───────────────\n\n"
        "💡 <b>DRAFT 2 — SINGLE TOPIC</b> (100-120 words)\n\n"
        f"{draft_body}\n"
    )
    monkeypatch.setattr("src.brain.edit_and_humanize_draft", lambda d, draft_type="single", context_summary="": d)
    result = humanize_hugs_briefing(sample_briefing, posts=[post1, post2])
    assert result.count("POST · цифры 4/4 ✅") == 2


@patch("src.brain._call")
def test_hugs_7d_anti_duplicate_draft2(mock_call, tmp_path):
    from src.hugs_workflow import get_recent_draft2_entities, run_llm_analysis

    history_file = tmp_path / "single_topic_history.json"
    t0 = datetime(2026, 11, 10, 6, 0, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 11, 13, 6, 0, 0, tzinfo=timezone.utc)   # +72h (3 дня, внутри 7-дневного окна)
    t2 = datetime(2026, 11, 18, 7, 0, 0, tzinfo=timezone.utc)   # +8 дней (старше 7 дней)

    post_cw = HugsPost(
        post_id="HugsFund/301",
        url="https://t.me/HugsFund/301",
        published_at=t0,
        text="CoreWeave expanded cloud backlog to $55B against $17.8B debt.",
    )
    post_nvda = HugsPost(
        post_id="HugsFund/302",
        url="https://t.me/HugsFund/302",
        published_at=t1,
        text="Nvidia supplier financing terms tightened in Q4.",
    )

    mock_call.return_value = (
        "📌 <b>KEY HIGHLIGHTS</b>\n\n"
        "• <b>CoreWeave backlog</b> — Backlog at $55B. [Bloomberg]\n\n"
        "───────────────\n\n"
        "📝 <b>DRAFT 1 — DIGEST</b> (110-130 words)\n\n"
        "Digest body.\n\n"
        "───────────────\n\n"
        "💡 <b>DRAFT 2 — SINGLE TOPIC</b> (100-120 words)\n\n"
        "CoreWeave carries $17.8B debt against $55B in cloud commitments.\n"
    )

    # День 1: сохраняет CoreWeave в 7-дневный реестр DRAFT 2
    run_llm_analysis([post_cw], history_path=history_file, now=t0)
    assert "CoreWeave" in get_recent_draft2_entities(hours=168, now=t1, path=history_file)

    # День 4 (+72h): CoreWeave всё ещё под баном в 7-дневном окне
    mock_call.return_value = (
        "📌 <b>KEY HIGHLIGHTS</b>\n\n"
        "• <b>Nvidia supplier terms</b> — Tighter credit. [Reuters]\n\n"
        "───────────────\n\n"
        "📝 <b>DRAFT 1 — DIGEST</b> (110-130 words)\n\n"
        "Digest body.\n\n"
        "───────────────\n\n"
        "💡 <b>DRAFT 2 — SINGLE TOPIC</b> (100-120 words)\n\n"
        "Nvidia tightened supplier payment terms by 15 days.\n"
    )
    run_llm_analysis([post_cw, post_nvda], history_path=history_file, now=t1)
    second_prompt = mock_call.call_args_list[-1][0][0]
    assert "7-DAY ANTI-DUPLICATE BAN FOR DRAFT 2" in second_prompt
    assert "CoreWeave" in second_prompt
    assert "UNCONDITIONAL 7-DAY BAN" in second_prompt
    assert "NO exceptions" in second_prompt
    assert "second most significant topic of the day" in second_prompt

    # День 9 (+8 дней): старая запись про CoreWeave истекла за пределами 7 дней
    recent_after_8d = get_recent_draft2_entities(hours=168, now=t2, path=history_file)
    assert "CoreWeave" not in recent_after_8d


def test_hugs_editor_failed_logs_single_line_reason(monkeypatch, caplog):
    import logging
    from src.hugs_workflow import humanize_hugs_briefing

    sample_briefing = (
        "📌 <b>KEY HIGHLIGHTS</b>\n\n"
        "• Story 1 [Bloomberg]\n\n"
        "───────────────\n\n"
        "📝 <b>DRAFT 1 — DIGEST</b> (110-130 words)\n\n"
        "Raw digest body text.\n\n"
        "───────────────\n\n"
        "💡 <b>DRAFT 2 — SINGLE TOPIC</b> (100-120 words)\n\n"
        "Raw single topic body text.\n"
    )

    def _fail_503(*a, **kw):
        raise RuntimeError("Gemini недоступен.\nПоследнее: HTTP 503")

    monkeypatch.setattr(brain, "call_gemini_api", _fail_503)
    monkeypatch.setattr(brain, "inspect_and_collect_flagged_phrases", lambda *a, **kw: None)

    with caplog.at_level(logging.WARNING):
        out = humanize_hugs_briefing(sample_briefing)

    assert out.count("[RAW DRAFT: EDITOR FAILED]") == 2
    d1_logs = [r.getMessage() for r in caplog.records if "Hugs DRAFT 1 EDITOR FAILED" in r.getMessage()]
    d2_logs = [r.getMessage() for r in caplog.records if "Hugs DRAFT 2 EDITOR FAILED" in r.getMessage()]
    assert len(d1_logs) == 1 and "\n" not in d1_logs[0] and "HTTP 503" in d1_logs[0]
    assert len(d2_logs) == 1 and "\n" not in d2_logs[0] and "HTTP 503" in d2_logs[0]


def test_humanize_hugs_briefing_appends_nonblocking_style_flags(monkeypatch):
    from src.hugs_workflow import humanize_hugs_briefing

    post = HugsPost(
        post_id="HugsFund/401",
        url="https://t.me/HugsFund/401",
        published_at=datetime(2026, 11, 15, 10, 0, 0, tzinfo=timezone.utc),
        text="CoreWeave yields rose from 20% to 22% after $10 billion debt issuance.",
    )

    key_highlights = (
        "📌 <b>KEY HIGHLIGHTS</b>\n\n"
        "• <b>CoreWeave credit repricing</b> — Borrowing costs jumped to 20–22% on <b>$10 billion</b> debt. [FT]"
    )

    dirty_d1 = "Most investors assume credit stays cheap — yields inevitably climbed 20–22% on $10 billion debt."
    clean_d2 = "CoreWeave issued $10 billion in debt at yields of 20 to 22%."

    sample_briefing = (
        f"{key_highlights}\n\n"
        "───────────────\n\n"
        "📝 <b>DRAFT 1 — DIGEST</b> (110-130 words)\n\n"
        f"{dirty_d1}\n\n"
        "───────────────\n\n"
        "💡 <b>DRAFT 2 — SINGLE TOPIC</b> (100-120 words)\n\n"
        f"{clean_d2}\n"
    )

    monkeypatch.setattr("src.brain.edit_and_humanize_draft", lambda d, draft_type="single", context_summary="": d)
    monkeypatch.setattr("src.brain.inspect_and_collect_flagged_phrases", lambda *a, **kw: None)

    result = humanize_hugs_briefing(sample_briefing, posts=[post])
    d1_part, d2_part = result.split("DRAFT 2 — SINGLE TOPIC")
    assert "⚠️ STYLE FLAGS:" in d1_part
    assert "most investors assume" in d1_part
    assert "inevitably" in d1_part
    assert "dash/range formatting" in d1_part
    assert "POST · цифры 3/3 ✅" in d1_part

    assert "⚠️ STYLE FLAGS:" not in d2_part
    assert "POST · цифры 3/3 ✅" in d2_part


def test_hugs_editor_empty_response_adds_badge_and_logs(monkeypatch, caplog):
    import logging
    from src.hugs_workflow import humanize_hugs_briefing

    sample_briefing = (
        "📌 <b>KEY HIGHLIGHTS</b>\n\n"
        "• Story 1 [Bloomberg]\n\n"
        "───────────────\n\n"
        "📝 <b>DRAFT 1 — DIGEST</b> (110-130 words)\n\n"
        "Raw digest body text.\n\n"
        "───────────────\n\n"
        "💡 <b>DRAFT 2 — SINGLE TOPIC</b> (100-120 words)\n\n"
        "Raw single topic body text.\n"
    )

    monkeypatch.setattr(brain, "edit_and_humanize_draft", lambda *a, **kw: "")
    monkeypatch.setattr(brain, "last_editor_error", lambda: None)
    monkeypatch.setattr(brain, "inspect_and_collect_flagged_phrases", lambda *a, **kw: None)

    with caplog.at_level(logging.WARNING):
        out = humanize_hugs_briefing(sample_briefing)

    assert out.count(brain.FALLBACK_BADGE) == 2
    assert "Raw digest body text." in out
    assert "Raw single topic body text." in out
    assert "Hugs DRAFT 1 EDITOR FAILED: пустой ответ модели редактора" in caplog.text
    assert "Hugs DRAFT 2 EDITOR FAILED: пустой ответ модели редактора" in caplog.text
