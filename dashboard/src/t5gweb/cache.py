"""cache.py: caching functions for the t5gweb"""

import datetime
import json
import logging
import os
import re
import time
import xmlrpc

import bugzilla
from dateutil import parser as date_parser
from jira.exceptions import JIRAError

from t5gweb import libtelco5g
from t5gweb.database import (
    PgError,
    comment_watermarks_postgres,
    load_cases_postgres,
    load_comments_postgres,
    load_jira_card_postgres,
    load_open_cases_postgres,
)
from t5gweb.database.operations import (
    get_unannounced_daily_list_cards,
    set_daily_list_notified,
)
from t5gweb.graphql import graphql_post, make_graphql_headers
from t5gweb.utils import (
    LEVEL4_LABEL,
    chunked,
    find_team_member,
    format_comment,
    format_date,
    int_or_none,
    is_level4_card,
    is_support_case_number,
    severity_label,
    severity_text,
    slack_dm,
    uiapi_comment_to_dict,
    unescape_api_text,
)

# JIRA label that puts a case on the daily call list.
DAILY_LIST_LABEL = "Daily_Telco_OCP"

# Redis flag saying the announcer has already seen the board. Without it the
# first sync after a deploy would read the whole standing list as freshly
# tagged and announce it at once; it is adopted silently instead. Clearing
# Redis repeats that adoption, erring towards a missed tagging, not spam.
DAILY_LIST_INIT_KEY = "daily_list_announcer_initialized"

# Selection query. Account name is pulled inline via the
# RedHatSupportAccount parent relationship so no separate /v1/accounts/{ref}
# lookup is needed. This light query carries every field the case-assignment
# path needs (account, severity, status, subject, product, dates), so get_cases
# builds the projection straight from it. The richer fields (description, tags,
# ...) are left blank/placeholder here; group name and comments are fetched
# separately by get_case_details.
GRAPHQL_SAVED_SEARCH_QUERY = """
query SavedSearch($where: RedHatSupportCase_Filter, $after: String) {
  redhat_support_uiapi { query {
    RedHatSupportCase(where: $where, first: 100, after: $after,
                      orderBy: { LastModifiedDate: { order: DESC } }) {
      totalCount
      pageInfo { hasNextPage endCursor }
      edges { node {
        CaseNumber__c { value }
        Account_Number__c { value }
        RedHatSupportAccount { Name { value } }
        Status { value }
        Priority { value }
        Product { Name { value } }
        Subject { value }
        CreatedDate { value }
        LastModifiedDate { value }
      } }
    }
  } }
}
"""

# Canonical timestamp form the downstream code expects (utils.format_date and
# libtelco5g._is_old_case both strptime this exact pattern). The UIAPI selection
# query returns fractional-second timestamps ("2026-09-03T12:36:12.000Z"), so
# normalize to this form at ingest to preserve the stored contract.
_CANONICAL_TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

# Issue property maintained by the SFDC case-linking app. Holds the linked case
# numbers as a space separated string, in plaintext - unlike the matching
# customfield_10979, which is encrypted at rest and only readable through
# renderedFields.
SFDC_CASES_PROPERTY = "sfdc-cases-links"

GRAPHQL_CASE_DETAIL_UIAPI_QUERY = """
query CaseDetailUIAPI($where: RedHatSupportCase_Filter, $after: String) {
  redhat_support_uiapi { query {
    RedHatSupportCase(where: $where, first: 100, after: $after) {
      pageInfo { hasNextPage endCursor }
      edges { node {
        CaseNumber__c { value }
        Group__r { Name { value } }
      } }
    }
  } }
}
"""

# Comments are sourced from the top-level RedHatSupportCaseComment__c object
# (filtered by Case__r.CaseNumber__c), NOT the RedHatSupportCase.CaseComments
# nested connection -- that connection comes back empty, whereas this object
# returns the authoritative Body__c / Visibility__c / author-type fields.
GRAPHQL_CASE_COMMENTS_UIAPI_QUERY = """
query CaseCommentsUIAPI($where: RedHatSupportCaseComment__c_Filter, $after: String) {
  redhat_support_uiapi { query {
    RedHatSupportCaseComment__c(where: $where, first: 100, after: $after,
                                orderBy: { CreatedDate: { order: DESC } }) {
      pageInfo { hasNextPage endCursor }
      edges { node {
        Case__r { CaseNumber__c { value } }
        Body__c { value }
        CreatedBy { Name { value } }
        CreatedDate { value }
        Visibility__c { value }
        IsCustomer__c { value }
        IsAssociate__c { value }
      } }
    }
  } }
}
"""

# Confirms whether a case that dropped out of the open saved-search is genuinely
# closed (vs. merely pushed past max_portal_results). Reads IsClosed/ClosedDate
# straight from the authoritative RedHatSupportCase object, batched by case number
# like the detail query. The carried-forward projection comes from Redis/Postgres,
# so this only needs the closure verdict and its timestamps - not the full case
# projection.
GRAPHQL_CASE_PROJECTION_UIAPI_QUERY = """
query CaseProjectionUIAPI($where: RedHatSupportCase_Filter, $after: String) {
  redhat_support_uiapi { query {
    RedHatSupportCase(where: $where, first: 100, after: $after) {
      pageInfo { hasNextPage endCursor }
      edges { node {
        CaseNumber__c { value }
        Account_Number__c { value }
        RedHatSupportAccount { Name { value } }
        Status { value }
        Priority { value }
        Product { Name { value } }
        Subject { value }
        CreatedDate { value }
        LastModifiedDate { value }
        IsClosed { value }
        ClosedDate { value }
      } }
    }
  } }
}
"""

GRAPHQL_CASE_CLOSURE_UIAPI_QUERY = """
query CaseClosureUIAPI($where: RedHatSupportCase_Filter, $after: String) {
  redhat_support_uiapi { query {
    RedHatSupportCase(where: $where, first: 100, after: $after) {
      pageInfo { hasNextPage endCursor }
      edges { node {
        CaseNumber__c { value }
        IsClosed { value }
        ClosedDate { value }
        Status { value }
        LastModifiedDate { value }
      } }
    }
  } }
}
"""

# Cases per detail request. The UIAPI object accepts CaseNumber__c: { in: [...] },
# so open cases are fetched in batches (one request per chunk, plus paging) rather
# than one round-trip per case. 100 matches the query's first:100 page size, so a
# full chunk comes back in a single page.
_CASE_DETAIL_CHUNK_SIZE = 100

# Placeholder for projection fields the light saved-search query does not carry.
# get_case_details (or a future per-case backfill queue) replaces the real value;
# until then the card/dashboard shows this rather than an empty string.
_PENDING_VALUE = "In progress - details not yet synced"


# t5gweb.organize_cards only has {"Waiting on Red Hat", "Waiting on Customer",
# "Closed"} columns and KeyErrors on anything else, so collapse the whole Status
# picklist to those three buckets at ingest: closed -> "Closed", any customer-side
# wait -> "Waiting on Customer", everything else (Red Hat is the active party) ->
# "Waiting on Red Hat".
def remap_case_status(status):
    """Collapse a GraphQL case status into a display bucket.

    Args:
        status(str): the Status value returned by the GraphQL API.

    Returns:
        str: one of "Closed", "Waiting on Customer", or "Waiting on Red Hat".
            An empty/missing status defaults to "Waiting on Red Hat" so the
            table view never KeyErrors.
    """
    lowered = (status or "").lower()
    if "closed" in lowered:
        return "Closed"
    if "customer" in lowered:
        return "Waiting on Customer"
    return "Waiting on Red Hat"


def normalize_timestamp(value):
    """Coerce an API timestamp to the canonical ``%Y-%m-%dT%H:%M:%SZ`` form.

    The GraphQL UIAPI selection returns timestamps with a fractional-second part
    (``.000Z``) that ``utils.format_date`` / ``_is_old_case`` cannot parse.
    Parse leniently and reformat; return the value unchanged if it is empty or
    cannot be parsed (so a bad value surfaces later rather than crashing ingest).

    Args:
        value: the raw timestamp string (or None).

    Returns:
        str or None: the normalized timestamp, or the original value.
    """
    if not value:
        return value
    try:
        return date_parser.parse(value).strftime(_CANONICAL_TS_FORMAT)
    except (ValueError, TypeError):
        return value


def build_where(saved_search, open_only=True):
    """Build the GraphQL ``where`` filter from the saved-search config.

    The filter is ``OR(subject-contains block, each account branch)``, each
    branch being ``Account_Number__c IN (...)`` optionally AND-ed with the
    product block when the branch sets ``product: true``. When ``open_only`` is
    set the whole OR is AND-ed with ``IsClosed: {eq: false}``.

    Args:
        saved_search: dict with ``products``, ``subject_contains`` and
            ``account_branches`` keys (see cfg/sample.env).
        open_only: when True, restrict to non-closed cases.

    Returns:
        dict: the GraphQL ``where`` filter object.
    """
    products = saved_search.get("products", [])
    subject_contains = saved_search.get("subject_contains", [])
    product_block = (
        {"or": [{"Product": {"Name": {"like": f"%{p}%"}}} for p in products]}
        if products
        else None
    )

    branches = []
    if subject_contains:
        branches.append(
            {"or": [{"Subject": {"like": f"%{s}%"}} for s in subject_contains]}
        )
    for branch in saved_search.get("account_branches", []):
        accounts = branch["accounts"]
        if len(accounts) == 1:
            account_block = {"Account_Number__c": {"eq": accounts[0]}}
        else:
            account_block = {"Account_Number__c": {"in": list(accounts)}}
        if branch.get("product") and product_block:
            branches.append({"and": [account_block, product_block]})
        else:
            branches.append(account_block)

    where = {"or": branches}
    if open_only:
        where = {"and": [{"IsClosed": {"eq": False}}, where]}
    return where


def fetch_saved_search_cases(cfg, token, limit=None):
    """Select the telco case set via the Red Hat GraphQL saved-search.

    Cursor-pages the account+product+subject query and
    returns the light case nodes; each is populated with the detail endpoint
    later to build the full projection. The query is ordered by
    ``LastModifiedDate DESC``, so when ``limit`` is set the returned list is the
    ``limit`` most-recently-modified matches.

    Args:
        cfg: configuration dictionary (needs ``graphql_api`` and
            ``saved_search``).
        token: a valid bearer access token.
        limit: maximum number of cases to return; ``None``/``0`` means no cap.

    Returns:
        list: dicts with the light projection fields (``caseNumber``, ``account``,
            ``account_number``, ``severity``, ``status``, ``problem``,
            ``product``, ``createdate``, ``last_update``) - everything the
            case-assignment path needs.
    """
    url = cfg["graphql_api"]
    headers = make_graphql_headers(token)
    where = build_where(cfg["saved_search"])

    cases = []
    after = None
    total = None
    while True:
        data = graphql_post(
            url, headers, GRAPHQL_SAVED_SEARCH_QUERY, {"where": where, "after": after}
        )
        conn = data["data"]["redhat_support_uiapi"]["query"]["RedHatSupportCase"]
        total = conn["totalCount"]
        for edge in conn["edges"]:
            node = edge["node"]
            account = ((node.get("RedHatSupportAccount") or {}).get("Name") or {}).get(
                "value"
            )
            product = ((node.get("Product") or {}).get("Name") or {}).get("value")
            cases.append(
                {
                    "caseNumber": node["CaseNumber__c"]["value"],
                    "account": unescape_api_text(account),
                    "account_number": (node.get("Account_Number__c") or {}).get(
                        "value"
                    ),
                    "severity": (node.get("Priority") or {}).get("value"),
                    "status": (node.get("Status") or {}).get("value"),
                    "problem": unescape_api_text(
                        (node.get("Subject") or {}).get("value")
                    ),
                    "product": unescape_api_text(product),
                    "createdate": (node.get("CreatedDate") or {}).get("value"),
                    "last_update": (node.get("LastModifiedDate") or {}).get("value"),
                }
            )
        page_info = conn["pageInfo"]
        if limit and len(cases) >= limit:
            cases = cases[:limit]
            break
        if not page_info["hasNextPage"]:
            break
        after = page_info["endCursor"]

    logging.warning(
        "GraphQL saved-search matched %s cases (totalCount=%s, limit=%s)",
        len(cases),
        total,
        limit,
    )
    return cases


def _fetch_uiapi_by_case_number(cfg, token, query, case_numbers, parse_node, what):
    """Run a UIAPI ``RedHatSupportCase`` query batched by case number.

    Shared skeleton for the per-case UIAPI fetches: chunk ``case_numbers`` into
    ``CaseNumber__c: { in: <chunk> }`` filters, cursor-page each chunk, refresh
    the access token once on error and retry, and skip a chunk that still fails
    rather than aborting the whole pass. ``parse_node(node)`` turns a result node
    into the stored value; results are keyed by case number.

    Args:
        cfg: configuration dictionary (needs ``graphql_api`` and
            ``offline_token``).
        token: a valid bearer access token.
        query: the GraphQL query string to run.
        case_numbers: list of case numbers to fetch.
        parse_node: callable mapping a result node to its stored value.
        what: short label used in log messages (e.g. ``"case details"``).

    Returns:
        dict: case number -> ``parse_node(node)``. Cases with no returned node
            are omitted.
    """
    url = cfg["graphql_api"]
    headers = make_graphql_headers(token)
    results = {}

    for chunk in chunked(case_numbers, _CASE_DETAIL_CHUNK_SIZE):
        after = None
        while True:
            variables = {"where": {"CaseNumber__c": {"in": chunk}}, "after": after}
            try:
                data = graphql_post(url, headers, query, variables)
            except RuntimeError as exc:
                # Refresh the token once and retry this page; drop the chunk if it
                # still fails so one bad batch does not abort the whole pass.
                logging.warning("re-authenticating after %s error: %s", what, exc)
                try:
                    headers = make_graphql_headers(
                        libtelco5g.get_token(cfg["offline_token"])
                    )
                    data = graphql_post(url, headers, query, variables)
                except Exception as exc2:
                    logging.warning(
                        "could not fetch %s for chunk %s: %s", what, chunk, exc2
                    )
                    break

            conn = data["data"]["redhat_support_uiapi"]["query"]["RedHatSupportCase"]
            for edge in conn["edges"]:
                node = edge["node"]
                case_number = (node.get("CaseNumber__c") or {}).get("value")
                if case_number:
                    results[case_number] = parse_node(node)

            page_info = conn["pageInfo"]
            if not page_info["hasNextPage"]:
                break
            after = page_info["endCursor"]

    return results


def fetch_case_details_uiapi(cfg, token, case_numbers):
    """Fetch group name and comments for open cases from the UIAPI object.

    Args:
        cfg: configuration dictionary (needs ``graphql_api`` and
            ``offline_token``).
        token: a valid bearer access token.
        case_numbers: list of open case numbers to fetch.

    Returns:
        dict: case number -> ``{"group_name": str|None, "comments": [dict, ...]}``.
            Cases with no returned node are omitted.
    """

    def parse(node):
        group_name = ((node.get("Group__r") or {}).get("Name") or {}).get("value")
        return {"group_name": group_name, "comments": []}

    details = _fetch_uiapi_by_case_number(
        cfg, token, GRAPHQL_CASE_DETAIL_UIAPI_QUERY, case_numbers, parse, "case details"
    )

    # Comments come from the RedHatSupportCaseComment__c object, not the (empty)
    # RedHatSupportCase.CaseComments nested connection. Fetch them separately and
    # merge.
    comments_by_case = _fetch_case_comments_uiapi(cfg, token, list(details.keys()))
    for case_number, comments in comments_by_case.items():
        if case_number in details:
            details[case_number]["comments"] = comments

    return details


def fetch_case_closure_uiapi(cfg, token, case_numbers):
    """Fetch the closure verdict (IsClosed / ClosedDate) for the given cases.

    Used by ``merge_closed_cases`` to confirm whether a case that dropped out of
    the open saved-search is genuinely closed (vs. merely pushed past the result
    cap).

    Args:
        cfg: configuration dictionary (needs ``graphql_api`` and
            ``offline_token``).
        token: a valid bearer access token.
        case_numbers: list of case numbers to check.

    Returns:
        dict: case number -> ``{"is_closed": bool, "closeddate": str|None,
            "status": str|None, "last_update": str|None}``. Cases with no returned
            node are omitted.
    """

    def parse(node):
        return {
            "is_closed": bool((node.get("IsClosed") or {}).get("value")),
            "closeddate": (node.get("ClosedDate") or {}).get("value"),
            "status": (node.get("Status") or {}).get("value"),
            "last_update": (node.get("LastModifiedDate") or {}).get("value"),
        }

    return _fetch_uiapi_by_case_number(
        cfg, token, GRAPHQL_CASE_CLOSURE_UIAPI_QUERY, case_numbers, parse, "closure"
    )


def fetch_case_projection_uiapi(cfg, token, case_numbers):
    """Fetch the full light projection for arbitrary cases (open or closed).

    Unlike the saved-search (open-only) this queries the UIAPI object directly by
    case number, so it works for closed cases too. Used by
    ``backfill_tracked_cases`` to rebuild a projection for a tracked case that has
    no stored copy anywhere. Carries the same fields ``get_cases`` builds, plus
    the closure verdict (``is_closed`` / ``closeddate``) so the caller can mark it.

    Args:
        cfg: configuration dictionary (needs ``graphql_api`` and
            ``offline_token``).
        token: a valid bearer access token.
        case_numbers: list of case numbers to fetch.

    Returns:
        dict: case number -> projection dict (``account``, ``account_number``,
            ``severity``, ``status``, ``problem``, ``product``, ``createdate``,
            ``last_update``,
            ``is_closed``, ``closeddate``). Cases with no returned node are omitted.
    """

    def parse(node):
        account = ((node.get("RedHatSupportAccount") or {}).get("Name") or {}).get(
            "value"
        )
        product = ((node.get("Product") or {}).get("Name") or {}).get("value")
        return {
            "account": unescape_api_text(account),
            "account_number": (node.get("Account_Number__c") or {}).get("value"),
            "severity": (node.get("Priority") or {}).get("value"),
            "status": (node.get("Status") or {}).get("value"),
            "problem": unescape_api_text((node.get("Subject") or {}).get("value")),
            "product": unescape_api_text(product),
            "createdate": (node.get("CreatedDate") or {}).get("value"),
            "last_update": (node.get("LastModifiedDate") or {}).get("value"),
            "is_closed": bool((node.get("IsClosed") or {}).get("value")),
            "closeddate": (node.get("ClosedDate") or {}).get("value"),
        }

    return _fetch_uiapi_by_case_number(
        cfg,
        token,
        GRAPHQL_CASE_PROJECTION_UIAPI_QUERY,
        case_numbers,
        parse,
        "case projection",
    )


def _ensure_closeddate(entry):
    """Guarantee a closed-case projection carries a ``closeddate``.

    ``generate_stats`` reads ``data["closeddate"]`` directly on every case whose
    status is "Closed", so a carried-forward closed case missing the key (e.g.
    one closed before this feature existed) would KeyError. Fall back to the last
    update, then the create date. Mutates and returns ``entry``.
    """
    if not entry.get("closeddate"):
        entry["closeddate"] = entry.get("last_update") or entry.get("createdate")
    return entry


def merge_closed_cases(cfg, token, cases):
    """Keep previously-known cases that dropped out of the open saved-search.

    ``get_cases`` rebuilds ``cases`` from the open-only saved-search and then
    overwrites the Redis cache wholesale, so a case that leaves the open result -
    because it closed (the common path) or, rarely, because it fell past
    ``max_portal_results`` - would silently vanish from the dashboard.

    The universe of previously-known cases is PostgreSQL (the durable source of
    truth, so a case Redis has already lost is still carried forward) overlaid
    with the Redis ``cases`` cache (fresher, full-fidelity projections win where
    both hold a case). Every dropped case therefore has a stored projection to
    carry forward - no rebuild from GraphQL. The genuinely closed ones are marked
    "Closed" with their real ClosedDate; still-open or unverifiable ones carry
    forward unchanged so history is never lost. Mutates ``cases`` in place.

    Args:
        cfg: configuration dictionary.
        token: a valid bearer access token (reused for the closure query).
        cases: the freshly selected open-case projection, keyed by case number.

    Returns:
        None. ``cases`` is updated in place.
    """
    # redis_get already JSON-decodes, returning a dict (or {} when the key is
    # missing or Redis is unreachable). PostgreSQL supplies the durable universe
    # of not-yet-closed cases (already-closed ones are excluded to keep the
    # closure query bounded); Redis overlays it so fresher projections win.
    try:
        pg_prior = load_open_cases_postgres()
    except PgError:
        # PostgreSQL is unreachable or the query failed; fall back to the Redis
        # universe alone rather than losing the whole merge step.
        pg_prior = {}
    prior = {**pg_prior, **(libtelco5g.redis_get("cases") or {})}

    # The selection above drops non-support records (EN-* escalation
    # notifications), but both halves of the prior universe still hold the ones
    # stored before that filter existed. Carrying them forward would re-add them
    # to the cache on every run - and because case(id) 404s on them they can
    # never be verified closed, so they would stay "open" indefinitely and
    # sync_portal_to_jira would keep turning them into JIRA cards.
    prior = {
        case: entry for case, entry in prior.items() if is_support_case_number(case)
    }

    dropped = [case for case in prior if case not in cases]
    if not dropped:
        return

    # A projection that went through PostgreSQL lost the severity label ("3"
    # rather than "3 (Medium)"). Those values are also already sitting in the
    # Redis cache, which wins over PostgreSQL above and is rewritten at the end
    # of the sync - so without repairing them here they would carry themselves
    # forward indefinitely.
    for case in dropped:
        prior[case]["severity"] = severity_text(prior[case].get("severity"))

    # Already-closed cases carry forward unchanged (no re-verification); the rest
    # are verified against GraphQL.
    to_verify = []
    for case in dropped:
        entry = prior[case]
        if entry.get("status") == "Closed":
            cases[case] = _ensure_closeddate(entry)
        else:
            to_verify.append(case)

    if not to_verify:
        return

    try:
        closure = fetch_case_closure_uiapi(cfg, token, to_verify)
    except Exception as e:
        # Keep the prior entries untouched on a verification failure rather than
        # dropping them; the next run retries.
        logging.error("failed to verify closure for dropped cases: %s", e)
        closure = {}

    newly_closed = 0
    for case in to_verify:
        entry = prior[case]
        info = closure.get(case)
        if info and info.get("is_closed"):
            entry["status"] = "Closed"
            if info.get("last_update"):
                entry["last_update"] = normalize_timestamp(info["last_update"])
            entry["closeddate"] = (
                normalize_timestamp(info.get("closeddate"))
                or entry.get("last_update")
                or entry.get("createdate")
            )
            newly_closed += 1
        # else: still open (dropped past the result cap) or unverifiable - carry
        # the prior projection forward unchanged so it is not lost.
        cases[case] = entry

    logging.warning(
        "carried forward %s dropped cases (%s newly marked closed)",
        len(dropped),
        newly_closed,
    )


def backfill_tracked_cases(cfg, token, cases, tracked_case_numbers):
    """Add tracked cases (those with a JIRA card) that have no projection anywhere.

    ``merge_closed_cases`` can only carry forward a case that was already in the
    Redis/Postgres universe. A case that closed *before* it was ever synced as open
    has no stored projection - only a live JIRA card - so ``get_cards`` discards
    its card ("card isn't associated with a case") and the dashboard never shows
    it. The authoritative set of tracked cases is the JIRA card list itself (the
    Postgres ``jira_cards`` table only holds cards that already had a case, so it
    cannot surface these). For each tracked case still missing from ``cases``,
    fetch the full projection by case number from the UIAPI (which, unlike the
    open-only saved-search, returns closed cases), mark the closed ones "Closed"
    with their real ClosedDate, and add them so the card survives. Mutates
    ``cases`` in place.

    Args:
        cfg: configuration dictionary.
        token: a valid bearer access token (reused for the projection query).
        cases: the case projection built so far, keyed by case number.
        tracked_case_numbers: iterable of case numbers taken from the live JIRA
            card list.

    Returns:
        list[str]: the case numbers that were backfilled (so the caller can
            persist just those). Empty if nothing was missing or the fetch failed.
    """
    # Skip non-support records (EN-*). While a card wrongly created against one
    # still exists it stays in the tracked set, and case(id) 404s on it, so it
    # would be re-fetched and fail on every single run.
    missing = [
        case
        for case in set(tracked_case_numbers)
        if case not in cases and is_support_case_number(case)
    ]
    if not missing:
        return []

    try:
        projections = fetch_case_projection_uiapi(cfg, token, missing)
    except Exception as e:
        # A backfill failure must not break the card refresh; the cases already
        # built are kept and the next run retries the still-missing ones.
        logging.error("failed to backfill tracked cases: %s", e)
        return []

    added = []
    closed = 0
    for case, proj in projections.items():
        entry = {
            "owner": None,
            "severity": proj["severity"],
            "account": proj["account"],
            "account_number": proj.get("account_number"),
            "problem": proj["problem"],
            "status": remap_case_status(proj["status"]),
            "createdate": normalize_timestamp(proj["createdate"]),
            "last_update": normalize_timestamp(proj["last_update"]),
            "description": _PENDING_VALUE,
            "product": proj["product"],
            "product_version": None,
        }
        if proj["is_closed"]:
            entry["status"] = "Closed"
            entry["closeddate"] = (
                normalize_timestamp(proj["closeddate"])
                or entry["last_update"]
                or entry["createdate"]
            )
            closed += 1
        cases[case] = entry
        added.append(case)

    logging.warning(
        "backfilled %s tracked cases missing a projection (%s closed)",
        len(added),
        closed,
    )
    return added


def backfill_level4_labels(cfg, apply=False):
    """Add the LEVEL4 label to existing cards of LEVEL-4 accounts.

    One-time migration for cards created before the LEVEL4 label existed;
    new cards get it at creation. Cases whose cached projection has no
    ``account_number`` (carried forward from before it was stored) get it
    fetched from the UIAPI first, so their cards are not silently skipped.
    Dry run unless ``apply`` is True. Applied labels are also patched into the
    Redis cards cache so the table view hides the cards right away.

    Args:
        cfg: Configuration dictionary (JIRA/API settings and ``level4_accounts``)
        apply: whether to actually update the JIRA cards

    Returns:
        dict: card key -> case number, for the cards that (would) get the label
    """
    cases = dict(libtelco5g.redis_get("cases"))
    cards = libtelco5g.redis_get("cards")

    missing = libtelco5g.cases_missing_account_number(cases, cards)
    if missing:
        logging.warning("fetching account numbers for %s cases", len(missing))
        try:
            token = libtelco5g.get_token(cfg.get("offline_token"))
            projections = fetch_case_projection_uiapi(cfg, token, missing)
        except Exception as e:
            logging.error("failed to fetch account numbers: %s", e)
            projections = {}
        for case, proj in projections.items():
            cases[case] = {
                **(cases.get(case) or {}),
                "account_number": proj.get("account_number"),
            }
        unresolved = [case for case in missing if case not in projections]
        if unresolved:
            logging.warning(
                "no account number for %s cases, their cards are skipped: %s",
                len(unresolved),
                unresolved,
            )

    to_label = libtelco5g.find_level4_backfill_cards(cfg, cases, cards)
    if not apply or not to_label:
        return to_label

    if os.getenv("READ_ONLY", "false") == "true":
        logging.warning("ReadOnly mode is active - not labelling cards")
        return {}

    labelled = libtelco5g.add_level4_label(cfg, to_label)
    if labelled:
        # Re-read so a card refresh that finished meanwhile isn't reverted.
        fresh = libtelco5g.redis_get("cards")
        for card in labelled:
            if card in fresh and not is_level4_card(fresh[card]):
                fresh[card]["labels"] = list(fresh[card].get("labels") or []) + [
                    LEVEL4_LABEL
                ]
        libtelco5g.redis_set("cards", json.dumps(fresh))
    return labelled


def _fetch_case_comments_uiapi(cfg, token, case_numbers):
    """Fetch portal comments for cases via RedHatSupportCaseComment__c.

    The RedHatSupportCase.CaseComments nested connection returns empty, so
    comments are queried wholesale from the top-level comment object, filtered by
    Case__r.CaseNumber__c and batched like the detail query.

    Comments already stored in PostgreSQL are not re-fetched: cases that have
    stored comments are swept with a ``CreatedDate`` floor (the oldest of their
    newest-stored timestamps), while cases with none are swept in full. Without
    that floor every run re-reads the complete history of every open case - one
    page per 100 comments, i.e. hundreds of sequential requests against an API
    whose real limit is WAF throttling. The floor is best-effort: if the API
    rejects the filter, the sweep falls back to the unfiltered query.

    Args:
        cfg: Configuration dict (API endpoint + offline token for re-auth).
        token: a valid bearer access token.
        case_numbers: Case numbers to fetch comments for.

    Returns:
        dict: case number -> list of comment dicts (see uiapi_comment_to_dict).
            Cases with no new comments are omitted.
    """
    case_numbers = list(case_numbers)
    try:
        watermarks = comment_watermarks_postgres(case_numbers)
    except Exception as e:
        # No watermarks available (PostgreSQL down, or not reachable from this
        # process) - fall back to fetching everything.
        logging.warning("comment watermarks unavailable, full fetch: %s", e)
        watermarks = {}

    unknown = [case for case in case_numbers if case not in watermarks]
    # One floor per chunk, and the chunk's own oldest watermark at that - so
    # sort by watermark first. A single floor over all known cases would
    # collapse to the oldest one (there is always a quiet case whose last
    # comment is months old) and re-read almost everything anyway.
    known = sorted(
        (case for case in case_numbers if case in watermarks),
        key=lambda case: watermarks[case],
    )

    comments_by_case = {}
    state = {"headers": make_graphql_headers(token), "floor_rejected": False}
    # Cases with nothing stored need their full history; the rest only need
    # what arrived since their own watermark.
    _sweep_case_comments(cfg, state, unknown, None, comments_by_case)
    _sweep_case_comments(cfg, state, known, watermarks, comments_by_case)
    return comments_by_case


def _sweep_case_comments(cfg, state, case_numbers, watermarks, comments_by_case):
    """Page the comment object for ``case_numbers``, into ``comments_by_case``.

    Args:
        cfg: configuration dictionary (needs ``graphql_api`` / ``offline_token``).
        state: mutable dict carrying the current ``headers`` and whether the API
            has already rejected the ``CreatedDate`` floor (so the remaining
            chunks stop sending it).
        case_numbers: case numbers to sweep.
        watermarks: newest stored comment per case, used to floor each chunk at
            its own oldest watermark, or None to fetch full histories.
        comments_by_case: result dict, appended to in place.

    Returns:
        None.
    """
    url = cfg["graphql_api"]

    for chunk in chunked(case_numbers, _CASE_DETAIL_CHUNK_SIZE):
        since = min(watermarks[case] for case in chunk) if watermarks else None
        after = None
        # Collect per chunk, not straight into the result: dropping the floor
        # restarts the chunk from its first page, and pages already read would
        # otherwise be appended a second time (load_comments_postgres cannot
        # catch that - its de-dup query does not see the un-flushed inserts).
        collected = {}
        while True:
            variables = {
                "where": _comment_where(
                    chunk, None if state["floor_rejected"] else since
                ),
                "after": after,
            }
            try:
                data = graphql_post(
                    url,
                    state["headers"],
                    GRAPHQL_CASE_COMMENTS_UIAPI_QUERY,
                    variables,
                )
            except RuntimeError as exc:
                # Refresh the token once and retry; drop the chunk if it still
                # fails so one bad batch does not abort the whole pass.
                logging.warning("re-authenticating after comment error: %s", exc)
                try:
                    state["headers"] = make_graphql_headers(
                        libtelco5g.get_token(cfg["offline_token"])
                    )
                    data = graphql_post(
                        url,
                        state["headers"],
                        GRAPHQL_CASE_COMMENTS_UIAPI_QUERY,
                        variables,
                    )
                except Exception as exc2:
                    if (
                        since is not None
                        and not state["floor_rejected"]
                        and _is_filter_rejection(exc2)
                    ):
                        # The API refused the floor itself; redo this chunk
                        # (and every later one) unfiltered rather than losing
                        # the comments.
                        logging.warning(
                            "comment query rejected with a CreatedDate floor "
                            "(%s); retrying without it",
                            exc2,
                        )
                        state["floor_rejected"] = True
                        after = None
                        collected = {}
                        continue
                    logging.warning(
                        "could not fetch comments for chunk %s: %s", chunk, exc2
                    )
                    break

            conn = data["data"]["redhat_support_uiapi"]["query"][
                "RedHatSupportCaseComment__c"
            ]
            for edge in conn["edges"]:
                node = edge["node"]
                case_number = (
                    (node.get("Case__r") or {}).get("CaseNumber__c") or {}
                ).get("value")
                if not case_number:
                    continue
                collected.setdefault(case_number, []).append(
                    uiapi_comment_to_dict(node)
                )

            page_info = conn["pageInfo"]
            if not page_info["hasNextPage"]:
                break
            after = page_info["endCursor"]

        for case_number, comments in collected.items():
            comments_by_case.setdefault(case_number, []).extend(comments)


def _comment_where(chunk, since):
    """Build the comment query filter for a chunk, optionally floored by date.

    ``gte`` takes a ``RedHatSupportDateTimeInput``, i.e. ``{"value": <ISO Z>}``
    and not a bare string - passing the string is rejected with
    ``VALIDATION_INVALID_TYPE_VARIABLE``. ``_CANONICAL_TS_FORMAT`` already emits
    the trailing Z the API insists on.
    """
    case_filter = {"Case__r": {"CaseNumber__c": {"in": chunk}}}
    if since is None:
        return case_filter
    floor = since.strftime(_CANONICAL_TS_FORMAT)
    return {"and": [case_filter, {"CreatedDate": {"gte": {"value": floor}}}]}


# A rejected CreatedDate floor is a GraphQL validation error naming the field
# (or its input type) we added; a 403/WAF throttle, a connection reset, or any
# other validation error that merely mentions $where is not. Only the former
# means "this API cannot do the floor" - dropping it for anything else re-reads
# every comment of every case, and the flag is sticky for the whole run.
_FILTER_REJECTION_MARKERS = ("createddate", "datetimeinput")


def _is_filter_rejection(exc):
    """True when the error looks like the API refusing the CreatedDate floor."""
    text = str(exc).lower()
    return any(marker in text for marker in _FILTER_REJECTION_MARKERS)


def get_cases(cfg):
    """Get cases from the Red Hat GraphQL saved-search and cache them

    Selects the telco case set with the GraphQL saved-search
    (account + product + subject), capped at
    ``max_portal_results`` most-recently-modified cases, and builds the case
    projection **straight from that one light query** - no per-case case(id)
    population. The light query already carries every field the case-assignment
    path needs (account, severity, status, subject, product, dates); the richer
    fields the light query cannot supply (description, tags, product_version,
    owner) are left blank / "in progress" placeholders. Results are stored in
    both PostgreSQL and Redis.

    Because the saved-search is open-only, previously-known cases that have since
    closed are no longer returned; ``merge_closed_cases`` carries them forward
    marked "Closed" (with their real close date) so they are retained for history
    rather than dropped by the Redis overwrite.

    Args:
        cfg: Configuration dictionary containing API credentials, the
            ``saved_search`` selection, and API endpoints

    Returns:
        None. Results are cached in Redis under the 'cases' key.
    """
    if not cfg.get("saved_search"):
        logging.error("no saved_search configured; skipping case selection")
        return

    token = libtelco5g.get_token(cfg["offline_token"])

    logging.warning("selecting cases via the GraphQL saved-search")
    start = time.time()
    # Cap the selection at max_portal_results. The saved-search is ordered
    # LastModifiedDate DESC, so this yields the N latest.
    limit = int_or_none(cfg.get("max_portal_results"))
    selected = fetch_saved_search_cases(cfg, token, limit=limit)

    cases = {}
    skipped = []
    for entry in selected:
        case = entry["caseNumber"]
        # Drop non-support records (e.g. EN-* escalation notifications) that the
        # saved search sometimes returns; they must never become JIRA cards.
        if not is_support_case_number(case):
            skipped.append(case)
            continue
        cases[case] = {
            # owner / tags / product_version / description are not carried by the
            # light saved-search query; leave them blank/placeholder.
            "owner": None,
            "severity": entry["severity"],
            "account": entry["account"],
            "account_number": entry.get("account_number"),
            "problem": entry["problem"],
            # remap the status before anything buckets on the string downstream.
            "status": remap_case_status(entry["status"]),
            "createdate": normalize_timestamp(entry["createdate"]),
            "last_update": normalize_timestamp(entry["last_update"]),
            "description": _PENDING_VALUE,
            # Product.Name from the UIAPI selection already includes the version
            # (unlike HydraCase, which splits them), so store it as-is.
            "product": entry["product"],
            "product_version": None,
        }

    if skipped:
        logging.warning(
            "skipped %s non-support records from saved search: %s",
            len(skipped),
            skipped,
        )

    # The saved-search is open-only, so a case that has closed since the last run
    # is now absent from `cases` and the Redis overwrite below would drop it.
    # Carry forward the previously-known cases instead, marking the genuinely
    # closed ones "Closed" so the dashboard keeps a history.
    merge_closed_cases(cfg, token, cases)

    end = time.time()
    logging.warning("selected %s cases in %s seconds", len(cases), end - start)

    try:
        load_cases_postgres(cases)
    except Exception as e:
        logging.error("Failed to load cases to Postgres: %s ", e)

    libtelco5g.redis_set("cases", json.dumps(cases))


def get_escalations(cfg, cases):
    """Get cases that have been escalated by querying the escalations JIRA board

    Args:
        cfg: generated by utils.set_cfg()
        cases: cases returned from portal API using the configured query

    Returns:
        list: case numbers linked to an open escalation card
    """
    if (
        cases is None
        or cfg["jira_escalations_project"] is None
        or cfg["jira_escalations_label"] is None
    ):
        return None

    logging.warning("getting escalated cases from JIRA")
    jira_conn = libtelco5g.jira_connection(cfg)
    max_cards = cfg["max_jira_results"]
    project = libtelco5g.get_project_id(jira_conn, cfg["jira_escalations_project"])
    escalations_label = cfg["jira_escalations_label"]
    jira_query = (
        f"project = {project.id} AND labels = "
        f'"{escalations_label}" AND status != "Closed"'
    )

    escalated_cards = jira_conn.search_issues(
        jira_query, 0, max_cards, fields=["key"], properties=SFDC_CASES_PROPERTY
    )
    escalations = []
    for card in escalated_cards:
        # One card can escalate several cases at once, so each case number has
        # to be listed on its own - callers test membership per case number.
        escalations.extend(_linked_case_numbers(card))
    return escalations


def announce_daily_list_tagging(jira_conn, card_list, cfg):
    """Comment on, and DM about, cards newly carrying ``DAILY_LIST_LABEL``.

    The sync runs hourly over the same board, so "newly" is tracked by a
    persisted mark (``jira_cards.daily_list_notified_at``) rather than by
    diffing the volatile Redis cache, which would re-announce the standing
    list whenever it was cleared. Losing the label clears the mark, so a later
    re-tagging is announced afresh. Commenting also makes the card visible in
    the table views, which drop cards that have no Jira comments.

    Posts nothing in READ_ONLY mode; logs rather than raises, so an
    announcement can never break the card sync. Returns counts of
    ``announced`` / ``adopted`` / ``cleared`` / ``slack_sent``.
    """
    result = {"announced": 0, "adopted": 0, "cleared": 0, "slack_sent": 0}
    if os.getenv("READ_ONLY", "false") == "true":
        logging.warning("READ_ONLY=true: not announcing daily-list taggings")
        return result

    tagged = {
        card.key: card
        for card in card_list
        if DAILY_LIST_LABEL in (getattr(card.fields, "labels", None) or [])
    }

    # A card that lost the label becomes eligible to be announced again later.
    untagged = [card.key for card in card_list if card.key not in tagged]
    result["cleared"] = set_daily_list_notified(untagged, notified=False)

    if not libtelco5g.redis_get(DAILY_LIST_INIT_KEY):
        # First run: adopt what is already tagged without announcing it, so
        # the standing list is not replayed at the team.
        result["adopted"] = set_daily_list_notified(list(tagged))
        libtelco5g.redis_set(DAILY_LIST_INIT_KEY, json.dumps(True))
        logging.warning(
            "daily-list announcer initialized; adopted %d card(s)", result["adopted"]
        )
        return result

    server = cfg.get("server", "").rstrip("/")
    for key in sorted(get_unannounced_daily_list_cards(tagged)):
        card = tagged[key]
        case_number = _card_case_number(card)
        case_ref = f"Case {case_number}" if case_number else "This case"
        try:
            jira_conn.add_comment(
                card,
                f"{case_ref} has been added to the daily call list "
                f"(`{DAILY_LIST_LABEL}`).\n\nPlease make sure this card carries "
                "an up-to-date status before the next daily call.",
            )
        except Exception as e:
            # Leave unmarked so the next sync retries rather than dropping it.
            logging.error("failed to comment the daily-list tagging on %s: %s", key, e)
            continue

        # Mark before Slack: the comment is what must not be duplicated on the
        # card, and a Slack failure should not cause it to be posted twice.
        set_daily_list_notified([key])
        result["announced"] += 1

        member = find_team_member(cfg, _get_assignee_info(card))
        if not member:
            logging.warning("%s: assignee not in the team config, no DM sent", key)
            continue
        dm = (
            f"*Added to the daily list*\n<{server}/browse/{key}|{key}> - "
            f"{getattr(card.fields, 'summary', '') or ''}\n{case_ref} is on the "
            "daily call list. Please make sure the card has an up-to-date "
            "status before the next daily call."
        )
        if slack_dm(cfg, member.get("slack_user"), dm):
            result["slack_sent"] += 1

    if result["announced"]:
        logging.warning(
            "announced %d new daily-list tagging(s), %d Slack DM(s) sent",
            result["announced"],
            result["slack_sent"],
        )
    return result


def get_cards(cfg, self=None, background=False):
    """Pull the latest information from the JIRA cards

    Retrieves all JIRA cards matching the configured query, processes each
    card to extract relevant information, and caches the results. Optionally
    supports background processing with progress updates.

    Args:
        cfg: Configuration dictionary containing JIRA connection parameters
            and query settings
        self: Optional Celery task instance for progress updates when running
            in background mode. Defaults to None.
        background: Boolean indicating whether to report progress updates for
            background processing. Defaults to False.

    Returns:
        dict: Dictionary with key 'cards cached' containing the count of
            cached cards
    """

    # Get cached data
    cached_data = _get_cached_data()
    cases, bugs, issues, escalations, details = cached_data

    # Get JIRA connection and card list
    jira_conn = libtelco5g.jira_connection(cfg)
    card_list = _get_jira_cards_list(cfg, jira_conn)

    # The card list is the authoritative set of tracked cases. Recover any whose
    # case is missing from the cache (closed before it was ever synced as open, so
    # it has no stored projection) - otherwise _build_card_data would discard the
    # card below. Persist the recovered cases so the retention chain keeps them and
    # later runs don't re-fetch.
    tracked = {cn for card in card_list if (cn := _card_case_number(card))}
    # Only reach for a token / the UIAPI when something is actually missing, so a
    # steady-state refresh (every tracked case already cached) stays offline.
    if any(case not in cases for case in tracked):
        token = libtelco5g.get_token(cfg["offline_token"])
        backfilled = backfill_tracked_cases(cfg, token, cases, tracked)
        if backfilled:
            libtelco5g.redis_set("cases", json.dumps(cases))
            try:
                load_cases_postgres({case: cases[case] for case in backfilled})
            except Exception as e:
                logging.error("Failed to persist backfilled cases: %s", e)

    # Process each card
    jira_cards = {}
    time_now = datetime.datetime.now(datetime.timezone.utc)

    for index, card in enumerate(card_list):
        if background:
            _update_progress(self, index, len(card_list))

        try:
            card_data = _build_card_data(
                card,
                cases,
                bugs,
                issues,
                escalations,
                details,
                time_now,
                cfg,
            )
            if card_data:
                jira_cards[card.key] = card_data
                load_jira_card_postgres(cases, card_data["case_number"], card)

        except Exception as e:
            logging.warning("Error processing card %s: %s", card, str(e))
            continue

    # After the loop, so every card row is persisted first: the announcer only
    # considers cards it can record a mark against. Must not fail the sync.
    try:
        announce_daily_list_tagging(jira_conn, card_list, cfg)
    except Exception as e:
        logging.error("daily-list announcement step failed: %s", e)

    # Cache the results
    libtelco5g.redis_set("cards", json.dumps(jira_cards))
    libtelco5g.redis_set(
        "timestamp", json.dumps(str(datetime.datetime.now(datetime.timezone.utc)))
    )
    return {"cards cached": len(jira_cards)}


def _get_cached_data():
    # Generated by: Cursor
    """Get all cached data needed for card processing

    Retrieves cached data from Redis including cases, bugs, issues,
    escalations, and case details.

    Returns:
        tuple: A 5-tuple containing (cases, bugs, issues, escalations, details)
            where each element may be None if not cached
    """
    cases = libtelco5g.redis_get("cases")
    bugs = libtelco5g.redis_get("bugs")
    issues = libtelco5g.redis_get("issues")
    escalations = libtelco5g.redis_get("escalations")
    details = libtelco5g.redis_get("details")
    return cases, bugs, issues, escalations, details


def _execute_jira_query_with_retry(jira_conn, jira_query, cfg, max_results):
    # Generated by: Cursor
    """Execute JIRA query with automatic retry on authentication errors

    Attempts to execute a JIRA query and automatically reconnects if a
    JIRAError occurs (typically 401 authentication errors).

    Args:
        jira_conn: Active JIRA connection object
        jira_query: JQL query string to execute
        cfg: Configuration dictionary for reconnection if needed
        max_results: Maximum number of results to return

    Returns:
        list: list of JIRA issue objects matching the query
    """
    try:
        return jira_conn.search_issues(jira_query, 0, max_results)
    except JIRAError:
        logging.warning("JIRA Exception. Possible 401. Reconnecting.....")
        jira_conn = libtelco5g.jira_connection(cfg)
        return jira_conn.search_issues(jira_query, 0, max_results)


def _get_jira_cards_list(cfg, jira_conn):
    # Generated by: Cursor
    """Get the list of JIRA cards based on configuration

    Constructs a JQL query based on configuration settings (sprint or project)
    and retrieves matching JIRA cards.

    Args:
        cfg: Configuration dictionary containing project, board, sprint, and
            query parameters
        jira_conn: Active JIRA connection object

    Returns:
        card_list: list of JIRA card objects matching the query
    """
    max_cards = cfg["max_jira_results"]
    project = libtelco5g.get_project_id(jira_conn, cfg["project"])
    board = libtelco5g.get_board_id(jira_conn, cfg["board"])

    if cfg["sprintname"] and cfg["sprintname"] != "":
        sprint = libtelco5g.get_latest_sprint(jira_conn, board.id, cfg["sprintname"])
        jira_query = (
            "sprint=" + str(sprint.id) + ' AND labels = "' + cfg["jira_query"] + '"'
        )
        logging.warning("sprint: %s", sprint)
    else:
        jira_query = (
            "project=" + str(project.id) + ' AND labels = "' + cfg["jira_query"] + '"'
        )

    logging.warning("pulling cards from jira")
    card_list = _execute_jira_query_with_retry(jira_conn, jira_query, cfg, max_cards)

    return card_list


def _update_progress(self, current, total):
    # Generated by: Cursor
    """Update task progress for background processing

    Updates the Celery task state to report progress during background
    card refresh operations.

    Args:
        self: Celery task instance
        current: Current progress count (cards processed)
        total: Total number of cards to process
    """
    self.update_state(
        state="PROGRESS",
        meta={
            "current": current,
            "total": total,
            "status": "Refreshing Cards in Background...",
        },
    )


def _card_case_number(card):
    """Return the 8-digit case number parsed from a card summary, or None.

    Card summaries lead with the case number (``01234567: ...``); anything that
    doesn't start with 8 digits (e.g. an automation/task card) has no case.
    """
    case_number = card.fields.summary.split(":")[0]
    return case_number if re.match("[0-9]{8}", case_number) else None


def _card_severity(case_number, severity):
    """Return the severity label a card is stored with ("2 (High)" -> "High").

    Readers downstream (``portal2jira_sevs`` in particular) key off the label,
    so an unreadable severity must not propagate - but it must not cost the
    card either: a projection carried forward from PostgreSQL used to arrive as
    a bare "3", and the regex returning None discarded the whole card, losing
    exactly the tracked cases the closed-case retention work exists to keep.
    """
    label = severity_label(severity)
    if label:
        return label
    logging.warning(
        "case %s has an unreadable severity (%r); treating it as Medium",
        case_number,
        severity,
    )
    return "Medium"


def _build_card_data(card, cases, bugs, issues, escalations, details, time_now, cfg):
    # Generated by: Cursor
    """Build complete card data for a single JIRA card

    Processes a JIRA card and aggregates data from multiple sources including
    case information, bugzilla details, escalation status, and labels.

    Args:
        card: JIRA card object to process
        cases: Dictionary of cached case data
        bugs: Dictionary of cached bugzilla data
        issues: Dictionary of cached JIRA issues
        escalations: List of escalated case numbers
        details: Dictionary of cached case detail information
        time_now: Current datetime for calculating days open
        cfg: Configuration dictionary

    Returns:
        dict: Complete card data dictionary with all relevant fields, or None
            if the card cannot be processed
    """
    # Extract case number from summary
    case_number = _card_case_number(card)
    if not case_number:
        logging.warning("error parsing case number for (%s)", card)
        return None

    if case_number not in cases.keys():
        logging.warning("card isn't associated with a case. discarding (%s)", card)
        return None

    # Get comments
    comments = _get_card_comments(card.fields.comment.comments)

    # Get assignee and contributor info
    assignee = _get_assignee_info(card)
    contributor = _get_contributor_info(card)

    # Get case-related data
    case_data = cases[case_number]
    tags = case_data.get("tags", [])

    # Get bug info
    bugzilla = _get_bug_info(case_number, case_data, bugs)

    # Get issues info
    case_issues = issues.get(case_number) if issues else None

    # Get escalation info
    escalation_info = _get_escalation_info(
        case_number, escalations, case_issues, card.fields.labels, cfg
    )

    # Get case details
    case_detail_info = _get_case_detail_info(case_number, details)

    # Get label-based flags
    label_flags = _get_label_flags(card.fields.labels, escalation_info["escalated"])

    # Build the complete card data
    return {
        "card_status": libtelco5g.status_map[card.fields.status.name],
        "card_created": card.fields.created,
        "account": case_data["account"],
        "summary": case_data["problem"],
        "description": case_data["description"],
        "comments": comments,
        "assignee": assignee,
        "contributor": contributor,
        "case_number": case_number,
        "tags": tags,
        "labels": card.fields.labels,
        "bugzilla": bugzilla,
        "issues": case_issues,
        "severity": _card_severity(case_number, case_data["severity"]),
        "priority": card.fields.priority.name,
        "escalated": escalation_info["escalated"],
        "escalated_link": escalation_info["escalated_link"],
        "potential_escalation": label_flags["potential_escalation"],
        "product": case_data["product"],
        "case_status": case_data["status"],
        "crit_sit": case_detail_info["crit_sit"],
        "group_name": case_detail_info["group_name"],
        "case_updated_date": datetime.datetime.strftime(
            format_date(case_data["last_update"]),
            "%Y-%m-%d %H:%M",
        ),
        "case_days_open": (
            time_now.replace(tzinfo=None) - format_date(case_data["createdate"])
        ).days,
        "case_created": case_data["createdate"],
        "notified_users": case_detail_info["notified_users"],
        "relief_at": case_detail_info["relief_at"],
        "resolved_at": case_detail_info["resolved_at"],
        "daily_telco": label_flags["daily_telco"],
    }


def _get_card_comments(comments):
    # Generated by: Cursor
    """Extract and format card comments

    Processes JIRA comment objects and formats them for display.

    Args:
        comments: List of JIRA comment objects

    Returns:
        list: List of tuples containing (formatted_body, timestamp) for each
            comment
    """
    card_comments = []
    for comment in comments:
        body = format_comment(comment)
        tstamp = comment.updated
        card_comments.append((body, tstamp))
    return card_comments


def _get_assignee_info(issue):
    # Generated by: Cursor
    """Extract assignee information from JIRA issue

    Retrieves the assignee details from a JIRA issue, handling cases where
    no assignee is set.

    Args:
        issue: JIRA issue object

    Returns:
        dict: Dictionary containing 'displayName', 'key', and 'name' fields.
            All values are None if no assignee is set.
    """
    assignee = {"displayName": None, "accountId": None, "emailAddress": None}
    if issue.fields.assignee:
        assignee = {
            "displayName": issue.fields.assignee.displayName,
            "accountId": issue.fields.assignee.accountId,
            "emailAddress": issue.fields.assignee.emailAddress,
        }
    return assignee


def _get_contributor_info(issue):
    # Generated by: Cursor
    """Extract contributor information from JIRA issue

    Retrieves the list of contributing engineers from a JIRA issue's custom
    field.

    Args:
        issue: JIRA issue object

    Returns:
        list: List of dictionaries, each containing 'displayName', 'key', and
            'name' for each contributor. Empty list if no contributors.
    """
    contributor = []
    if issue.fields.customfield_10466:  # Contributors custom field
        for engineer in issue.fields.customfield_10466:  # Contributors custom field
            contributor.append(
                {
                    "displayName": engineer.displayName,
                    "accountId": engineer.accountId,
                    "emailAddress": engineer.emailAddress,
                }
            )
    return contributor


def _get_bug_info(case_number, case_data, bugs):
    # Generated by: Cursor
    """Get bugzilla information for the case

    Retrieves cached bugzilla data for a specific case number.

    Args:
        case_number: The case number to look up
        case_data: Dictionary containing the case's data
        bugs: Dictionary of cached bugzilla data keyed by case number

    Returns:
        dict: Bugzilla information if available, None otherwise
    """
    if "bug" in case_data.keys() and bugs is not None and case_number in bugs.keys():
        return bugs[case_number]
    return None


# A linked issue in the escalations/priority project counts toward the prio-list
# only while it is actively being worked.
PRIO_ISSUE_STATUS = "In Progress"


def _get_escalation_info(case_number, escalations, case_issues, labels, cfg):
    # Generated by: Cursor
    """Determine escalation / prio-list status and links

    Checks if a case has been escalated and finds the associated escalation
    JIRA link if available. A case also counts as being on the prio-list when it
    has a linked JIRA issue in the escalations/priority project
    (``jira_escalations_project``, e.g. ``RHOCPPRIO``) whose status is
    ``PRIO_ISSUE_STATUS`` ("In Progress").

    Args:
        case_number: The case number to check
        escalations: List of escalated case numbers
        case_issues: List of JIRA issues associated with the case
        labels: List of JIRA labels from the card
        cfg: Configuration dictionary containing escalation project name

    Returns:
        dict: Dictionary with 'escalated' (bool) and 'escalated_link' (str or
            None) keys
    """
    escalated = bool(escalations and case_number in escalations)
    escalated_link = None
    prio_link = None

    if case_issues:
        for case_issue in case_issues:
            if cfg["jira_escalations_project"] in case_issue["id"]:
                if escalated_link is None:
                    escalated_link = case_issue["url"]
                if prio_link is None and case_issue.get("status") == PRIO_ISSUE_STATUS:
                    prio_link = case_issue["url"]

    # An in-progress priority issue (e.g. RHOCPPRIO-1234) puts the case on the
    # prio-list, even when it is not tracked on the escalations board.
    if prio_link:
        escalated = True
        escalated_link = escalated_link or prio_link

    return {"escalated": escalated, "escalated_link": escalated_link}


def _get_case_detail_info(case_number, details):
    # Generated by: Cursor
    """Get case detail information from cache

    Retrieves detailed case information including CritSit status, group name,
    and notification details.

    Args:
        case_number: The case number to look up
        details: Dictionary of cached case details keyed by case number

    Returns:
        dict: Dictionary containing 'crit_sit', 'group_name', 'notified_users',
            'relief_at', and 'resolved_at' keys. Returns default values if case
            not found.
    """
    if case_number in details.keys():
        return {
            "crit_sit": details[case_number]["crit_sit"],
            "group_name": details[case_number]["group_name"],
            "notified_users": details[case_number]["notified_users"],
            "relief_at": details[case_number]["relief_at"],
            "resolved_at": details[case_number]["resolved_at"],
        }
    else:
        return {
            "crit_sit": False,
            "group_name": None,
            "notified_users": [],
            "relief_at": None,
            "resolved_at": None,
        }


def _get_label_flags(labels, escalated):
    # Generated by: Cursor
    """Extract boolean flags based on JIRA labels

    Parses JIRA labels to determine special status flags for the card.

    Args:
        labels: List of JIRA label strings
        escalated: Boolean indicating if the case is already escalated

    Returns:
        dict: Dictionary with 'potential_escalation' and 'daily_telco' boolean
            flags
    """
    potential_escalation = "PotentialEscalation" in labels and not escalated
    daily_telco = DAILY_LIST_LABEL in labels

    return {"potential_escalation": potential_escalation, "daily_telco": daily_telco}


def get_case_details(cfg):
    """Cache the group name and comments for open cases.

    Fetches the case group and comments for each open case straight from the
    authoritative UIAPI ``RedHatSupportCase`` object (batched by case number) and
    caches them in Redis. This replaces the stale HydraCase ``case(id)`` resolver.
    ``crit_sit`` and ``notified_users`` have no UIAPI equivalent, so they are no
    longer populated (defaulted to ``False`` / ``[]``).

    Args:
        cfg: Configuration dictionary containing API credentials and endpoints

    Returns:
        None. Results are cached in Redis under 'details' and 'case_bz' keys.
    """
    cases = libtelco5g.redis_get("cases")
    if cases is None:
        libtelco5g.redis_set("details", json.dumps(None))
        libtelco5g.redis_set("case_bz", json.dumps(None))
        return

    # Bugzillas are no longer carried by the case detail source; keep case_bz as
    # an empty map so get_bz_details reads {} (its long-standing contract - the
    # "bug" branch never fired) rather than None.
    bz_dict = {}
    token = libtelco5g.get_token(cfg["offline_token"])
    case_details = {}
    logging.warning("getting case details (group + comments) via UIAPI")

    open_cases = [case for case in cases if cases[case]["status"] != "Closed"]
    populated = fetch_case_details_uiapi(cfg, token, open_cases)

    for case in open_cases:
        detail = populated.get(case)
        if not detail:
            continue

        case_details[case] = {
            # crit_sit / notified_users have no UIAPI field (dropped when the
            # stale HydraCase case(id) resolver was retired).
            "crit_sit": False,
            "group_name": detail["group_name"],
            "notified_users": [],
            # relief_at / resolved_at have no source field.
            "relief_at": None,
            "resolved_at": None,
        }

        api_comments = detail["comments"]
        if api_comments:
            try:
                case_created_date = format_date(cases[case]["createdate"])
                load_comments_postgres(case, case_created_date, api_comments)
            except Exception as e:
                logging.error("Failed to load comments for case %s: %s", case, e)

    libtelco5g.redis_set("details", json.dumps(case_details))
    libtelco5g.redis_set("case_bz", json.dumps(bz_dict))


def get_bz_details(cfg):
    """Get details about Bugzillas from API

    Queries the Bugzilla API to retrieve detailed information about bugs
    associated with cases, including target release, assignee, last change
    time, and other metadata. Results are cached in Redis.

    Args:
        cfg: Configuration dictionary containing Bugzilla API key

    Returns:
        None. Results are cached in Redis under the 'bugs' key.
    """
    logging.warning("getting additional info via bugzilla API")
    bz_dict = libtelco5g.redis_get("case_bz")
    if bz_dict is None or cfg["bz_key"] is None or cfg["bz_key"] == "":
        libtelco5g.redis_set("bugs", json.dumps(None))
        return

    bz_url = "bugzilla.redhat.com"
    bz_api = bugzilla.Bugzilla(bz_url, api_key=cfg["bz_key"])
    for case in bz_dict:
        for bug in bz_dict[case]:
            try:
                bugs = bz_api.getbug(bug["bugzillaNumber"])
            except xmlrpc.client.Fault:
                logging.warning(
                    "error retrieving bug %s - restricted?", bug["bugzillaNumber"]
                )
                bugs = None
            if bugs:
                bug["target_release"] = bugs.target_release
                bug["assignee"] = bugs.assigned_to
                bug["last_change_time"] = datetime.datetime.strftime(
                    datetime.datetime.strptime(
                        str(bugs.last_change_time), "%Y%m%dT%H:%M:%S"
                    ),
                    "%Y-%m-%d",
                )  # convert from xmlrpc.client.DateTime to str and reformat
                bug["internal_whiteboard"] = bugs.internal_whiteboard
                bug["qa_contact"] = bugs.qa_contact
                bug["severity"] = bugs.severity
            else:
                bug["target_release"] = ["unavailable"]
                bug["assignee"] = "unavailable"
                bug["last_change_time"] = "unavailable"
                bug["internal_whiteboard"] = "unavailable"
                bug["qa_contact"] = "unavailable"
                bug["severity"] = "unavailable"

    libtelco5g.redis_set("bugs", json.dumps(bz_dict))


# JIRA fields needed to build an issue record. Requested explicitly so that a
# single search returns everything, rather than a follow-up jira_conn.issue()
# call per result.
ISSUE_SEARCH_FIELDS = [
    "summary",
    "status",
    "updated",
    "priority",
    "assignee",
    "fixVersions",
    "issuetype",
    "customfield_10470",  # QA Contact
    "customfield_10840",  # Severity
    "customfield_11087",  # RH Private Keywords
]

# Case numbers per JQL query. Each case contributes an OR clause, and the GET
# form of search/jql starts rejecting the URL past roughly 100 of them.
_ISSUE_QUERY_CHUNK_SIZE = 50


def get_issue_details(cfg):
    """Cache issues associated with cases

    Retrieves all JIRA issues linked to open cases by querying JIRA for the
    case numbers, and extracts detailed information for each issue. Results
    are cached in Redis.

    Args:
        cfg: Configuration dictionary containing JIRA connection parameters

    Returns:
        None. Results are cached in Redis under the 'issues' key.
    """
    logging.warning("caching issues")

    cases = libtelco5g.redis_get("cases")
    if cases is None:
        libtelco5g.redis_set("issues", json.dumps(None))
        return

    jira_conn = libtelco5g.jira_connection(cfg)

    jira_issues = {}
    open_cases = [case for case in cases if cases[case]["status"] != "Closed"]

    for chunk in chunked(open_cases, _ISSUE_QUERY_CHUNK_SIZE):
        try:
            issues = _search_issues_by_cases(jira_conn, chunk)
        except Exception as e:
            # A failed chunk drops every case in it, not just one, so make it
            # obvious which cases are missing from this refresh.
            logging.warning("Error searching issues for cases %s: %s", chunk, str(e))
            continue
        _collect_issues_by_case(issues, set(open_cases), jira_issues, cfg)

    # Cache the results
    libtelco5g.redis_set("issues", json.dumps(jira_issues))
    logging.warning("issues cached")


def _search_issues_by_cases(jira_conn, case_numbers):
    """Find every JIRA issue linked to any of the given cases

    Args:
        jira_conn: Active JIRA connection object
        case_numbers: List of case numbers to search for

    Returns:
        ResultList: Matching JIRA issues, with the fields in
            ISSUE_SEARCH_FIELDS and the SFDC case property populated
    """
    # SFDC_Cases_Links is the searchable alias the case-linking app exposes. It
    # accepts only '~', and matches only the zero padded case number. The
    # space separated "SFDC Cases Links" custom field is the encrypted one and
    # silently matches nothing.
    jql = " OR ".join(f'SFDC_Cases_Links ~ "{case}"' for case in case_numbers)

    # maxResults=False pages through the whole result set via nextPageToken.
    # search_issues() can't be used here: against JIRA Cloud it only works when
    # startAt is 0, so it can't return more than one page.
    return jira_conn.enhanced_search_issues(
        jql,
        maxResults=False,
        fields=ISSUE_SEARCH_FIELDS,
        expand="renderedFields",
        properties=SFDC_CASES_PROPERTY,
    )


def _linked_case_numbers(issue):
    """Read the case numbers linked to a JIRA issue

    Args:
        issue: JIRA issue object fetched with the SFDC case property

    Returns:
        set: Linked case numbers, empty if the issue has no linked cases
    """
    properties = issue.raw.get("properties") or {}
    value = (properties.get(SFDC_CASES_PROPERTY) or {}).get("value")
    if not value:
        return set()
    return set(str(value).split())


def _collect_issues_by_case(issues, open_cases, jira_issues, cfg):
    """Map search results onto the cases they belong to

    Args:
        issues: JIRA issues returned by a case search
        open_cases: Set of open case numbers being cached
        jira_issues: Dictionary of case number to issue list, updated in place
        cfg: Configuration dictionary

    Returns:
        None. 'jira_issues' is updated in place.
    """
    for issue in issues:
        # An issue can be linked to several cases, so rather than trusting the
        # '~' text match it is mapped back through the property it matched on.
        matched = _linked_case_numbers(issue) & open_cases
        if not matched:
            continue

        try:
            issue_data = _build_issue_data(issue, cfg)
        except Exception as e:
            logging.warning("Error processing issue %s: %s", issue.key, str(e))
            continue

        for case in matched:
            case_issues = jira_issues.setdefault(case, [])
            # A multi-case issue comes back once per chunk covering any of its
            # cases, so guard against listing it against a case twice.
            if not any(existing["id"] == issue_data["id"] for existing in case_issues):
                case_issues.append(issue_data)


def _build_issue_data(issue, cfg):
    """Build the issue record consumed by the dashboard

    Args:
        issue: JIRA issue object fetched with ISSUE_SEARCH_FIELDS
        cfg: Configuration dictionary containing the JIRA server URL

    Returns:
        dict: Complete issue data dictionary with all extracted fields
    """
    return {
        "id": issue.key,
        "url": "{}/browse/{}".format(cfg["server"].rstrip("/"), issue.key),
        "title": issue.fields.summary,
        "status": issue.fields.status.name,
        # JIRA timestamps carry milliseconds and a numeric UTC offset, which
        # utils.format_date's fixed format doesn't accept.
        "updated": date_parser.parse(issue.fields.updated).strftime("%Y-%m-%d"),
        **_extract_jira_fields(issue),
    }


def _extract_jira_fields(bug):
    # Generated by: Cursor
    """Extract all relevant fields from a JIRA bug

    Extracts QA contact, severity, issue type, assignee, fix versions,
    priority, and private keywords from a JIRA bug object.

    Args:
        bug: JIRA issue/bug object

    Returns:
        dict: Dictionary containing all extracted field values
    """
    fields = {}

    # QA contact
    fields["qa_contact"] = _extract_qa_contact(bug)

    # Severity
    fields["jira_severity"] = _extract_jira_severity(bug)

    # Issue type
    fields["jira_type"] = _extract_jira_type(bug)

    # Assignee
    fields["assignee"] = _extract_assignee_email(bug)

    # Fix versions (target release)
    fields["fix_versions"] = _extract_fix_versions(bug)

    # Priority
    fields["priority"] = _extract_priority(bug)

    # Private keywords
    fields["private_keywords"] = _extract_private_keywords(bug)

    return fields


def _extract_qa_contact(bug):
    # Generated by: Cursor
    """Extract QA contact from JIRA bug

    Retrieves the QA contact email address from a JIRA bug's custom field.

    Args:
        bug: JIRA issue/bug object

    Returns:
        str: QA contact email address, or None if not set
    """
    try:
        return bug.fields.customfield_10470.emailAddress  # QA Contact custom field
    except AttributeError:
        return None


def _extract_jira_severity(bug):
    # Generated by: Cursor
    """Extract severity from JIRA bug

    Retrieves the severity value from a JIRA bug's custom field.

    Args:
        bug: JIRA issue/bug object

    Returns:
        str: Severity value, or None if not set
    """
    try:
        return bug.fields.customfield_10840.value  # Severity custom field
    except AttributeError:
        return None


def _extract_jira_type(bug):
    # Generated by: Cursor
    """Extract issue type from JIRA bug

    Retrieves the issue type name (e.g., Bug, Story, Task) from a JIRA bug.

    Args:
        bug: JIRA issue/bug object

    Returns:
        str: Issue type name, or None if not set
    """
    try:
        return bug.fields.issuetype.name
    except AttributeError:
        return None


def _extract_assignee_email(bug):
    # Generated by: Cursor
    """Extract assignee email from JIRA bug

    Retrieves the email address of the assignee from a JIRA bug.

    Args:
        bug: JIRA issue/bug object

    Returns:
        str: Assignee email address, or None if not assigned
    """
    if bug.fields.assignee is not None:
        # Atlassian hides emailAddress under GDPR privacy settings, so the
        # assignee User can lack the attribute entirely. Degrade to None
        # instead of raising - otherwise _collect_issues_by_case drops the
        # issue from every case it is linked to.
        return getattr(bug.fields.assignee, "emailAddress", None)
    return None


def _extract_fix_versions(bug):
    # Generated by: Cursor
    """Extract fix versions from JIRA bug

    Retrieves the list of fix versions (target releases) from a JIRA bug.

    Args:
        bug: JIRA issue/bug object

    Returns:
        list: List of version name strings, or None if no fix versions set
    """
    if len(bug.fields.fixVersions) > 0:
        return [version.name for version in bug.fields.fixVersions]
    return None


def _extract_priority(bug):
    # Generated by: Cursor
    """Extract priority from JIRA bug

    Retrieves the priority name from a JIRA bug.

    Args:
        bug: JIRA issue/bug object

    Returns:
        str: Priority name, or None if not set
    """
    if bug.fields.priority:
        return bug.fields.priority.name
    return None


def _extract_private_keywords(bug):
    # Generated by: Cursor
    """Extract private keywords from JIRA bug

    Retrieves the list of private keywords from a JIRA bug's custom field.

    Args:
        bug: JIRA issue/bug object

    Returns:
        list: List of private keyword strings, or None if not set or empty
    """
    try:
        private_keywords_raw = (
            bug.renderedFields.customfield_11087
        )  # RH Private Keywords
    except AttributeError:
        return None

    if private_keywords_raw is not None and len(private_keywords_raw) > 0:
        # Private keywords are stored as a comma-separated list of strings
        # like "Telco:Priority-1,Priority-2"
        return [
            private_keyword.strip()
            for private_keyword in private_keywords_raw.split(",")
        ]
    return None


def get_stats():
    """Generate and cache daily statistics

    Generates statistics for the current day and adds them to the cached
    historical stats data. The stats are keyed by date in YYYY-MM-DD format.

    Returns:
        None. Results are cached in Redis under the 'stats' key.
    """
    logging.warning("caching {} stats")
    all_stats = libtelco5g.redis_get("stats")
    new_stats = libtelco5g.generate_stats()
    tstamp = datetime.datetime.now(datetime.timezone.utc)
    today = tstamp.strftime("%Y-%m-%d")
    stats = {today: new_stats}
    all_stats.update(stats)
    libtelco5g.redis_set("stats", json.dumps(all_stats))
