"""Tests for LEVEL-4 customers: LEVEL4 card label, notifications, table filter."""

import json
import types

import pytest
from jira.exceptions import JIRAError

from t5gweb import cache, libtelco5g
from t5gweb.cache import backfill_level4_labels
from t5gweb.libtelco5g import (
    _build_card_data,
    _build_card_info,
    _handle_old_case,
    cases_missing_account_number,
    find_level4_backfill_cards,
    sync_portal_to_jira,
)
from t5gweb.utils import (
    LEVEL4_LABEL,
    get_level4_accounts,
    is_level4_card,
    is_level4_case,
    set_cfg,
)

LEVEL4_CFG = {"labels": ["field", "no-qe"], "level4_accounts": ["1111111"]}


def _case(account_number="2222222", status="Waiting on Red Hat"):
    return {
        "owner": None,
        "severity": "3 (Normal)",
        "account": "ACME",
        "account_number": account_number,
        "problem": "something broke",
        "status": status,
        "createdate": "2026-01-01T00:00:00Z",
        "last_update": "2026-01-02T00:00:00Z",
        "description": "details",
        "product": "OpenShift 4.16",
        "product_version": None,
    }


class TestGetLevel4Accounts:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ('["1111111","2222222"]', ["1111111", "2222222"]),
            ("[1111111, 2222222]", ["1111111", "2222222"]),
            ('[" 1111111 ", ""]', ["1111111"]),
            ("[]", []),
            ("", []),
            ("not json", []),
            ('{"accounts": ["1111111"]}', []),
        ],
    )
    def test_parses_setting(self, monkeypatch, raw, expected):
        monkeypatch.setenv("level4_accounts", raw)
        assert get_level4_accounts() == expected

    def test_unset(self, monkeypatch):
        monkeypatch.delenv("level4_accounts", raising=False)
        assert get_level4_accounts() == []

    def test_set_cfg_loads_it(self, monkeypatch):
        monkeypatch.setenv("level4_accounts", '["1111111"]')
        assert set_cfg()["level4_accounts"] == ["1111111"]


class TestIsLevel4:
    @pytest.mark.parametrize(
        "account_number,expected",
        [("1111111", True), (1111111, True), ("2222222", False), (None, False)],
    )
    def test_case(self, account_number, expected):
        assert (
            is_level4_case({"account_number": account_number}, LEVEL4_CFG) is expected
        )

    def test_case_without_account_number(self):
        assert is_level4_case({}, LEVEL4_CFG) is False

    def test_case_feature_disabled(self):
        cfg = {"level4_accounts": []}
        assert is_level4_case({"account_number": "1111111"}, cfg) is False

    @pytest.mark.parametrize(
        "card,expected",
        [
            ({"labels": ["field", LEVEL4_LABEL]}, True),
            ({"labels": ["field"]}, False),
            ({"labels": None}, False),
            ({}, False),
        ],
    )
    def test_card(self, card, expected):
        assert is_level4_card(card) is expected


def _fake_new_card(key="K-1", labels=None):
    """A created JIRA issue, as returned (reloaded) by create_issue."""
    return types.SimpleNamespace(
        key=key,
        fields=types.SimpleNamespace(
            status=types.SimpleNamespace(name="New"),
            created="2026-01-01",
            priority=types.SimpleNamespace(name="Normal"),
            labels=labels or [],
        ),
    )


class TestCardLabels:
    CFG = {**LEVEL4_CFG, "project": "P", "type": "Story", "component": "C"}

    def test_level4_case_gets_label(self):
        cases = {"01234567": _case("1111111")}
        info = _build_card_info("01234567", cases, self.CFG, None)
        assert info["labels"] == ["field", "no-qe", LEVEL4_LABEL]

    def test_normal_case_keeps_configured_labels(self):
        cases = {"01234567": _case("2222222")}
        info = _build_card_info("01234567", cases, self.CFG, None)
        assert info["labels"] == ["field", "no-qe"]

    def test_does_not_mutate_cfg(self):
        cases = {"01234567": _case("1111111")}
        _build_card_info("01234567", cases, self.CFG, None)
        assert self.CFG["labels"] == ["field", "no-qe"]

    def test_card_data_takes_the_created_card_labels(self):
        cases = {"01234567": _case("1111111")}
        new_card = _fake_new_card(labels=["field", LEVEL4_LABEL])
        data = _build_card_data(new_card, "01234567", cases, self.CFG, None)
        assert is_level4_card(data)


class TestCreateCardsNotifications:
    """LEVEL4 cards are created and returned, but get no notification."""

    def test_level4_cards_have_no_notification(self, monkeypatch):
        cfg = {**TestCardLabels.CFG}
        cases = {"01111111": _case("1111111"), "02222222": _case("2222222")}
        keys = {"01111111": "K-1", "02222222": "K-2"}
        monkeypatch.setattr(
            libtelco5g,
            "_setup_card_creation_context",
            lambda cfg: {"created_cases": [], "jira_conn": None, "token": None},
        )
        monkeypatch.setattr(libtelco5g, "redis_get", lambda key: cases)
        monkeypatch.setattr(
            libtelco5g,
            "_assign_cases_batch",
            lambda novel, cases, cfg: {case: None for case in novel},
        )
        monkeypatch.setattr(libtelco5g, "_is_old_case", lambda data: False)
        monkeypatch.setattr(
            libtelco5g,
            "_create_jira_card",
            lambda info, conn: _fake_new_card(
                keys[info["summary"][:8]], info["labels"]
            ),
        )
        monkeypatch.setattr(libtelco5g, "_post_process_card", lambda *a: None)
        monkeypatch.setattr(
            libtelco5g,
            "generate_notification_content",
            lambda cfg, assignee, card, case, cases: {"body": case},
        )

        notifications, new_cards, _ = libtelco5g.create_cards(
            cfg, list(cases), action="create"
        )

        assert sorted(new_cards) == ["K-1", "K-2"]
        assert is_level4_card(new_cards["K-1"])
        assert notifications == {"K-2": {"body": "02222222"}}


@pytest.fixture
def sync_env(monkeypatch):
    """Run sync_portal_to_jira against fakes; returns the recorded calls."""
    calls = {"email": [], "slack": [], "redis_set": []}
    cfg = {
        "max_to_create": "100",
        "subject": "New Cards",
        "slack_token": "token",
        "high_severity_slack_channel": "C1",
        "low_severity_slack_channel": "C2",
    }
    cases = {"01111111": _case("1111111"), "02222222": _case("2222222")}
    monkeypatch.setattr(libtelco5g, "set_cfg", lambda: cfg)
    monkeypatch.setattr(
        libtelco5g, "redis_get", lambda key: cases if key == "cases" else {}
    )
    monkeypatch.setattr(
        libtelco5g, "redis_set", lambda key, value: calls["redis_set"].append(key)
    )
    monkeypatch.setattr(
        libtelco5g,
        "email_notify",
        lambda c, content: calls["email"].append((c["subject"], dict(content))),
    )
    monkeypatch.setattr(
        libtelco5g, "slack_notify", lambda c, content: calls["slack"].append(content)
    )

    def set_created(created):
        """created: card key -> (case number, is LEVEL4)."""
        new_cards = {
            card: {
                "case_number": case,
                "labels": ["field"] + ([LEVEL4_LABEL] if level4 else []),
            }
            for card, (case, level4) in created.items()
        }
        # create_cards builds no notification for LEVEL4 cards.
        notifications = {
            card: {"body": card} for card, (_, level4) in created.items() if not level4
        }
        monkeypatch.setattr(
            libtelco5g,
            "create_cards",
            lambda c, new_cases, action: (
                notifications,
                new_cards,
                [case for case, _ in created.values()],
            ),
        )

    calls["set_created"] = set_created
    return calls


class TestSyncPortalToJira:
    def test_mixed_run_notifies_only_normal_cards(self, sync_env):
        sync_env["set_created"]({"K-1": ("01111111", True), "K-2": ("02222222", False)})

        result = sync_portal_to_jira()

        assert result == {"cards_created": 2}
        assert len(sync_env["email"]) == 1
        subject, content = sync_env["email"][0]
        assert subject == "New Cards: 02222222"
        assert list(content) == ["K-2"]
        assert list(sync_env["slack"][0]) == ["K-2"]
        assert sync_env["redis_set"] == ["cards"]

    def test_all_level4_run_is_silent_but_caches_cards(self, sync_env):
        sync_env["set_created"]({"K-1": ("01111111", True), "K-2": ("02222222", True)})

        sync_portal_to_jira()

        assert sync_env["email"] == []
        assert sync_env["slack"] == []
        assert sync_env["redis_set"] == ["cards"]


class TestBackfill:
    def _data(self):
        cases = {
            "01111111": _case("1111111"),
            "02222222": _case("2222222"),
            "03333333": _case("1111111"),
            "04444444": _case("1111111"),
        }
        cards = {
            "K-1": {"case_number": "01111111", "card_status": "Backlog", "labels": []},
            "K-2": {"case_number": "02222222", "card_status": "Backlog", "labels": []},
            "K-3": {"case_number": "03333333", "card_status": "Done", "labels": []},
            "K-4": {
                "case_number": "04444444",
                "card_status": "Backlog",
                "labels": [LEVEL4_LABEL],
            },
            "K-5": {"case_number": "09999999", "card_status": "Backlog", "labels": []},
        }
        return cases, cards

    def test_finds_unlabelled_level4_cards(self):
        # K-3 is closed but still listed by /table/all, so it is labelled too.
        cases, cards = self._data()
        assert find_level4_backfill_cards(LEVEL4_CFG, cases, cards) == {
            "K-1": "01111111",
            "K-3": "03333333",
        }

    def test_cases_missing_account_number(self):
        cases, cards = self._data()
        cases["02222222"]["account_number"] = None
        # K-2: projection without a number; K-5: no projection at all.
        assert cases_missing_account_number(cases, cards) == ["02222222", "09999999"]

    def _patch(self, monkeypatch, cases, cards, projections=None, fresh_cards=None):
        """Fake Redis, the UIAPI projection fetch and JIRA.

        ``fresh_cards`` is what a re-read of the cards cache returns, to mimic a
        card refresh finishing during the backfill. Returns the recorded calls.
        """
        calls = {"writes": [], "fetched": [], "updates": {}}
        reads = {"cards": 0}

        def redis_get(key):
            if key == "cards":
                reads["cards"] += 1
                if fresh_cards is not None and reads["cards"] > 1:
                    return fresh_cards
            return {"cases": cases, "cards": cards}[key]

        def fetch(cfg, token, case_numbers):
            calls["fetched"].append(list(case_numbers))
            return projections or {}

        def get_issue(conn, key, cfg):
            if key == "K-ERR":
                raise JIRAError("boom")
            if key == "K-NET":
                raise ConnectionError("network down")
            issue = types.SimpleNamespace(fields=types.SimpleNamespace(labels=["x"]))
            issue.update = lambda fields: calls["updates"].__setitem__(key, fields)
            return issue

        monkeypatch.setattr(libtelco5g, "redis_get", redis_get)
        monkeypatch.setattr(
            libtelco5g,
            "redis_set",
            lambda key, value: calls["writes"].append((key, json.loads(value))),
        )
        monkeypatch.setattr(libtelco5g, "get_token", lambda token: "tok")
        monkeypatch.setattr(cache, "fetch_case_projection_uiapi", fetch)
        monkeypatch.setattr(libtelco5g, "jira_connection", lambda cfg: object())
        monkeypatch.setattr(libtelco5g, "_get_jira_issue_with_retry", get_issue)
        return calls

    def test_dry_run_changes_nothing(self, monkeypatch):
        monkeypatch.delenv("READ_ONLY", raising=False)
        cases, cards = self._data()
        calls = self._patch(monkeypatch, cases, cards)

        assert backfill_level4_labels(LEVEL4_CFG) == {
            "K-1": "01111111",
            "K-3": "03333333",
        }
        assert calls["writes"] == [] and calls["updates"] == {}
        assert cards["K-1"]["labels"] == []

    def test_fetches_missing_account_numbers(self, monkeypatch):
        # K-5's case has no cached projection (closed before the feature).
        cases, cards = self._data()
        calls = self._patch(
            monkeypatch,
            cases,
            cards,
            projections={"09999999": {"account_number": "1111111"}},
        )

        assert backfill_level4_labels(LEVEL4_CFG) == {
            "K-1": "01111111",
            "K-3": "03333333",
            "K-5": "09999999",
        }
        assert calls["fetched"] == [["09999999"]]
        assert "09999999" not in cases  # the cases cache is not modified

    def test_fetch_failure_still_labels_known_cases(self, monkeypatch):
        cases, cards = self._data()
        self._patch(monkeypatch, cases, cards)
        monkeypatch.setattr(
            cache,
            "fetch_case_projection_uiapi",
            lambda *a: (_ for _ in ()).throw(RuntimeError("down")),
        )

        assert backfill_level4_labels(LEVEL4_CFG) == {
            "K-1": "01111111",
            "K-3": "03333333",
        }

    def test_apply_labels_cards(self, monkeypatch):
        monkeypatch.delenv("READ_ONLY", raising=False)
        cases, cards = self._data()
        calls = self._patch(monkeypatch, cases, cards)

        expected = {"K-1": "01111111", "K-3": "03333333"}
        assert backfill_level4_labels(LEVEL4_CFG, apply=True) == expected
        assert calls["updates"] == {
            "K-1": {"labels": ["x", LEVEL4_LABEL]},
            "K-3": {"labels": ["x", LEVEL4_LABEL]},
        }
        ((key, written),) = calls["writes"]
        assert key == "cards"
        assert written["K-1"]["labels"] == [LEVEL4_LABEL]
        assert written["K-3"]["labels"] == [LEVEL4_LABEL]
        assert written["K-2"]["labels"] == []

    def test_apply_skips_failed_cards(self, monkeypatch):
        monkeypatch.delenv("READ_ONLY", raising=False)
        cases, cards = self._data()
        cases["0ERR0000"] = _case("1111111")
        cases["0NET0000"] = _case("1111111")
        # K-ERR fails with a JIRA error, K-NET with a network error; both are
        # skipped and the other cards are still labelled and cached.
        cards["K-ERR"] = {
            "case_number": "0ERR0000",
            "card_status": "Backlog",
            "labels": [],
        }
        cards["K-NET"] = {
            "case_number": "0NET0000",
            "card_status": "Backlog",
            "labels": [],
        }
        calls = self._patch(monkeypatch, cases, cards)

        assert backfill_level4_labels(LEVEL4_CFG, apply=True) == {
            "K-1": "01111111",
            "K-3": "03333333",
        }
        ((_, written),) = calls["writes"]
        assert written["K-ERR"]["labels"] == []
        assert written["K-NET"]["labels"] == []

    def test_apply_keeps_a_concurrent_refresh(self, monkeypatch):
        monkeypatch.delenv("READ_ONLY", raising=False)
        cases, cards = self._data()
        fresh = json.loads(json.dumps(cards))
        fresh["K-1"]["comments"] = ["new comment from the refresh"]
        calls = self._patch(monkeypatch, cases, cards, fresh_cards=fresh)

        backfill_level4_labels(LEVEL4_CFG, apply=True)

        ((_, written),) = calls["writes"]
        assert written["K-1"]["comments"] == ["new comment from the refresh"]
        assert written["K-1"]["labels"] == [LEVEL4_LABEL]

    def test_apply_respects_read_only(self, monkeypatch):
        monkeypatch.setenv("READ_ONLY", "true")
        cases, cards = self._data()
        calls = self._patch(monkeypatch, cases, cards)

        assert backfill_level4_labels(LEVEL4_CFG, apply=True) == {}
        assert calls["writes"] == [] and calls["updates"] == {}


class TestReopenedCard:
    """A reused (reopened) card of a LEVEL-4 case gets the LEVEL4 label."""

    def _run(self, monkeypatch, case_data, labels, status="Done", update=None):
        monkeypatch.delenv("READ_ONLY", raising=False)
        updates = []
        issue = types.SimpleNamespace(
            key="K-1",
            fields=types.SimpleNamespace(
                labels=labels, status=types.SimpleNamespace(name=status)
            ),
            update=update or (lambda fields: updates.append(fields)),
        )
        monkeypatch.setattr(libtelco5g, "get_previous_card", lambda *a: issue)
        context = {
            "jira_conn": types.SimpleNamespace(
                add_issues_to_sprint=lambda *a: None,
                transition_issue=lambda *a: None,
                add_comment=lambda *a: None,
            ),
            "sprint": types.SimpleNamespace(id=42),
        }
        cases = {"01111111": case_data}
        assert _handle_old_case("01111111", cases, context, LEVEL4_CFG) is True
        return updates

    def test_level4_case_gets_label(self, monkeypatch):
        updates = self._run(monkeypatch, _case("1111111"), ["field"])
        assert updates == [{"labels": ["field", LEVEL4_LABEL]}]

    def test_open_card_gets_label_too(self, monkeypatch):
        updates = self._run(monkeypatch, _case("1111111"), ["field"], status="New")
        assert updates == [{"labels": ["field", LEVEL4_LABEL]}]

    def test_already_labelled(self, monkeypatch):
        assert self._run(monkeypatch, _case("1111111"), [LEVEL4_LABEL]) == []

    def test_normal_case_untouched(self, monkeypatch):
        assert self._run(monkeypatch, _case("2222222"), ["field"]) == []

    @pytest.mark.parametrize(
        "error", [JIRAError("boom"), ConnectionError("network down")]
    )
    def test_label_failure_does_not_block_reopen(self, monkeypatch, error):
        def fail(fields):
            raise error

        self._run(monkeypatch, _case("1111111"), ["field"], update=fail)


def test_saved_search_stores_account_number(monkeypatch):
    node = {
        "CaseNumber__c": {"value": "01234567"},
        "Account_Number__c": {"value": "1111111"},
        "RedHatSupportAccount": {"Name": {"value": "ACME"}},
        "Status": {"value": "Waiting on Red Hat"},
        "Priority": {"value": "3 (Normal)"},
        "Product": {"Name": {"value": "OpenShift 4.16"}},
        "Subject": {"value": "broken"},
        "CreatedDate": {"value": "2026-01-01T00:00:00.000Z"},
        "LastModifiedDate": {"value": "2026-01-02T00:00:00.000Z"},
    }
    page = {
        "data": {
            "redhat_support_uiapi": {
                "query": {
                    "RedHatSupportCase": {
                        "totalCount": 1,
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "edges": [{"node": node}],
                    }
                }
            }
        }
    }
    monkeypatch.setattr(cache, "make_graphql_headers", lambda token: {})
    monkeypatch.setattr(cache, "graphql_post", lambda *a, **k: page)
    cfg = {"graphql_api": "x", "saved_search": {"account_branches": []}}

    (entry,) = cache.fetch_saved_search_cases(cfg, "tok")

    assert entry["account_number"] == "1111111"


class TestTableFilter:
    """The table views hide LEVEL4 cards unless ?level4=show is set."""

    @pytest.fixture
    def ui(self):
        pytest.importorskip("flask")
        pytest.importorskip("onelogin")
        from t5gweb import ui

        return ui

    CARDS = {
        "K-1": {"labels": ["field", LEVEL4_LABEL]},
        "K-2": {"labels": ["field"]},
    }

    def test_hidden_by_default(self, ui):
        from flask import Flask

        with Flask(__name__).test_request_context("/table/?order=x"):
            cards, toggle = ui._filter_level4_cards(self.CARDS, LEVEL4_CFG)
        assert list(cards) == ["K-2"]
        assert toggle == {"shown": False, "url": "/table/?order=x&level4=show"}

    def test_other_values_still_hide(self, ui):
        from flask import Flask

        with Flask(__name__).test_request_context("/table/?level4=1"):
            cards, toggle = ui._filter_level4_cards(self.CARDS, LEVEL4_CFG)
        assert list(cards) == ["K-2"]
        assert toggle == {"shown": False, "url": "/table/?level4=show"}

    def test_shown_on_request(self, ui):
        from flask import Flask

        with Flask(__name__).test_request_context("/table/all?level4=show&order=x"):
            cards, toggle = ui._filter_level4_cards(self.CARDS, LEVEL4_CFG)
        assert list(cards) == ["K-1", "K-2"]
        assert toggle == {"shown": True, "url": "/table/all?order=x"}

    def test_feature_off_shows_labelled_cards(self, ui):
        from flask import Flask

        with Flask(__name__).test_request_context("/table/"):
            cards, toggle = ui._filter_level4_cards(self.CARDS, {"level4_accounts": []})
        assert list(cards) == ["K-1", "K-2"]
        assert toggle is None
