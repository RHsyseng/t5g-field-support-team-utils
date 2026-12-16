"""Tests for the Status Summary of the cards: parsing, signature and publishing."""

import datetime
import json
import logging
import types
from unittest.mock import patch

import pytest
from flask import Flask
from flask_login import LoginManager

from t5gweb import api, cache, libtelco5g
from t5gweb.utils import (
    replace_jira_mentions,
    split_status_summary,
    status_signature,
    status_summary_edit_allowed,
)

URL = "/api/cards/KNIECO-1/status-summary"


class TestSplitStatusSummary:
    @pytest.mark.parametrize(
        "signature",
        [
            "*Last Update/Status Check*: {{2026-12-11}} John Smith",
            "*Last Update/Status Check*: {{2026-12-14}}[~accountid:123456:abcdef]",
            "{*}Last Update/Status Check{*}:\xa0 02/24/26 John Smith",
            "*Update/Status Check*: 03/17/26 John Smith",
            "{*}Last Update/Stats Check{*}: 7/11/25 John Smith",
            "{*}Last Update{*}: 6/2/25 John Smith",
        ],
    )
    def test_splits_the_signature_line(self, signature):
        text = f"*Sponsor*: Jane Doe\r\n\r\n*Status*: fixed\r\n\r\n{signature}\r\n"

        assert split_status_summary(text) == (
            "*Sponsor*: Jane Doe\n\n*Status*: fixed",
            signature,
        )

    def test_without_signature_keeps_the_whole_text(self):
        assert split_status_summary("RDS: related to OCPBUGS-47667 ") == (
            "RDS: related to OCPBUGS-47667",
            None,
        )

    def test_other_sections_are_not_signatures(self):
        text = "*Status*: fixed\n\n*Next Steps*: Update the cluster"

        assert split_status_summary(text) == (text, None)

    def test_signature_must_be_the_last_line(self):
        text = (
            "*Last Update/Status Check*: {{2026-12-11}} John Smith\n\n*Status*: fixed"
        )

        assert split_status_summary(text) == (text, None)

    def test_empty_field(self):
        assert split_status_summary(None) == ("", None)


def test_status_signature():
    assert (
        status_signature("Jane Doe", datetime.date(2026, 12, 4))
        == "*Last Update/Status Check*: {{2026-12-04}} Jane Doe"
    )


def test_editors_come_from_their_own_setting(monkeypatch):
    monkeypatch.setenv("FLASK_LOGIN_DISABLED", "false")
    monkeypatch.setenv("status_summary_editors", '["Editor@RedHat.com"]')
    monkeypatch.setenv("agentic_ui_allowed_users", '["agent@redhat.com"]')

    assert status_summary_edit_allowed("editor@redhat.com") is True
    assert status_summary_edit_allowed("agent@redhat.com") is False


@pytest.fixture
def client(monkeypatch):
    """Flask test client with only the API blueprint, logged in as an editor."""
    monkeypatch.setenv("FLASK_LOGIN_DISABLED", "true")
    monkeypatch.setenv("ENGINEER_OVERRIDE", "editor@redhat.com")
    monkeypatch.setenv("status_summary_editors", '["editor@redhat.com"]')
    monkeypatch.setenv("READ_ONLY", "false")
    app = Flask(__name__)
    app.config.update(TESTING=True, LOGIN_DISABLED=True)
    login_manager = LoginManager()
    login_manager.init_app(app)
    login_manager.user_loader(lambda user_id: None)
    app.register_blueprint(api.BP)
    return app.test_client()


@pytest.fixture
def cards(monkeypatch):
    """Cards cache holding KNIECO-1, and a JIRA connection recording updates."""
    stored = {
        "cards": {"KNIECO-1": {"status_summary": "old", "status_signature": None}}
    }
    updates = []
    monkeypatch.setattr(libtelco5g, "redis_get", lambda key: stored[key])
    monkeypatch.setattr(
        libtelco5g,
        "redis_set",
        lambda key, value: stored.update({key: json.loads(value)}),
    )
    monkeypatch.setattr(api, "redis_get", lambda key: stored[key])
    monkeypatch.setattr(
        libtelco5g,
        "update_status_summary",
        lambda cfg, card, text: updates.append(text),
    )
    with patch.object(api, "set_cfg", return_value={}):
        yield stored, updates


class TestPublishStatusSummary:
    def test_publishes_to_jira_then_to_the_cache(self, client, cards, caplog):
        caplog.set_level(logging.INFO, logger="t5gweb.api")
        stored, updates = cards
        today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
        signature = f"*Last Update/Status Check*: {{{{{today}}}}} editor@redhat.com"

        resp = client.post(URL, json={"body": "*Status*: fixed\n"})

        assert resp.status_code == 200
        assert resp.get_json() == {
            "status_summary": "*Status*: fixed",
            "status_signature": signature,
        }
        assert updates == [f"*Status*: fixed\n\n{signature}"]
        assert stored["cards"]["KNIECO-1"] == resp.get_json()
        assert caplog.record_tuples == [
            (
                "t5gweb.api",
                logging.INFO,
                "editor@redhat.com published the status summary of KNIECO-1",
            )
        ]

    def test_pasted_signature_is_replaced(self, client, cards):
        _, updates = cards

        client.post(
            URL, json={"body": "*Status*: fixed\n\n*Last Update/Status Check*: old"}
        )

        assert "old" not in updates[0]

    def test_non_editor_gets_403(self, client, cards, monkeypatch):
        monkeypatch.setenv("ENGINEER_OVERRIDE", "other@redhat.com")

        resp = client.post(URL, json={"body": "text"})

        assert resp.status_code == 403
        assert cards[1] == []

    def test_read_only_gets_403(self, client, cards, monkeypatch, caplog):
        monkeypatch.setenv("READ_ONLY", "true")

        resp = client.post(URL, json={"body": "text"})

        assert resp.status_code == 403
        assert resp.get_json() == {"error": "Dashboard is in read-only mode"}
        assert cards[1] == []
        assert caplog.messages == [
            "ReadOnly mode is active - editor@redhat.com cannot publish"
            " the status summary of KNIECO-1"
        ]

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"json": {"body": "  \n "}},
            {"json": {"body": "*Last Update/Status Check*: {{2026-12-11}} John Smith"}},
            {"json": {"body": "x" * (api.STATUS_SUMMARY_MAX_LENGTH + 1)}},
            {"json": {"text": "missing body"}},
            # A cross-site HTML form can only send form data, never JSON.
            {"data": {"body": "text"}},
        ],
    )
    def test_invalid_body_gets_400(self, client, cards, kwargs):
        resp = client.post(URL, **kwargs)

        assert resp.status_code == 400
        assert cards[1] == []

    def test_unknown_card_gets_404(self, client, cards):
        resp = client.post("/api/cards/KNIECO-2/status-summary", json={"body": "text"})

        assert resp.status_code == 404
        assert cards[1] == []

    def test_jira_failure_leaves_the_cache_alone(self, client, cards, monkeypatch):
        stored, _ = cards

        def fail(cfg, card, text):
            raise RuntimeError("JIRA is down")

        monkeypatch.setattr(libtelco5g, "update_status_summary", fail)

        resp = client.post(URL, json={"body": "new"})

        assert resp.status_code == 502
        assert stored["cards"]["KNIECO-1"]["status_summary"] == "old"


def test_publish_status_summary_skips_cards_gone_from_the_cache(monkeypatch):
    monkeypatch.setattr(libtelco5g, "update_status_summary", lambda *args: None)
    monkeypatch.setattr(libtelco5g, "redis_get", lambda key: {})
    monkeypatch.setattr(
        libtelco5g, "redis_set", lambda *args: pytest.fail("cache must not be written")
    )

    cache.publish_status_summary({}, "KNIECO-1", "body", "signature")


class TestJiraMentions:
    NAMES = {"123456:abcdef": "John Smith"}

    @pytest.mark.parametrize(
        "text",
        [
            "*Last Update/Status Check*: {{2026-12-14}}[~accountid:123456:abcdef]",
            "*Last Update/Status Check*: {{2026-12-14}} [~accountid:123456:abcdef] ",
        ],
    )
    def test_mentions_are_replaced_with_names(self, text):
        assert (
            replace_jira_mentions(text, self.NAMES).rstrip()
            == "*Last Update/Status Check*: {{2026-12-14}} John Smith"
        )

    def test_unknown_users_stay_mentioned(self):
        text = "{{2026-12-14}}[~accountid:999]"

        assert (
            replace_jira_mentions(text, self.NAMES) == "{{2026-12-14}} [~accountid:999]"
        )


class FakeJira:
    """JIRA connection knowing one user, recording the users looked up."""

    def __init__(self):
        self.looked_up = []

    def user(self, account_id):
        self.looked_up.append(account_id)
        if account_id != "123456:abcdef":
            raise RuntimeError("user not found")
        return types.SimpleNamespace(displayName="John Smith")


@pytest.fixture
def jira_users(monkeypatch):
    """Redis "jira_users" key, starting with one cached user."""
    stored = {"jira_users": {"654321:fedcba": "Jane Doe"}}
    monkeypatch.setattr(libtelco5g, "redis_get", lambda key: dict(stored[key]))
    monkeypatch.setattr(
        libtelco5g,
        "redis_set",
        lambda key, value: stored.update({key: json.loads(value)}),
    )
    return stored


class TestGetJiraUserNames:
    def test_only_unknown_users_are_looked_up_and_cached(self, jira_users):
        jira = FakeJira()

        names = libtelco5g.get_jira_user_names(jira, {"654321:fedcba", "123456:abcdef"})

        assert names == {"654321:fedcba": "Jane Doe", "123456:abcdef": "John Smith"}
        assert jira.looked_up == ["123456:abcdef"]
        assert jira_users["jira_users"] == names

    def test_a_user_not_found_is_left_out(self, jira_users):
        names = libtelco5g.get_jira_user_names(FakeJira(), {"999"})

        assert names == {"654321:fedcba": "Jane Doe"}


def test_comments_and_signatures_name_their_mentions(jira_users):
    mention = "[~accountid:123456:abcdef]"
    cards = {
        "KNIECO-1": {
            "status_summary": f"*Sponsor*: {mention}",
            "status_signature": "*Last Update/Status Check*: {{2026-12-14}}" + mention,
            "comments": [(f"thanks {mention}", "2026-12-14T10:00:00.000+0000")],
        },
        "KNIECO-2": {"status_summary": "", "status_signature": None, "comments": []},
    }

    cache._name_jira_mentions(FakeJira(), cards)

    assert cards["KNIECO-1"]["status_signature"] == (
        "*Last Update/Status Check*: {{2026-12-14}} John Smith"
    )
    assert cards["KNIECO-1"]["comments"] == [
        ("thanks John Smith", "2026-12-14T10:00:00.000+0000")
    ]
    # Published back to JIRA: its mentions must stay mentions.
    assert cards["KNIECO-1"]["status_summary"] == f"*Sponsor*: {mention}"
    assert cards["KNIECO-2"]["status_signature"] is None


def test_no_mention_no_jira_lookup(jira_users):
    jira = FakeJira()
    cards = {
        "KNIECO-1": {
            "status_signature": "*Last Update*: 6/2/25 John Smith",
            "comments": [("no mention here", "2026-12-14T10:00:00.000+0000")],
        }
    }

    cache._name_jira_mentions(jira, cards)

    assert jira.looked_up == []
