"""Tests for the daily list announcer.

Covers detecting a newly added ``Daily_Telco_OCP`` label at sync time, the
Jira comment and Slack DM that follow, and the persisted mark that stops an
hourly sync from re-announcing the same tagging.
"""

import types
from datetime import datetime
from unittest.mock import MagicMock

import pytest

from t5gweb.cache import (
    DAILY_LIST_INIT_KEY,
    DAILY_LIST_LABEL,
    announce_daily_list_tagging,
)
from t5gweb.database import db_config
from t5gweb.database.models import Case, JiraCard
from t5gweb.database.operations import (
    get_unannounced_daily_list_cards,
    set_daily_list_notified,
)
from t5gweb.utils import find_team_member

CREATED = datetime(2026, 12, 11, 13, 9, 53)
NARESH = {"name": "Naresh Palchuri", "jira_account_id": "n-1", "slack_user": "U04J"}
# JIRA spells this engineer the other way round from the team config, which is
# exactly the case the account-id match exists for.
BALAZS = {"name": "Pokoradi Balazs", "jira_account_id": "b-1", "slack_user": "U041"}
STRANGER = {"name": "Someone Else", "jira_account_id": "nope"}
CFG = {"team": [NARESH, BALAZS], "slack_token": "xoxb", "server": "https://jira.test"}
CARD, CASE = "KNIECO-20165", "07837381"


def _card(labels=None, member=NARESH):
    ns = types.SimpleNamespace
    return ns(
        key=CARD,
        fields=ns(
            summary=f"{CASE}: T-BC needs 17-25 min after node reboot",
            labels=list(labels if labels is not None else [DAILY_LIST_LABEL]),
            assignee=member
            and ns(
                displayName=member["name"],
                accountId=member["jira_account_id"],
                emailAddress="someone@redhat.com",
            ),
        ),
    )


def _store_card():
    """Persist a case + card so the announcer has something to mark."""
    shared = {"case_number": CASE, "created_date": CREATED, "summary": "x"}
    session = db_config.SessionLocal()
    session.add_all([Case(**shared), JiraCard(jira_card_id=CARD, **shared)])
    session.commit()
    session.close()


def _marker():
    """Return the stored announcement mark of the card, if any."""
    session = db_config.SessionLocal()
    try:
        row = session.query(JiraCard).filter_by(jira_card_id=CARD).first()
        return row.daily_list_notified_at if row else None
    finally:
        session.close()


@pytest.fixture(autouse=True)
def not_read_only(monkeypatch):
    monkeypatch.delenv("READ_ONLY", raising=False)


@pytest.fixture
def initialized(monkeypatch):
    """Redis as a dict, pre-seeded; ``.clear()`` makes it a first run."""
    store = {DAILY_LIST_INIT_KEY: True}
    monkeypatch.setattr("t5gweb.libtelco5g.redis_get", store.get)
    monkeypatch.setattr("t5gweb.libtelco5g.redis_set", store.__setitem__)
    return store


@pytest.fixture
def slack(monkeypatch):
    """Patched ``slack_dm``; set ``.return_value = False`` to fail a DM."""
    dm = MagicMock(return_value=True)
    monkeypatch.setattr("t5gweb.cache.slack_dm", dm)
    return dm


def test_empty_input_is_a_no_op():
    """The early returns that keep an empty board off the database."""
    assert get_unannounced_daily_list_cards([]) == set()
    assert set_daily_list_notified([]) == 0
    assert set_daily_list_notified([], notified=False) == 0


@pytest.mark.parametrize(
    "assignee,expected",
    [
        # JIRA's name order, not the config's: the account id must win.
        ({"accountId": "b-1", "displayName": "Balazs Pokoradi"}, BALAZS),
        ({"accountId": None, "displayName": "Naresh Palchuri"}, NARESH),
        ({"accountId": "nobody", "displayName": "Someone Else"}, None),
        (None, None),
    ],
)
def test_find_team_member(assignee, expected):
    assert find_team_member(CFG, assignee) is expected


class TestAnnounce:
    def test_first_run_adopts_existing_tags_silently(self, initialized, slack):
        initialized.clear()
        _store_card()
        jira_conn = MagicMock()
        result = announce_daily_list_tagging(jira_conn, [_card()], CFG)
        jira_conn.add_comment.assert_not_called()
        slack.assert_not_called()
        assert (result["adopted"], result["announced"]) == (1, 0)
        assert _marker() is not None
        assert DAILY_LIST_INIT_KEY in initialized

    def test_comments_and_dms_once_per_tagging(self, initialized, slack):
        _store_card()
        jira_conn = MagicMock()
        result = announce_daily_list_tagging(jira_conn, [_card()], CFG)

        assert (result["announced"], result["slack_sent"]) == (1, 1)
        card_arg, body = jira_conn.add_comment.call_args[0]
        assert card_arg.key == CARD
        assert CASE in body and DAILY_LIST_LABEL in body
        _, user, text = slack.call_args[0]
        assert user == NARESH["slack_user"]
        assert CARD in text and CASE in text
        assert _marker() is not None

        # The hourly sync sees the same tagged card again: stays quiet.
        announce_daily_list_tagging(jira_conn, [_card()], CFG)
        assert jira_conn.add_comment.call_count == 1
        assert slack.call_count == 1

    def test_removing_the_label_allows_a_later_reannounce(self, initialized, slack):
        _store_card()
        jira_conn = MagicMock()
        announce_daily_list_tagging(jira_conn, [_card()], CFG)

        # Label removed: the mark is dropped.
        announce_daily_list_tagging(jira_conn, [_card(labels=["field"])], CFG)
        assert _marker() is None

        # Re-tagged: announced afresh.
        announce_daily_list_tagging(jira_conn, [_card()], CFG)
        assert jira_conn.add_comment.call_count == 2
        assert slack.call_count == 2

    @pytest.mark.parametrize(
        "stored,labels",
        # A card with no row in jira_cards has nowhere to record the mark, so
        # announcing it would repeat on every sync: it must be skipped.
        [(True, ["field", "no-qe"]), (False, None)],
        ids=["untagged", "absent-from-database"],
    )
    def test_nothing_is_announced(self, initialized, slack, stored, labels):
        if stored:
            _store_card()
        jira_conn = MagicMock()
        result = announce_daily_list_tagging(jira_conn, [_card(labels=labels)], CFG)
        jira_conn.add_comment.assert_not_called()
        slack.assert_not_called()
        assert (result["announced"], _marker()) == (0, None)

    def test_read_only_posts_nothing(self, initialized, slack, monkeypatch):
        _store_card()
        monkeypatch.setenv("READ_ONLY", "true")
        jira_conn = MagicMock()
        result = announce_daily_list_tagging(jira_conn, [_card()], CFG)
        jira_conn.add_comment.assert_not_called()
        slack.assert_not_called()
        assert (result["announced"], _marker()) == (0, None)

    @pytest.mark.parametrize("member", [STRANGER, None], ids=["unknown", "unassigned"])
    def test_undmable_assignee_still_gets_the_jira_comment(
        self, initialized, slack, member
    ):
        _store_card()
        jira_conn = MagicMock()
        result = announce_daily_list_tagging(jira_conn, [_card(member=member)], CFG)
        jira_conn.add_comment.assert_called_once()
        slack.assert_not_called()
        assert (result["announced"], result["slack_sent"]) == (1, 0)

    def test_comment_failure_leaves_it_unmarked_for_retry(self, initialized, slack):
        _store_card()
        jira_conn = MagicMock()
        jira_conn.add_comment.side_effect = Exception("JIRA 500")

        result = announce_daily_list_tagging(jira_conn, [_card()], CFG)
        assert result["announced"] == 0
        slack.assert_not_called()
        assert _marker() is None

        # Next sync retries and succeeds.
        jira_conn.add_comment.side_effect = None
        assert announce_daily_list_tagging(jira_conn, [_card()], CFG)["announced"] == 1
        assert _marker() is not None

    def test_slack_failure_does_not_duplicate_the_comment(self, initialized, slack):
        _store_card()
        slack.return_value = False
        jira_conn = MagicMock()

        result = announce_daily_list_tagging(jira_conn, [_card()], CFG)
        assert (result["announced"], result["slack_sent"]) == (1, 0)
        assert _marker() is not None

        announce_daily_list_tagging(jira_conn, [_card()], CFG)
        assert jira_conn.add_comment.call_count == 1
