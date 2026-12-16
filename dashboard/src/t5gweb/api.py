"""API endpoints for t5gweb"""

import datetime
import json
import logging
import os
import re

import requests as http_requests
from flask import Blueprint, jsonify, request
from flask_login import current_user, login_required

from t5gweb.cache import (
    get_bz_details,
    get_cards,
    get_case_details,
    get_cases,
    get_escalations,
    get_issue_details,
    get_stats,
    publish_status_summary,
)
from t5gweb.libtelco5g import generate_stats, redis_get, redis_set, sync_portal_to_jira
from t5gweb.utils import (
    agentic_ui_access_allowed,
    set_cfg,
    split_status_summary,
    status_signature,
    status_summary_edit_allowed,
)

log = logging.getLogger(__name__)

BP = Blueprint("api", __name__, url_prefix="/api")


@BP.route("/")
@login_required
def index():
    """Return a dictionary with 'endpoints' key containing list of endpoint URLs."""
    endpoints = {
        "endpoints": [
            "{}refresh/cards".format(request.base_url),
            "{}refresh/cases".format(request.base_url),
            "{}refresh/bugs".format(request.base_url),
            "{}refresh/details".format(request.base_url),
            "{}refresh/escalations".format(request.base_url),
            "{}refresh/issues".format(request.base_url),
            "{}refresh/stats".format(request.base_url),
            "{}cards".format(request.base_url),
            "{}cases".format(request.base_url),
            "{}bugs".format(request.base_url),
            "{}details".format(request.base_url),
            "{}escalations".format(request.base_url),
            "{}issues".format(request.base_url),
            "{}stats".format(request.base_url),
        ]
    }
    return endpoints


@BP.route("/refresh/<string:data_type>")
@login_required
def refresh(data_type):
    """Force an immediate refresh of cached data

    Triggers synchronous data refresh for the specified data type. Supported
    types include cards, cases, details, bugs, escalations, issues,
    create_jira_cards, and stats.

    Args:
        data_type: Type of data to refresh. Valid values:
            - 'cards': JIRA cards cache
            - 'cases': Red Hat Portal cases cache
            - 'details': Case details including CritSit status
            - 'bugs': Bugzilla bug details
            - 'escalations': Escalated cases from JIRA board
            - 'issues': JIRA issues linked to cases
            - 'create_jira_cards': Sync Portal cases to JIRA
            - 'stats': Statistics cache

    Returns:
        Response: JSON response indicating success or error for the operation
    """
    cfg = set_cfg()
    if data_type == "cards":
        get_cards(cfg)
        return jsonify({"caching cards": "ok"})
    elif data_type == "cases":
        get_cases(cfg)
        return jsonify({"caching cases": "ok"})
    elif data_type == "details":
        get_case_details(cfg)
        return jsonify({"caching details": "ok"})
    elif data_type == "bugs":
        get_bz_details(cfg)
    elif data_type == "escalations":
        cases = redis_get("cases")
        escalations = get_escalations(cfg, cases)
        redis_set("escalations", json.dumps(escalations))
        return jsonify({"caching escalations": "ok"})
    elif data_type == "issues":
        get_issue_details(cfg)
        return jsonify({"caching issues": "ok"})
    elif data_type == "create_jira_cards":
        sync_portal_to_jira()
        return jsonify({"create_jira_cards": "ok"})
    elif data_type == "stats":
        get_stats()
        return jsonify({"caching stats": "ok"})
    else:
        return jsonify({"error": "unknown data type: {}".format(data_type)})


@BP.route("/cards")
@login_required
def show_cards():
    """Return cached JIRA cards data in JSON format."""
    cards = redis_get("cards")
    return jsonify(cards)


@BP.route("/cases")
@login_required
def show_cases():
    """Return all Red Hat Portal cases from cache in JSON format."""
    cases = redis_get("cases")
    return jsonify(cases)


@BP.route("/bugs")
@login_required
def show_bugs():
    """Return all Bugzilla bugs from cache in JSON format."""
    bugs = redis_get("bugs")
    return jsonify(bugs)


@BP.route("/escalations")
@login_required
def show_escalations():
    """Return all escalated cases from cache in JSON format."""
    escalations = redis_get("escalations")
    return jsonify(escalations)


@BP.route("/details")
@login_required
def show_details():
    """Return case details including CritSit status and group names in JSON format."""
    details = redis_get("details")
    return jsonify(details)


@BP.route("/issues")
@login_required
def show_issues():
    """Return all JIRA issues associated with open cases in JSON format."""
    issues = redis_get("issues")
    return jsonify(issues)


@BP.route("/stats")
@login_required
def show_stats():
    """Generate and return current statistics in JSON format."""
    stats = generate_stats()
    return jsonify(stats)


# JIRA caps text fields at 32767 characters; keep room for the signature.
STATUS_SUMMARY_MAX_LENGTH = 32000


@BP.route("/cards/<string:card>/status-summary", methods=["POST"])
@login_required
def status_summary(card):
    """Publish the Status Summary of a card to JIRA

    Expects a JSON body ``{"body": "..."}``. The signature line is added here,
    with the editor's name and today's date (UTC). Only editors listed in
    ``status_summary_editors`` may publish, and never in READ_ONLY mode.

    Returns:
        Response: JSON with the new ``status_summary`` and ``status_signature``
    """
    user_email = getattr(current_user, "mail", None)
    if not status_summary_edit_allowed(user_email):
        return jsonify({"error": "Not authorized to edit status summaries"}), 403
    # No logged-in user in local dev: the dev override stands in for them.
    editor = user_email or os.getenv("ENGINEER_OVERRIDE", "")
    if os.getenv("READ_ONLY", "false") == "true":
        log.warning(
            "ReadOnly mode is active - %s cannot publish the status summary of %s",
            editor,
            card,
        )
        return jsonify({"error": "Dashboard is in read-only mode"}), 403

    # get_json() only reads application/json requests, which a cross-site
    # HTML form cannot send.
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("body"), str):
        return jsonify({"error": "Request body must be a JSON object with a body"}), 400
    # Drop a signature pasted into the text: a fresh one is added below.
    body, _ = split_status_summary(payload["body"])
    if not body.strip():
        return jsonify({"error": "Status summary cannot be empty"}), 400
    if len(body) > STATUS_SUMMARY_MAX_LENGTH:
        return jsonify({"error": "Status summary is too long"}), 400
    if card not in (redis_get("cards") or {}):
        return jsonify({"error": f"Unknown card: {card}"}), 404

    name = getattr(current_user, "display_name", None) or editor
    today = datetime.datetime.now(datetime.timezone.utc).date()
    signature = status_signature(name, today)
    try:
        publish_status_summary(set_cfg(), card, body, signature)
    except Exception as e:
        log.error("failed to publish the status summary of %s: %s", card, e)
        return jsonify({"error": "Failed to update JIRA"}), 502
    log.info("%s published the status summary of %s", editor, card)
    return jsonify({"status_summary": body, "status_signature": signature})


AI_PROXY_TIMEOUT = 30
# Opaque IDs (task/analysis) are UUIDs or integers upstream; restrict them to a
# safe charset so they cannot alter the upstream path (e.g. "..").
_AI_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")


def _ai_api_url():
    return os.environ.get("AI_AGENTS_API_URL", "http://localhost:8081").rstrip("/")


def _ai_proxy(method, path, **kwargs):
    """Forward a request to the AI Agents service and relay its JSON response.

    Upstream failures (unreachable, timeout, non-JSON body such as a router
    error page) are mapped to a JSON error so the frontend can always parse
    the response and keep polling on transient errors.
    """
    # Every /api/ai/* route funnels through this helper, so the agentic UI
    # allow-list is enforced in one place and no route can bypass it.
    if not agentic_ui_access_allowed(getattr(current_user, "mail", None)):
        return jsonify({"error": "Not authorized to use AI agent features"}), 403
    url = f"{_ai_api_url()}{path}"
    try:
        resp = http_requests.request(method, url, timeout=AI_PROXY_TIMEOUT, **kwargs)
    except http_requests.ConnectionError:
        log.warning("AI Agents API unreachable at %s", url)
        return jsonify({"error": "AI Agents service unavailable"}), 502
    except http_requests.Timeout:
        log.warning("AI Agents API timed out at %s", url)
        return jsonify({"error": "AI Agents service timeout"}), 504
    except http_requests.RequestException:
        log.exception("AI Agents API request to %s failed", url)
        return jsonify({"error": "AI Agents service request failed"}), 502
    try:
        body = resp.json()
    except ValueError:
        log.warning(
            "AI Agents API returned non-JSON response (HTTP %s) at %s",
            resp.status_code,
            url,
        )
        return (
            jsonify({"error": f"AI Agents service error (HTTP {resp.status_code})"}),
            resp.status_code if resp.status_code >= 400 else 502,
        )
    return jsonify(body), resp.status_code


def _validate_case_number(case_number):
    if not re.fullmatch(r"[0-9]{8}", case_number):
        return jsonify({"error": "Case number must be exactly 8 digits"}), 400
    return None


def _validate_id(value):
    if not _AI_ID_RE.fullmatch(value):
        return jsonify({"error": "Invalid identifier"}), 400
    return None


@BP.route("/ai/report/case/<string:case_number>")
@login_required
def ai_report_by_case(case_number):
    err = _validate_case_number(case_number)
    if err:
        return err
    return _ai_proxy("get", f"/report/case/{case_number}")


@BP.route("/ai/analyze/<string:case_number>", methods=["POST"])
@login_required
def ai_analyze(case_number):
    err = _validate_case_number(case_number)
    if err:
        return err
    force = request.args.get("force", "false").lower() == "true"
    params = {"force": "true" if force else "false", "interactive": "true"}
    return _ai_proxy("post", f"/analyze/{case_number}", params=params)


@BP.route("/ai/queue/position/<string:case_number>")
@login_required
def ai_queue_position(case_number):
    err = _validate_case_number(case_number)
    if err:
        return err
    return _ai_proxy("get", f"/queue/position/{case_number}")


@BP.route("/ai/status/<string:task_id>")
@login_required
def ai_status(task_id):
    err = _validate_id(task_id)
    if err:
        return err
    return _ai_proxy("get", f"/status/{task_id}")


@BP.route("/ai/logs/<string:analysis_id>")
@login_required
def ai_logs(analysis_id):
    err = _validate_id(analysis_id)
    if err:
        return err
    return _ai_proxy("get", f"/logs/{analysis_id}")


@BP.route("/ai/feedback/<string:analysis_id>", methods=["GET", "POST"])
@login_required
def ai_feedback(analysis_id):
    err = _validate_id(analysis_id)
    if err:
        return err
    if request.method == "POST":
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "Request body must be a JSON object"}), 400
        return _ai_proxy("post", f"/feedback/{analysis_id}", json=payload)
    return _ai_proxy("get", f"/feedback/{analysis_id}")
