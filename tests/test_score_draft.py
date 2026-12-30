from __future__ import annotations

import pytest

from src import score_draft


def test_banned_words_detects_cliches():
    text = "The plumbing of these structured products ensures that the house always wins."
    low = text.lower()
    ok, detail = score_draft.check_banned_words(text, low)
    assert not ok
    assert "plumbing" in detail
    assert "the house always wins" in detail


def test_banned_words_passes_institutional_text():
    text = "Hyperscalers face severe balance-sheet concentration risk and contractual fixed-charge burdens."
    low = text.lower()
    ok, detail = score_draft.check_banned_words(text, low)
    assert ok
    assert detail == "нет"


def test_banned_openers_detects_bad_hooks():
    bad_hooks = [
        "What caught my eye this week was Poland's debt print.",
        "A few developments caught my eye during the morning session.",
        "These two numbers sit oddly next to each other in Eurostat.",
        "Many investors assume that state dividend payouts are guaranteed.",
        "Most retail investors think tech giants hold standard insurance.",
        "Everyone is watching AI chips, but the real issue is power.",
        "In today's volatile market, liquidity is drying up.",
        "It is no secret that European banks are hoarding cash.",
    ]
    for hook in bad_hooks:
        ok, detail = score_draft.check_banned_openers(hook, hook.lower())
        assert not ok, f"Expected '{hook}' to fail opener check"
        assert "запрещённый зачин" in detail


def test_banned_openers_passes_pure_data_hook():
    good_hook = "Poland’s credit-to-deposit ratio sits at 57.7% against an EU-27 median of 106.1%."
    ok, detail = score_draft.check_banned_openers(good_hook, good_hook.lower())
    assert ok
    assert detail == "нет"


def test_no_closing_question():
    bad_ending = "With spreads tightening, will private credit funds absorb this duration risk?"
    ok, detail = score_draft.check_no_closing_question(bad_ending, bad_ending.lower())
    assert not ok
    assert "заканчивается вопросом" in detail

    good_ending = "Ignoring footnote commitments misprices the true enterprise cost of capital."
    ok, detail = score_draft.check_no_closing_question(good_ending, good_ending.lower())
    assert ok
    assert detail == "ок"


def test_role_phrases_detects_amateur_framing():
    bad_texts = [
        "As a student following banking, this transaction looks unusual.",
        "As someone analyzing asset management, this divergence matters.",
        "It makes you wonder how long this yield curve inversion holds.",
        "Time will tell if these commitments hit equity multiples.",
    ]
    for text in bad_texts:
        ok, detail = score_draft.check_role_phrases(text, text.lower())
        assert not ok, f"Expected '{text}' to fail role phrases check"


def test_banned_words_detects_institutional_throat_clearing():
    text = "Bottleneck is emerging as a structural shift consequently far exceeding capacity."
    low = text.lower()
    ok, detail = score_draft.check_banned_words(text, low)
    assert not ok
    assert "is emerging as" in detail
    assert "structural shift" in detail
    assert "consequently" in detail
    assert "far exceeding" in detail


def test_full_institutional_draft_passes_local_checks():
    draft = (
        "Hyperscale tech balance sheets are masking a strategic move from debt capital to off-balance-sheet operating leverage.\n\n"
        "Alphabet, Amazon, Meta, and Microsoft currently hold over $2.4 trillion in total contractual commitments. "
        "Because these obligations take the form of long-term power purchase agreements, colocation capacity contracts, and land reservations, "
        "they bypass headline balance-sheet debt metrics.\n\n"
        "Yet economically, they carry the exact same credit risk as senior secured debt: "
        "they are non-cancellable, multi-decade cash outflow mandates that subordinate equity holders through senior fixed-charge burdens.\n\n"
        "When hyperscalers commit trillions off-balance-sheet to secure power, they trade operational flexibility for capacity certainty. "
        "Ignoring footnote commitments misprices the true enterprise cost of capital."
    )
    results, passed = score_draft.run_local_checks(draft)
    assert passed, f"Checks failed: {[(name, detail) for name, ok, detail in results if not ok]}"


def test_word_count_gate_single_and_digest():
    # Single topic (95-135 words)
    words_90 = "word " * 89 + "$100."
    ok, _ = score_draft.check_length(words_90, words_90.lower(), shape="single")
    assert not ok

    words_95 = "word " * 94 + "$100."
    ok, _ = score_draft.check_length(words_95, words_95.lower(), shape="single")
    assert ok

    words_105 = "word " * 104 + "$100."
    ok, _ = score_draft.check_length(words_105, words_105.lower(), shape="single")
    assert ok

    words_135 = "word " * 134 + "$100."
    ok, _ = score_draft.check_length(words_135, words_135.lower(), shape="single")
    assert ok

    words_140 = "word " * 139 + "$100."
    ok, _ = score_draft.check_length(words_140, words_140.lower(), shape="single")
    assert not ok

    # Digest (105-140 words)
    prefix_d = "Header:\n• 1. Item one: "
    mid_d = "\n• 2. Item two: "
    end_d = " $100."
    fixed_count = len((prefix_d + mid_d + end_d).split())

    digest_100 = prefix_d + " ".join(["word"] * (100 - fixed_count)) + mid_d + end_d
    assert len(digest_100.split()) == 100
    ok, _ = score_draft.check_length(digest_100, digest_100.lower(), shape="digest")
    assert not ok

    digest_105 = prefix_d + " ".join(["word"] * (105 - fixed_count)) + mid_d + end_d
    assert len(digest_105.split()) == 105
    ok, _ = score_draft.check_length(digest_105, digest_105.lower(), shape="digest")
    assert ok

    digest_115 = prefix_d + " ".join(["word"] * (115 - fixed_count)) + mid_d + end_d
    assert len(digest_115.split()) == 115
    ok, _ = score_draft.check_length(digest_115, digest_115.lower(), shape="digest")
    assert ok

    digest_140 = prefix_d + " ".join(["word"] * (140 - fixed_count)) + mid_d + end_d
    assert len(digest_140.split()) == 140
    ok, _ = score_draft.check_length(digest_140, digest_140.lower(), shape="digest")
    assert ok

    digest_145 = prefix_d + " ".join(["word"] * (145 - fixed_count)) + mid_d + end_d
    assert len(digest_145.split()) == 145
    ok, _ = score_draft.check_length(digest_145, digest_145.lower(), shape="digest")
    assert not ok


def test_truncation_gate():
    ok_dot = "The sovereign debt servicing cost climbed across a $40T debt load."
    ok, _ = score_draft.check_truncation(ok_dot, ok_dot.lower())
    assert ok

    ok_excl = "The sovereign debt servicing cost climbed across a $40T debt load!"
    ok, _ = score_draft.check_truncation(ok_excl, ok_excl.lower())
    assert ok

    fail_truncated = "The sovereign debt servicing cost climbed across a $40T debt load"
    ok, detail = score_draft.check_truncation(fail_truncated, fail_truncated.lower())
    assert not ok
    assert "закрывающей пунктуацией" in detail

    fail_comma = "The sovereign debt servicing cost climbed across a $40T debt load,"
    ok, _ = score_draft.check_truncation(fail_comma, fail_comma.lower())
    assert not ok


def test_digest_bullets_gate():
    digest_2 = "Macro thesis line:\n• 1. Defense capex: $10B deployed.\n• 2. Margin squeeze: spreads hit 2.5%."
    ok, _ = score_draft.check_digest_bullets(digest_2, digest_2.lower(), shape="digest")
    assert ok

    digest_3 = "Macro thesis line:\n• 1. Defense capex: $10B.\n• 2. Margin squeeze: 2.5%.\n• 3. Reserve drain: $5B."
    ok, _ = score_draft.check_digest_bullets(digest_3, digest_3.lower(), shape="digest")
    assert ok

    digest_4 = "Macro thesis line:\n• 1. One: $1B.\n• 2. Two: $2B.\n• 3. Three: $3B.\n• 4. Four: $4B."
    ok, detail = score_draft.check_digest_bullets(digest_4, digest_4.lower(), shape="digest")
    assert not ok
    assert "4 буллетов" in detail

    digest_1 = "Macro thesis line:\n• 1. Only one item: $1B."
    ok, _ = score_draft.check_digest_bullets(digest_1, digest_1.lower(), shape="digest")
    assert not ok


def test_anti_leak_gate():
    leaked_1 = "AI data centers are running into an insurance wall. Capital expenditure reached $50B."
    ok, detail = score_draft.check_anti_leak(leaked_1, leaked_1.lower())
    assert not ok
    assert "утечка из промпта" in detail

    leaked_2 = "Persistent energy inflation and heavy debt issuance are breaking the market's rate-cut bets: yields hit 4.8%."
    ok, detail = score_draft.check_anti_leak(leaked_2, leaked_2.lower())
    assert not ok
    assert "утечка из промпта" in detail

    fresh = "Convective storm clusters in northern Texas are capping insurance syndication for $50B compute hubs."
    ok, _ = score_draft.check_anti_leak(fresh, fresh.lower())
    assert ok


def test_expanded_banned_words():
    bad_samples = [
        ("The price: 50 million PLN.", "the price:"),
        ("This pushes borrowing costs higher across 10-year bonds.", "this pushes borrowing costs higher"),
        ("Supply chains remain tight for 5nm packaging.", "supply chains remain tight"),
        ("The problem is refinancing at 6% yields.", "the problem is"),
        ("The central bank is stepping in with $6B buybacks.", "the central bank is stepping in"),
        ("Hedge funds snapped up the debt at parity.", "snapped up the debt"),
        ("Taxpayers pay the bill for sovereign liabilities.", "pay the bill"),
        ("Expensive imports drove the current account deficit to $3B.", "expensive imports"),
        ("The fuel tax reduced operating cash flows by 4%.", "the fuel tax"),
        ("The bank squeeze tightened net interest margins to 2.1%.", "the bank squeeze"),
        ("When yields spike, corporate margins shrink rapidly.", "corporate margins shrink"),
        ("Expect de-rating if growth slows to 1%.", "expect de-rating if growth slows"),
        ("If margins drop, earnings get crushed in Q4.", "earnings get crushed"),
    ]
    for text, target in bad_samples:
        ok, detail = score_draft.check_banned_words(text, text.lower())
        assert not ok, f"Expected '{text}' to fail banned words on '{target}'"
        assert target in detail


def test_word_counter_leakage():
    # 3+ parenthetical counters between words -> FAIL
    bad_text = "The government is capping (75) daily (76) fuel (77) prices (78) at retail stations."
    ok, detail = score_draft.check_word_counter_leak(bad_text, bad_text.lower())
    assert not ok
    assert "Word Counter Leakage" in detail

    # Check full run_local_checks rejects it
    results, all_ok = score_draft.run_local_checks(bad_text)
    assert not all_ok
    leak_check = next(r for r in results if "Word Counter Leakage" in r[0])
    assert leak_check[1] is False
    assert "Word Counter Leakage" in leak_check[2]

    # Clean text without numbering -> PASS
    good_text = "The government is capping daily fuel prices at retail stations to stabilize consumer inflation."
    ok_good, detail_good = score_draft.check_word_counter_leak(good_text, good_text.lower())
    assert ok_good
    assert detail_good == "ок"

    # Normal text with 1 or 2 parenthetical numbers -> PASS
    normal_text = "Section (1) specifies that the fund (2) cannot invest in distressed debt."
    ok_normal, _ = score_draft.check_word_counter_leak(normal_text, normal_text.lower())
    assert ok_normal


def test_check_truncation_additional_rules():
    # Valid endings
    assert score_draft.check_truncation("Text ending with dot.", "text ending with dot.")[0] is True
    assert score_draft.check_truncation("Text ending with exclamation!", "text ending with exclamation!")[0] is True
    assert score_draft.check_truncation('Text ending with quote."', 'text ending with quote."')[0] is True
    assert score_draft.check_truncation('Text ending with question mark?', 'text ending with question mark?')[0] is True

    # Invalid endings (FAIL)
    fail_no_punct = score_draft.check_truncation("Text ending abruptly without punctuation", "text ending abruptly without punctuation")
    assert fail_no_punct[0] is False
    assert "закрывающей пунктуацией" in fail_no_punct[1]

    fail_comma = score_draft.check_truncation("Text ending with a comma,", "text ending with a comma,")
    assert fail_comma[0] is False

    fail_colon = score_draft.check_truncation("Text ending with a colon:", "text ending with a colon:")
    assert fail_colon[0] is False


def test_anti_template_bleed_new_cases():
    bleed_1 = "Hyperscale tech is running into an insurance wall as syndicates pull capacity."
    ok, detail = score_draft.check_anti_template_bleed(bleed_1, bleed_1.lower())
    assert not ok
    assert "template bleed" in detail

    bleed_2 = "Persistent energy inflation and heavy debt issuance are breaking the market's rate-cut bets across G10."
    ok, detail = score_draft.check_anti_template_bleed(bleed_2, bleed_2.lower())
    assert not ok
    assert "template bleed" in detail

    clean_text = "European defense contractors are locking in multi-year procurement backlogs."
    ok, detail = score_draft.check_anti_template_bleed(clean_text, clean_text.lower())
    assert ok
    assert detail == "нет"


def test_new_banned_words_local_checker():
    new_banned = [
        ("The math is simple: expenses exceed revenues.", "the math is simple"),
        ("Fuel security is tight across Central Europe.", "fuel security is tight"),
        ("Liquidity is drying up in secondary corporate credit.", "liquidity is drying up"),
        ("Expect de-rating if growth slows below 2%.", "expect de-rating if growth slows"),
        ("If margins contract, earnings get crushed in H2.", "earnings get crushed"),
    ]
    for text, target in new_banned:
        ok, detail = score_draft.check_banned_words(text, text.lower())
        assert not ok, f"Expected '{text}' to fail banned words on '{target}'"
        assert target in detail




def test_multiparagraph_draft_with_blank_lines_passes_length_and_local_checks():
    # Two/three-part structure with \n\n blank lines separating paragraphs
    post = (
        "Broadcom isn't just selling AI chips to Anthropic. It’s lending them the money to buy them.\n\n"
        "Broadcom opened a $42 billion credit line to cover a third of Anthropic’s $125 billion TPU order. "
        "The mechanic is simple: Broadcom books massive silicon sales today, but takes all the customer credit risk directly onto its own balance sheet. "
        "If enterprise software monetization stalls, that loan doesn't vanish—Broadcom eats the write-down.\n\n"
        "Credit desks already see the trap. Surging debt insurance costs prove that bondholders will not ignore heavy borrowing used to subsidize cloud hardware.\n\n"
        "Stock investors are still chasing sales headlines. Bond investors have already started pricing in loan default risk."
    )
    words = post.split()
    assert 95 <= len(words) <= 135
    ok, msg = score_draft.check_length(post, post.lower(), shape="single")
    assert ok, f"Length check failed: {msg}"
    ok_trunc, msg_trunc = score_draft.check_truncation(post, post.lower())
    assert ok_trunc, f"Truncation check failed: {msg_trunc}"
    results, passed = score_draft.run_local_checks(post, shape="single")
    assert passed, f"Local checks failed: {[(n, d) for n, o, d in results if not o]}"


def test_check_number_preservation_identical():
    s1 = "Broadcom opened a $42 billion credit line covering $125.2 billion order with 5.1% yield."
    s2 = "Covering $125.2 billion order, Broadcom opened a $42 billion credit facility at 5.1% yield."
    ok, msg = score_draft.check_number_preservation(s1, s2)
    assert ok
    assert msg == "ок"


def test_check_number_preservation_mutated_number():
    s1 = "Broadcom opened a $42 billion credit line."
    s2 = "Broadcom opened a $24 billion credit line."
    ok, msg = score_draft.check_number_preservation(s1, s2)
    assert not ok
    assert "Stage 1" in msg
    assert "42" in msg


def test_check_number_preservation_lost_number():
    s1 = "Broadcom committed $42 billion and $125.2 billion across 5 facilities."
    s2 = "Broadcom committed $42 billion across 5 facilities."
    ok, msg = score_draft.check_number_preservation(s1, s2)
    assert not ok
    assert "125.2" in msg


def test_check_number_preservation_percentage_to_bps():
    s1 = "Spreads widened by 0.5% across primary issuance."
    s2 = "Spreads widened by 50 bps across primary issuance."
    ok, msg = score_draft.check_number_preservation(s1, s2)
    assert ok


def test_check_number_preservation_word_numbers():
    s1 = "The facility matures in 30 years with 2 tranches."
    s2 = "The facility matures in thirty years with two tranches."
    ok, msg = score_draft.check_number_preservation(s1, s2)
    assert ok


def test_check_number_preservation_ranges():
    s1 = "Capex is projected at 20 to 22 billion PLN, absorbing 40% to 45% of free cash flow."
    s2 = "Projected capex reaches up to 22 billion PLN, taking 45% of free cash flow."
    ok, msg = score_draft.check_number_preservation(s1, s2)
    assert ok


def test_check_number_preservation_comma_decimal():
    s1 = "Net profit reached 15,8 mld PLN with 22% ROE."
    s2 = "Net profit was 15.8 billion PLN with 22% return on equity."
    ok, msg = score_draft.check_number_preservation(s1, s2)
    assert ok


def test_check_number_preservation_eighty_percent_threshold():
    # 8 уникальных чисел, опущено 1 (7/8 = 87.5% >= 80%) -> PASS
    s1 = "Data points: 10%, 20%, 30%, 40%, 50%, 60%, 70%, 80%."
    s2 = "Data points: 10%, 20%, 30%, 40%, 50%, 60%, 70%."
    ok, msg = score_draft.check_number_preservation(s1, s2)
    assert ok
    assert msg == "ок"


def test_check_number_preservation_preserves_major_magnitudes_auxiliary_dropped():
    # Сохранены основные порядки величин ($50 billion), опущена вспомогательная цифра (5 из 5-year)
    s1 = "Campus capex is $50 billion across 3 sites under 5-year loan."
    s2 = "Campus capex is $50 billion across 3 sites under long-term debt."
    ok, msg = score_draft.check_number_preservation(s1, s2)
    assert ok
    assert msg == "ок"


def test_check_number_preservation_year_range_expanded():
    ok_hyphen, msg_hyphen = score_draft.check_number_preservation(
        "Spending rises over 2028-34.",
        "Spending rises from 2028 to 2034.",
    )
    assert ok_hyphen is True
    assert msg_hyphen == "ок"

    ok_endash, msg_endash = score_draft.check_number_preservation(
        "Spending rises over 2028–34.",
        "Spending rises from 2028 to 2034.",
    )
    assert ok_endash is True
    assert msg_endash == "ок"

    ok_short, _ = score_draft.check_number_preservation("Plan 2028-34", "Plan 2028 to 2034")
    assert ok_short is True



# ---------------------------------------------------------------- lint_style_ticks tests

def test_lint_style_ticks_duplicate_balance_sheet():
    t1 = "The firm strengthened its balance sheet after reviewing the balance-sheet."
    flags = score_draft.lint_style_ticks(t1)
    assert "[STYLE] duplicate balance sheet" in flags

    t_single = "The firm strengthened its balance sheet."
    assert "[STYLE] duplicate balance sheet" not in score_draft.lint_style_ticks(t_single)


def test_lint_style_ticks_parasite_words():
    t = "This structural shift will compress margins and fundamentally reshaping operations with aggressive targets."
    flags = score_draft.lint_style_ticks(t)
    assert any("structural" in f for f in flags)
    assert any("compress" in f for f in flags)
    assert any("aggressive" in f for f in flags)
    assert any("fundamentally reshaping" in f for f in flags)

    t_illusion = "It presents the illusion of safety."
    assert any("presents the illusion" in f for f in score_draft.lint_style_ticks(t_illusion))


def test_lint_style_ticks_scaffolding_patterns():
    t = "The mechanism is clear: capital is leaving. It introduces two critical problems. The takeaway is simple."
    flags = score_draft.lint_style_ticks(t)
    assert any("The mechanism is clear" in f for f in flags)
    assert any("introduces two critical" in f for f in flags)
    assert any("The takeaway is simple" in f for f in flags)


def test_lint_style_ticks_antithesis():
    t1 = "AI integration isn't just about software."
    assert any("antithesis" in f for f in score_draft.lint_style_ticks(t1))

    t2 = "This is not just a cost issue. It is a balance sheet crisis."
    assert any("antithesis" in f for f in score_draft.lint_style_ticks(t2))


def test_lint_style_ticks_mentor_tone():
    t = "Institutional investors must now adjust. Rising capex will ultimately force higher spreads, pivoting permanently."
    flags = score_draft.lint_style_ticks(t)
    assert any("must now" in f for f in flags)
    assert any("will ultimately force" in f for f in flags)
    assert any("pivoting permanently" in f for f in flags)


def test_lint_style_ticks_absolutist_tone():
    t = (
        "Higher rates will inevitably and permanently compress returns, entirely erasing buffers "
        "while fundamentally altering and directly hitting margins, effectively forcing exits and will force cuts."
    )
    flags = score_draft.lint_style_ticks(t)
    assert "[STYLE] absolutist tone: inevitably" in flags
    assert "[STYLE] absolutist tone: permanently" in flags
    assert "[STYLE] absolutist tone: entirely" in flags
    assert "[STYLE] absolutist tone: fundamentally" in flags
    assert "[STYLE] absolutist tone: directly" in flags
    assert "[STYLE] absolutist tone: effectively" in flags
    assert "[STYLE] absolutist tone: will force" in flags


def test_lint_style_ticks_cliche_openers():
    t1 = "Most investors assume sovereign issuance stays liquid."
    flags1 = score_draft.lint_style_ticks(t1)
    assert "[STYLE] cliche opener/jargon: most investors assume" in flags1

    t2 = "Many investors assume yields drop while everyone is watching liquidity plumbing."
    flags2 = score_draft.lint_style_ticks(t2)
    assert "[STYLE] cliche opener/jargon: many investors assume" in flags2
    assert "[STYLE] cliche opener/jargon: everyone is watching" in flags2
    assert "[STYLE] cliche opener/jargon: liquidity plumbing" in flags2


def test_lint_style_ticks_dash_ranges_and_new_banned_phrases():
    t_en_dash = "Lending rates rose 20–22% across retail portfolios."
    assert "[STYLE] dash/range formatting: use 'to' instead of dashes" in score_draft.lint_style_ticks(t_en_dash)

    t_hyphen_range = "Yields sit at 4.2-4.8% while debt reached $1.1-$1.3 trillion."
    assert "[STYLE] dash/range formatting: use 'to' instead of dashes" in score_draft.lint_style_ticks(t_hyphen_range)

    t_em_dash = "CoreWeave added debt — raising fixed charges."
    assert "[STYLE] dash/range formatting: use 'to' instead of dashes" in score_draft.lint_style_ticks(t_em_dash)

    t_phrases = (
        "This ratio now sits alongside two critical figures: "
        "a power bottleneck means lenders must tighten covenants."
    )
    flags = score_draft.lint_style_ticks(t_phrases)
    assert "[STYLE] scaffolding: sits alongside" in flags
    assert "[STYLE] scaffolding: two critical figures" in flags
    assert "[STYLE] parasite word: bottleneck" in flags
    assert "[STYLE] mentor tone: must" in flags


def test_banned_openers_and_lint_style_ticks_ranges_and_clean_text():
    ok, detail = score_draft.check_banned_openers(
        "Most investors assume sovereign yields stay capped.",
        "most investors assume sovereign yields stay capped.",
    )
    assert not ok
    assert "most investors assume" in detail

    t_mag_range = "Hyperscalers lifted capex to $100B-$150B across 2026."
    assert "[STYLE] dash/range formatting: use 'to' instead of dashes" in score_draft.lint_style_ticks(t_mag_range)

    t_safe_hyphens = "A 5-year bond in EU-27 traded at 4.1% with 10-year spreads unchanged."
    assert "[STYLE] dash/range formatting: use 'to' instead of dashes" not in score_draft.lint_style_ticks(t_safe_hyphens)

    clean = (
        "Orlen posted 15.8 billion PLN in H1 net profit and allocated 22 billion PLN toward domestic projects.\n\n"
        "Dividend payout ratios fell to 25% as capital spending absorbed operating cash flow."
    )
    assert score_draft.lint_style_ticks(clean) == []


# ---------------------------------------------------------------- Fix 1 & 2: suffixes, commas, em-dash ranges, truncation

@pytest.mark.parametrize(
    "stage1,stage2",
    [
        ("The EU budget totals €1.58tn over 7 years.", "The EU budget totals €1.58 trillion over seven years."),
        ("Prada paid €1.25bn for Versace.", "Prada paid €1.25 billion for Versace."),
        ("Combined net debt hit $104bn.", "Combined net debt hit $104 billion."),
        ("Combined net debt hit $104 billion.", "Combined net debt hit $104bn."),
        ("Advisory fees reached $53mn.", "Advisory fees reached $53 million."),
        ("Nscale paused its 8GW campus.", "Nscale paused its 8 GW campus."),
        ("Interest coverage fell from 3.8x to 2.4x.", "Interest coverage fell from 3.8 times to 2.4 times."),
        ("The deficit widened to $1.8T, lifting yields.", "The deficit widened to $1.8 trillion, lifting yields."),
        ("Minimum duties apply per 1,000 sticks.", "Minimum duties apply per 1000 sticks."),
        ("Gold peaked near $5,500 an ounce.", "Gold peaked near $5500 an ounce."),
        ("Spending rises over 2028—34.", "Spending rises from 2028 to 2034."),
        ("Spending rises over 2028-34.", "Spending rises between 2028 and 2034."),
        ("Maturities span 18 months across 12 banks.", "Maturities span eighteen months across twelve banks."),
        ("Spreads widened 50 bps.", "Spreads widened 0.5%."),
        ("• <b><b>1. First:</b></b> Debt hit $10B.\n• <b><b>2. Second:</b></b> Yields hit 5%.",
         "1. First: Debt hit $10 billion.\n2. Second: Yields hit 5%."),
    ],
)
def test_check_number_preservation_extended_formats(stage1, stage2):
    ok, msg = score_draft.check_number_preservation(stage1, stage2)
    assert ok is True, f"Expected PASS for {stage1!r} -> {stage2!r}, got {msg}"


def test_check_number_preservation_rejects_real_mutation_with_suffixes():
    ok_mut, msg_mut = score_draft.check_number_preservation(
        "Prada paid €1.25bn for Versace.",
        "Prada paid €2.25 billion for Versace.",
    )
    assert ok_mut is False
    assert "1.25" in msg_mut

    ok_lost, msg_lost = score_draft.check_number_preservation(
        "Total debt hit $104bn against $53mn in fees.",
        "Total debt hit $104bn.",
    )
    assert ok_lost is False
    assert "53" in msg_lost


@pytest.mark.parametrize(
    "text",
    [
        "Total debt reached $10 billion.</b>",
        "Margins remain tight.</b></i>",
        "Managers called it \u201ccost discipline.\u201d",
        "Analysts flagged \u2018refinancing risk.\u2019",
        "They called it 'a funding gap.'",
    ],
)
def test_check_truncation_allows_trailing_html_and_typographic_quotes(text):
    ok, msg = score_draft.check_truncation(text, text.lower())
    assert ok is True, f"Expected PASS for {text!r}, got {msg}"
