import pytest

from inbox2pod.senders import SenderFilter, SenderRules, SenderVoice, make_session, normalize_pattern, pattern_matches


@pytest.fixture
def rules():
    with make_session() as session:
        session.query(SenderVoice).delete()
        session.query(SenderFilter).delete()
        session.commit()
    return SenderRules()


@pytest.mark.parametrize(
    "pattern, sender, expected",
    [
        ("news@example.com", "News@Example.com", True),
        ("news@example.com", "other@example.com", False),
        ("@example.com", "a@example.com", True),
        ("@example.com", "a@mail.example.com", False),
        ("example.com", "a@mail.example.com", True),
        ("example.com", "a@example.com", True),
        ("example.com", "a@notexample.com", False),
        ("example.com", None, False),
    ],
)
def test_pattern_matching(pattern, sender, expected):
    assert pattern_matches(pattern, sender) is expected


@pytest.mark.parametrize("bad", ["", "not a pattern", "@", "news@", "a@b", "a b@example.com", "http://x.com"])
def test_bad_patterns_rejected(bad):
    with pytest.raises(ValueError):
        normalize_pattern(bad)


def test_most_specific_voice_wins(rules):
    rules.set_voice("substack.com", "af_heart")
    rules.set_voice("@mail.substack.com", "bf_emma")
    rules.set_voice("matt@mail.substack.com", "am_michael")

    assert rules.voice_for("matt@mail.substack.com") == "am_michael"
    assert rules.voice_for("other@mail.substack.com") == "bf_emma"
    assert rules.voice_for("x@eu.substack.com") == "af_heart"
    assert rules.voice_for("x@elsewhere.com") is None


def test_longer_domain_beats_shorter(rules):
    rules.set_voice("example.com", "af_heart")
    rules.set_voice("news.example.com", "bm_george")
    assert rules.voice_for("a@x.news.example.com") == "bm_george"


def test_set_voice_replaces_and_remove(rules):
    rules.set_voice("News@Example.com", "af_heart")
    rules.set_voice("news@example.com", "BF_Emma")
    assert [(v.sender, v.voice) for v in rules.voices()] == [("news@example.com", "bf_emma")]
    assert rules.remove_voice("news@example.com")
    assert not rules.remove_voice("news@example.com")
    assert rules.voice_for("news@example.com") is None


@pytest.mark.parametrize("bad", ["", "heart", "af-heart", "af_heart; rm -rf", "AF HEART"])
def test_bad_voices_rejected(rules, bad):
    with pytest.raises(ValueError):
        rules.set_voice("news@example.com", bad)


def test_rules_are_per_feed(rules):
    rules.set_voice("example.com", "af_heart", feed="fa")
    rules.add_filter("spam.example", feed="fa")
    assert rules.voice_for("x@example.com") is None
    assert rules.voice_for("x@example.com", feed="fa") == "af_heart"
    assert rules.excluded_by("x@spam.example", "hi") is None
    assert rules.excluded_by("x@spam.example", "hi", feed="fa") is not None


def test_whole_sender_filter(rules):
    rules.add_filter("@promo.example")
    assert rules.excluded_by("deals@promo.example", "Anything") is not None
    assert rules.excluded_by("deals@other.example", "Anything") is None


def test_subject_filter_only_skips_matching_subjects(rules):
    rules.add_filter("news@example.com", subject_contains="Sponsored")
    assert rules.excluded_by("news@example.com", "This week: SPONSORED roundup") is not None
    assert rules.excluded_by("news@example.com", "The real essay") is None
    assert rules.excluded_by("news@example.com", None) is None


def test_remove_filter_is_feed_scoped(rules):
    row = rules.add_filter("@promo.example", feed="fa")
    assert not rules.remove_filter(row.id, feed="fb")
    assert rules.remove_filter(row.id, feed="fa")
    assert rules.filters(feed="fa") == []


def test_blank_subject_means_whole_sender(rules):
    row = rules.add_filter("@promo.example", subject_contains="   ")
    assert row.subject_contains is None


# --- API and page ---------------------------------------------------------------


def test_voice_api_roundtrip(rules, app_client):
    assert app_client.put("/senders/voices", json={"sender": "News@Example.com", "voice": "bf_emma"}).status_code == 200
    assert app_client.get("/senders/voices").json == [{"sender": "news@example.com", "voice": "bf_emma", "quote_voice": None}]
    bad = app_client.put("/senders/voices", json={"sender": "news@example.com", "voice": "nope"})
    assert bad.status_code == 400 and "voice" in bad.json["message"]
    assert app_client.delete("/senders/voices?sender=news@example.com").status_code == 200
    assert app_client.delete("/senders/voices?sender=news@example.com").status_code == 404


def test_filter_api_roundtrip(rules, app_client):
    created = app_client.post("/senders/filters", json={"sender": "@promo.example", "subject_contains": "Sale"})
    assert created.status_code == 201
    filter_id = created.json["id"]
    assert app_client.get("/senders/filters").json == [
        {"id": filter_id, "sender": "@promo.example", "subject_contains": "Sale"}
    ]
    assert app_client.post("/senders/filters", json={"sender": "nonsense"}).status_code == 400
    assert app_client.delete(f"/senders/filters/{filter_id}").status_code == 200
    assert app_client.delete(f"/senders/filters/{filter_id}").status_code == 404


def test_senders_page_lists_rules(rules, app_client):
    rules.set_voice("matt@example.com", "am_michael")
    rules.add_filter("@promo.example", subject_contains="Sale")
    page = app_client.get("/senders").get_data(as_text=True)
    assert "matt@example.com" in page and "am_michael" in page
    assert "@promo.example" in page and "Sale" in page


def test_sender_api_respects_the_feed_token(rules, app_client, monkeypatch):
    from inbox2pod.config import Config

    monkeypatch.setattr(Config, "FEED_TOKEN", "s3cret")
    assert app_client.get("/senders/voices").status_code == 401
    assert app_client.get("/senders").status_code == 401
    assert app_client.get("/senders/voices?token=s3cret").status_code == 200


def test_quote_voice_per_sender_most_specific_wins(rules):
    rules.set_voice("example.com", "af_heart", quote_voice="bm_george")
    rules.set_voice("news@example.com", "af_bella")  # no quote voice of its own
    rules.set_voice("@mail.example.com", "af_heart", quote_voice="BF_Emma")
    assert rules.quote_voice_for("x@example.com") == "bm_george"
    assert rules.quote_voice_for("news@example.com") == "bm_george"  # falls through to the domain rule
    assert rules.quote_voice_for("x@mail.example.com") == "bf_emma"
    assert rules.quote_voice_for("x@other.example") is None
    with pytest.raises(ValueError):
        rules.set_voice("example.com", "af_heart", quote_voice="nope")


def test_quote_voice_api(rules, app_client):
    response = app_client.put(
        "/senders/voices", json={"sender": "news@example.com", "voice": "af_heart", "quote_voice": "bm_george"}
    )
    assert response.status_code == 200
    assert response.json["quote_voice"] == "bm_george"


def test_database_from_before_quote_voices_is_upgraded(tmp_path):
    """A sender_voices table created before quote voices gains the column, and keeps its rows."""
    from sqlalchemy import create_engine, inspect, text

    from inbox2pod.senders import add_missing_columns

    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}", future=True)
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE sender_voices (id INTEGER PRIMARY KEY, feed VARCHAR NOT NULL, "
                "sender VARCHAR NOT NULL, voice VARCHAR NOT NULL, UNIQUE (feed, sender))"
            )
        )
        conn.execute(text("INSERT INTO sender_voices (feed, sender, voice) VALUES ('default', 'a.example', 'af_heart')"))

    add_missing_columns(engine)
    add_missing_columns(engine)  # a second start changes nothing

    assert "quote_voice" in {column["name"] for column in inspect(engine).get_columns("sender_voices")}
    with engine.connect() as conn:
        assert conn.execute(text("SELECT sender, voice, quote_voice FROM sender_voices")).all() == [
            ("a.example", "af_heart", None)
        ]
