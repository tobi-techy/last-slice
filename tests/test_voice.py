"""The voice: the reason names the deciding factor, and no draft runs long."""

from __future__ import annotations

from app import db, voice


def factors(**overrides):
    base = {
        "relationship": "cofounder",
        "rel_weight": 0.95,
        "take_rate": 0.4,
        "decisions": 3,
        "grants": 2,
        "granted_in_window": 2,
        "category": "review",
        "stake": "medium",
        "upside": 0.3,
        "load": 0.25,
        "hours_committed": 3.0,
        "capacity_hours": 12.0,
        "scarcity": 0.9,
        "slices_left": 2,
        "slices_per_week": 3,
        "contributions": {
            "relationship": 0.3325,
            "history": 0.15,
            "upside": 0.06,
            "capacity": 0.15,
        },
    }
    base.update(overrides)
    return base


def test_deciding_factor_is_the_weakest_contribution():
    case = factors()
    assert voice.deciding_factor(case) == "upside"
    assert voice.reason_line("THE CO-FOUNDER (01)", case, voice.PLAIN).startswith("THE CO-FOUNDER (01) wants a review")


def test_grant_names_the_strongest_contribution(conn):
    case = factors(
        relationship="family",
        verdict="grant",
        contributions={"relationship": 0.33, "history": 0.24, "upside": 0.12, "capacity": 0.19},
    )
    line = voice.reason_line("FAMILY (01)", case, voice.PLAIN)
    assert "is family" in line
    assert line.endswith(".")


def test_reasons_render_without_leaving_placeholders():
    pack = voice.THANKSGIVING
    for verdict, templates in pack["reasons"].items():
        for key in templates:
            case = factors(verdict=verdict)
            case["contributions"] = {name: 0.1 for name in case["contributions"]}
            case["contributions"][key] = 0.5
            line = voice.reason_line("A RECRUITER (03)", case, pack)
            assert "{" not in line and "}" not in line
            assert line.rstrip().endswith(".")


def test_count_word_reads_like_a_person():
    assert voice.count_word(0) == "never"
    assert voice.count_word(1) == "once"
    assert voice.count_word(2) == "twice"
    assert voice.count_word(7) == "7 times"


def test_every_draft_is_under_the_limit_and_has_a_signoff():
    for pack in (voice.PLAIN, voice.THANKSGIVING):
        for verdict, templates in pack["drafts"].items():
            for index in range(len(templates)):
                case = factors(verdict=verdict, times=2, record="has nothing owed on either side of the ledger yet")
                draft = voice.draft_reply(
                    verdict=verdict,
                    display_name="Tunde Bakare",
                    signoff="- Tobi",
                    factors=case,
                    pack=pack,
                    seed=index,
                )
                assert draft.startswith("Hi Tunde,")
                assert draft.rstrip().endswith("- Tobi")
                assert len(draft.split()) <= voice.MAX_WORDS
                assert "{" not in draft


def test_the_two_packs_do_not_say_the_same_thing():
    case = factors()
    plain = voice.reason_line("THE CO-FOUNDER (01)", case, voice.PLAIN)
    holiday = voice.reason_line("THE CO-FOUNDER (01)", case, voice.THANKSGIVING)
    assert plain != holiday
    assert voice.PLAIN["label"] != voice.THANKSGIVING["label"]
    assert voice.PLAIN["ledger_note"] != voice.THANKSGIVING["ledger_note"]


def test_pack_for_follows_the_setting(conn):
    assert voice.pack_for(conn)["name"] == "plain"
    db.set_setting(conn, "thanksgiving_mode", "1")
    assert voice.pack_for(conn)["name"] == "thanksgiving"


def test_trim_words_never_cuts_mid_sentence_when_it_can_help_it():
    long_text = " ".join(["word"] * 200)
    assert len(voice.trim_words(long_text).split()) <= voice.MAX_WORDS
    assert voice.trim_words("Thanks, I can do Thursday.") == "Thanks, I can do Thursday."


def test_refine_keeps_the_template_when_no_model_is_wired(monkeypatch):
    from app import connectors

    monkeypatch.setattr(connectors, "openrouter_complete", lambda **kwargs: None)
    draft = voice.draft_reply(
        verdict="grant",
        display_name="Tunde Bakare",
        signoff="- Tobi",
        factors=factors(times=1),
        pack=voice.PLAIN,
        seed=1,
    )
    assert voice.refine(draft, pack=voice.PLAIN, name="Tunde Bakare", ask="a review") == draft


def test_refine_adopts_a_long_enough_rewrite_from_the_model(monkeypatch):
    from app import connectors

    rewrite = (
        "Hi Tunde, yes to this one. You have not spent a single slice this month, "
        "so the answer is yes and I have already put the time aside for Thursday."
    )
    monkeypatch.setattr(connectors, "openrouter_complete", lambda **kwargs: rewrite)
    draft = voice.draft_reply(
        verdict="grant",
        display_name="Tunde Bakare",
        signoff="- Tobi",
        factors=factors(times=1),
        pack=voice.PLAIN,
        seed=1,
    )
    assert voice.refine(draft, pack=voice.PLAIN, name="Tunde Bakare", ask="a review") == rewrite


def test_refine_rejects_a_stub_or_a_runaway_rewrite(monkeypatch):
    from app import connectors

    draft = voice.draft_reply(
        verdict="deny",
        display_name="Kola Martins",
        signoff="- Tobi",
        factors=factors(verdict="deny", times=0),
        pack=voice.PLAIN,
        seed=2,
    )
    for bad in ("Too short.", " ".join(["rambling"] * 400)):
        monkeypatch.setattr(connectors, "openrouter_complete", lambda **kwargs: bad)
        assert voice.refine(draft, pack=voice.PLAIN, name="Kola Martins", ask="a call") == draft
