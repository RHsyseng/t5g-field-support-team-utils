"""utils.py: utility functions for the t5gweb"""

import datetime
import html
import json
import logging
import os
import re
import smtplib
from email.message import EmailMessage

import requests
from markdownify import markdownify
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

# The portal reports a case severity as "<n> (<Label>)". PostgreSQL keeps only
# <n> (``Case.severity`` is an Integer), so a projection rebuilt from the
# database - what merge_closed_cases carries forward - has to re-expand it:
# readers key off the label (``_build_card_data``, ``portal2jira_sevs``) and a
# letter-less value used to make them fail.
SEVERITY_LABELS = {1: "Urgent", 2: "High", 3: "Medium", 4: "Low"}

# JIRA label put on cards of LEVEL-4 customers (accounts listed in the
# ``level4_accounts`` setting). Those cards skip new-card notifications and are
# hidden from the table view unless explicitly requested.
LEVEL4_LABEL = "LEVEL4"

# JIRA "Status Summary" field of the cards, shown and edited in the table view.
STATUS_SUMMARY_FIELD = "customfield_10814"
STATUS_SIGNATURE_RE = re.compile(
    r"^\s*(\{\*\}|\*)(Last Update|Update/Status Check)[^*{]*(\{\*\}|\*)\s*:"
)
# JIRA user mention in wiki markup: [~accountid:<account id>]
JIRA_MENTION_RE = re.compile(r"\s*\[~accountid:([^\]]+)\]")


def get_level4_accounts():
    """Return the LEVEL-4 account numbers from the ``level4_accounts`` setting.

    The setting is a JSON array of account numbers. Unset, invalid JSON, or a
    non-array value yields an empty list, which disables the feature.

    Returns:
        list[str]: account numbers, as strings.
    """
    raw = os.environ.get("level4_accounts")
    if not raw:
        return []
    try:
        accounts = json.loads(raw)
    except json.JSONDecodeError:
        logging.warning("level4_accounts is not valid JSON; ignoring it")
        return []
    if not isinstance(accounts, list):
        logging.warning("level4_accounts is not a JSON array; ignoring it")
        return []
    return [str(account).strip() for account in accounts if str(account).strip()]


def is_level4_case(case_data, cfg):
    """Return True if a case belongs to a LEVEL-4 account.

    Args:
        case_data: case projection (needs ``account_number``).
        cfg: configuration dictionary (needs ``level4_accounts``).
    """
    account_number = case_data.get("account_number")
    if not account_number:
        return False
    return str(account_number).strip() in (cfg.get("level4_accounts") or [])


def is_level4_card(card_data):
    """Return True if a card carries the LEVEL4 label."""
    return LEVEL4_LABEL in (card_data.get("labels") or [])


def severity_label(severity):
    """Return the label of a case severity, or None if there is none to find.

    Accepts the portal form ("2 (High)"), the bare number stored in PostgreSQL
    (``2`` or ``"2"``), and None.
    """
    if severity is None:
        return None
    text = str(severity)
    match = re.search(r"[a-zA-Z]+", text)
    if match:
        return match.group()
    number = re.search(r"\d+", text)
    return SEVERITY_LABELS.get(int(number.group())) if number else None


def severity_text(severity):
    """Return the portal form of a severity (``2`` -> ``"2 (High)"``).

    Already-labelled values and unrecognisable ones are passed through
    unchanged; None stays None.
    """
    if severity is None:
        return None
    text = str(severity)
    if re.search(r"[a-zA-Z]", text):
        return text
    label = severity_label(text)
    return f"{text} ({label})" if label else text


def email_notify(ini, message_content, recipient=None, subject=None):
    """Send email notification about new cases or updates

    Composes and sends an email using SMTP with content from multiple cards.
    Concatenates all card messages into a single email body.

    Args:
        ini: Configuration dictionary containing SMTP settings (smtp, from, to,
            subject)
        message_content: Dictionary of card messages, each containing a
            'full_message' key with the message text
        recipient: Optional config key for recipient email address. If None,
            uses 'to' from ini. Defaults to None.
        subject: Optional config key for email subject. If None, uses 'subject'
            from ini. Defaults to None.

    Returns:
        None. Sends email via SMTP and closes connection.
    """

    body = ""
    for card in message_content:
        body += message_content[card]["full_message"]

    msg = EmailMessage()
    msg.set_content(body)

    msg["Subject"] = ini[subject] if subject else ini["subject"]
    msg["From"] = ini["from"]
    msg["To"] = ini[recipient] if recipient else ini["to"]
    sendmail = smtplib.SMTP(ini["smtp"])
    sendmail.send_message(msg)
    sendmail.quit()


def exists_or_zero(data, key):
    """Safely retrieve value from dictionary or return 0 if missing

    Helper function to handle cases where historical data points don't exist
    yet in statistics dictionaries. Returns 0 as a safe default for numeric
    data.

    Args:
        data: Dictionary to retrieve value from
        key: Key to look up in the dictionary

    Returns:
        The value if key exists, 0 otherwise
    """
    if key in data.keys():
        return data[key]
    return 0


def get_token(offline_token):
    """Exchange offline token for Red Hat Portal access token

    Uses the Red Hat SSO service to exchange a refresh token (offline token)
    for a short-lived access token. See:
    https://access.redhat.com/articles/3626371

    Args:
        offline_token: Red Hat offline/refresh token for authentication

    Returns:
        str: Bearer access token for Red Hat Portal API requests
    """
    # https://access.redhat.com/articles/3626371
    data = {
        "grant_type": "refresh_token",
        "client_id": "rhsm-api",
        "refresh_token": offline_token,
    }
    url = (
        "https://sso.redhat.com"
        "/auth/realms/redhat-external/protocol/openid-connect/token"
    )
    response = requests.post(url, data=data, timeout=5)
    # It returns 'application/x-www-form-urlencoded'
    token = response.json()["access_token"]
    return token


def read_config(file):
    """Read configuration from a key-value file

    Parses a configuration file with key-value pairs separated by colons.
    Keys without values are set to True. Lines starting with # or ; are
    treated as comments and ignored.

    Args:
        file: Path to configuration file

    Returns:
        dict: Configuration dictionary with parsed key-value pairs
    """

    cfg_dict = {}
    with open(file, encoding="utf-8") as filep:
        for line in filep:
            if not line.startswith("#") and not line.startswith(";"):
                cfg_pair = line.split(":", 1)
                key = cfg_pair[0].replace("\n", "").strip()

                if len(cfg_pair) > 1:
                    value = cfg_pair[1].replace("\n", "").strip()
                    cfg_dict[key] = value
                elif len(key) > 0:
                    cfg_dict[key] = True
    return cfg_dict


def read_env_config(keys):
    """Read configuration values from environment variables

    Retrieves configuration values from environment variables prefixed with
    't5g_'. Only reads values for keys provided in the input list.

    Args:
        keys: List of configuration key names to look up (without t5g_ prefix)

    Returns:
        dict: Configuration dictionary with values from environment variables
    """
    ecfg = {}

    for key in keys:
        if "t5g_" + key in os.environ:
            ecfg[key] = os.environ.get("t5g_" + key)

    return ecfg


def get_allowed_users(setting):
    """Return the set of email addresses listed in an allow-list setting.

    An allow-list lives in a setting (ConfigMap ``dashboard-config``) as a
    JSON array of email addresses, in the same shape as ``team`` or
    ``saved_search``. Addresses are normalized to lowercase with surrounding
    whitespace stripped so matching survives sloppy config edits.

    An unset, empty, or invalid value yields an empty set, which denies
    everybody - allow-lists are restrictive by default.

    Args:
        setting: Name of the environment variable holding the allow-list.

    Returns:
        set: Normalized (lowercase) email addresses on the allow-list.
    """
    raw = os.environ.get(setting)
    if not raw:
        return set()
    try:
        addresses = json.loads(raw)
    except ValueError:
        logging.warning("%s is not valid JSON; denying access", setting)
        return set()
    # Tolerate a single quoted address ("someone@redhat.com") instead of an array.
    if isinstance(addresses, str):
        addresses = [addresses]
    if not isinstance(addresses, list):
        logging.warning("%s is not a JSON array; denying access", setting)
        return set()
    return {
        address.strip().lower()
        for address in addresses
        if isinstance(address, str) and address.strip()
    }


def user_access_allowed(user_email, setting):
    """Check whether a user is on an allow-list setting.

    The user is identified by the SAML ``mail`` attribute of the logged-in
    session, the same identity My Queue filters queues on
    (``current_user.mail``).

    Access rules:
    - A logged-in user must appear in the allow-list; an empty allow-list
      denies everyone (deny by default).
    - With no usable identity and authentication enabled (an anonymous
      visitor on the login page), access is denied.
    - With no usable identity and authentication disabled
      (``FLASK_LOGIN_DISABLED=true``, local dev), the ``ENGINEER_OVERRIDE``
      dev override - the same email My Queue filters on - simulates a
      logged-in user so the allow-list can be exercised without SAML.
      The override deliberately never outranks a real session, so it cannot
      grant production access if it leaks there. With no override either,
      dev access stays open.

    Args:
        user_email: Email address of the logged-in user, or None when there
            is no usable identity.
        setting: Name of the environment variable holding the allow-list.

    Returns:
        bool: True if the user is allowed, False otherwise.
    """
    if not user_email:
        if os.getenv("FLASK_LOGIN_DISABLED", "false") != "true":
            # Authentication is enabled but there is no session (e.g. the
            # login page rendering the nav): no identity to authorize.
            return False
        # Local dev with SAML disabled: fall back to the same dev override
        # My Queue uses (ENGINEER_OVERRIDE) so the allow-list can be tested
        # without SAML.
        user_email = os.getenv("ENGINEER_OVERRIDE", "")
        if not user_email:
            return True
    allowed = get_allowed_users(setting)
    if not allowed:
        return False
    return user_email.strip().lower() in allowed


def get_agentic_ui_allowed_users():
    """Return the ``agentic_ui_allowed_users`` allow-list.

    Those users may access the agentic UI (``/agent`` page and ``/api/ai/*``
    endpoints).
    """
    return get_allowed_users("agentic_ui_allowed_users")


def agentic_ui_access_allowed(user_email):
    """Check whether a user may access the agentic UI (``/agent`` and ``/api/ai/*``)."""
    return user_access_allowed(user_email, "agentic_ui_allowed_users")


def status_summary_edit_allowed(user_email):
    """Check whether a user may edit the Status Summary of a card.

    Editors are listed in the ``status_summary_editors`` setting.
    """
    return user_access_allowed(user_email, "status_summary_editors")


def split_status_summary(status_summary):
    """Split a Status Summary into its body and its signature line.

    The signature is the last line, e.g.
    ``*Last Update/Status Check*: {{2026-12-14}} Jane Doe``. Jira's editor
    writes the bold markers as ``{*}...{*}``, and older summaries use variants
    such as ``*Last Update*:`` or ``*Update/Status Check*:``: they are
    signatures too.

    Args:
        status_summary: Status Summary text, as stored in Jira, or None.

    Returns:
        tuple: (body, signature). The signature is None when there is none.
    """
    lines = (status_summary or "").rstrip().splitlines()
    if lines and STATUS_SIGNATURE_RE.match(lines[-1]):
        return "\n".join(lines[:-1]).rstrip(), lines[-1].strip()
    return "\n".join(lines), None


def status_signature(name, date):
    """Return the signature line closing a Status Summary."""
    return "*Last Update/Status Check*: {{%s}} %s" % (date.isoformat(), name)


def replace_jira_mentions(text, names):
    """Replace the JIRA user mentions of a text with the users' names.

    Args:
        text: text in JIRA wiki markup
        names: display names keyed by account id. A mention of a user
            missing from it is left as is.
    """
    return JIRA_MENTION_RE.sub(
        lambda mention: " " + names.get(mention.group(1), mention.group(0).strip()),
        text,
    )


def set_cfg():
    """Generate complete configuration from defaults and environment variables

    Creates the working configuration by combining default values with
    environment variable overrides. Loads settings for Red Hat Portal API,
    JIRA, email, Slack, PostgreSQL, and SAML authentication.

    Returns:
        dict: Complete configuration dictionary with all settings including:
            - API credentials and endpoints (Portal, JIRA, Bugzilla)
            - Email and Slack notification settings
            - Team member assignments
            - Database connection parameters
            - RBAC and authentication settings
            - Agentic UI access settings
            - Query and result limits
    """
    # Set the default configuration values
    cfg = set_defaults()

    # Override the defaults and configuration file settings
    # with any environmental settings
    trcfg = read_env_config(cfg.keys())
    for key, value in trcfg.items():
        cfg[key] = value

    # env overrides
    cfg["team"] = json.loads(os.environ.get("team")) if os.environ.get("team") else None
    # sources
    cfg["offline_token"] = os.environ.get("offline_token")  # portal
    cfg["redhat_api"] = os.environ.get("redhat_api")  # redhat api url
    cfg["graphql_api"] = os.environ.get("graphql_api") or "https://graphql.redhat.com"
    # Selection: account + product + subject saved-search.
    # JSON blob; see cfg/sample.env for the shape.
    cfg["saved_search"] = (
        json.loads(os.environ.get("saved_search"))
        if os.environ.get("saved_search")
        else None
    )
    cfg["max_portal_results"] = os.environ.get("max_portal_results")
    cfg["bz_key"] = os.environ.get("bz_key")
    cfg["sheet_id"] = os.environ.get("sheet_id")
    cfg["jira_escalations_project"] = os.environ.get("jira_escalations_project")
    cfg["jira_escalations_label"] = os.environ.get("jira_escalations_label")
    # email
    cfg["smtp"] = os.environ.get("smtp_server")
    cfg["from"] = os.environ.get("source_email")
    cfg["to"] = os.environ.get("notification_email")
    cfg["subject"] = os.environ.get("email_subject")
    cfg["alert_email"] = os.environ.get("alert_email")
    # slack
    cfg["slack_token"] = os.environ.get("slack_token")
    cfg["high_severity_slack_channel"] = os.environ.get("high_severity_slack_channel")
    cfg["low_severity_slack_channel"] = os.environ.get("low_severity_slack_channel")

    # jira
    cfg["sprintname"] = os.environ.get("jira_sprint")
    cfg["server"] = os.environ.get("jira_server")
    cfg["project"] = os.environ.get("jira_project")
    cfg["component"] = os.environ.get("jira_component")
    cfg["board"] = os.environ.get("jira_board")
    cfg["jira_query"] = os.environ.get("jira_query")
    cfg["max_jira_results"] = False
    cfg["username"] = os.environ.get("jira_username")
    cfg["password"] = os.environ.get("jira_pass")
    cfg["labels"] = (
        os.environ.get("jira_labels").split(",")
        if os.environ.get("jira_labels")
        else []
    )
    if os.environ.get("sla_settings"):
        cfg["sla_settings"] = json.loads(os.environ.get("sla_settings"))
    cfg["level4_accounts"] = get_level4_accounts()

    # postgres
    cfg["POSTGRESQL_USER"] = os.environ.get("POSTGRESQL_USER")
    cfg["POSTGRESQL_PASSWORD"] = os.environ.get("POSTGRESQL_PASSWORD")
    cfg["POSTGRESQL_SERVICE_HOST"] = os.environ.get("POSTGRESQL_SERVICE_HOST")
    cfg["POSTGRESQL_SERVICE_PORT"] = os.environ.get("POSTGRESQL_SERVICE_PORT")
    cfg["POSTGRESQL_DATABASE"] = os.environ.get("POSTGRESQL_DATABASE")
    # sso
    cfg["rbac"] = os.environ.get("rbac").split(",") if os.environ.get("rbac") else []
    # agentic ui (/agent page and /api/ai/* endpoints)
    cfg["agentic_ui_allowed_users"] = get_agentic_ui_allowed_users()
    cfg["max_to_create"] = os.environ.get("max_to_create")
    return cfg


def set_defaults():
    """Set default configuration values for the application

    Defines default values for all configuration parameters including SMTP
    settings, JIRA fields, team settings, API limits, and SLA thresholds.
    These defaults can be overridden by environment variables.

    Returns:
        dict: Dictionary containing default configuration values for:
            - Email settings (SMTP, from, to, subject)
            - JIRA settings (server, project, component, board, etc.)
            - Portal API field lists
            - Slack settings
            - API result limits
            - SLA day thresholds by severity level
    """
    defaults = {}
    defaults["smtp"] = "localhost"
    defaults["from"] = "dashboard@example.com"
    defaults["to"] = ""
    defaults["alert_email"] = "root@localhost"
    defaults["subject"] = "New Card(s) Have Been Created to Track Issues"
    defaults["sprintname"] = ""
    defaults["server"] = ""
    defaults["project"] = ""
    defaults["component"] = ""
    defaults["board"] = ""
    defaults["email"] = ""
    defaults["type"] = "Story"
    defaults["labels"] = ""
    defaults["level4_accounts"] = []
    defaults["priority"] = "High"
    defaults["points"] = 3
    defaults["password"] = ""
    defaults["card_action"] = "none"
    defaults["debug"] = "False"
    defaults["team"] = []
    defaults["fields"] = [
        "case_account_name",
        "case_summary",
        "case_number",
        "case_status",
        "case_owner",
        "case_severity",
        "case_createdDate",
        "case_lastModifiedDate",
        "case_bugzillaNumber",
        "case_description",
        "case_tags",
        "case_product",
        "case_version",
        "case_closedDate",
    ]
    defaults["slack_token"] = ""
    defaults["high_severity_slack_channel"] = ""
    defaults["low_severity_slack_channel"] = ""
    defaults["max_jira_results"] = False
    defaults["max_portal_results"] = 5000
    defaults["sla_settings"] = {
        "days": {"Urgent": 14, "High": 20, "Normal": 90, "Low": 180},
        "partners": [],
    }
    return defaults


def slack_notify(ini, notification_content):
    """Send Slack notifications for new cases

    Posts notifications to Slack channels based on case severity. High/urgent
    severity cases (1-2) go to high_severity_slack_channel, others go to
    low_severity_slack_channel. Mentions assignees using their Slack user ID
    and posts case descriptions as threaded replies.

    Args:
        ini: Configuration dictionary containing slack_token, team info, and
            channel settings
        notification_content: Dictionary of card notifications, each containing
            'body', 'assignee', 'severity', and 'description' keys

    Returns:
        None. Posts messages to Slack channels via API.
    """
    logging.warning("Notifying team on slack")
    logging.warning(notification_content)

    client = WebClient(token=ini["slack_token"])

    for card in notification_content:
        body = notification_content[card]["body"]

        user_id = None
        if notification_content[card]["assignee"]:
            for member in ini["team"]:
                if member["name"] == notification_content[card]["assignee"]:
                    user_id = member["slack_user"]

        # Add ping
        if user_id:
            body = re.sub(
                r"It is initially being tracked by.*",
                f"It is initially being tracked by <@{user_id}>",
                body,
                1,
            )

        # Get severity #. Ex: "3 (Normal)" => "3"
        severity = re.search(r"\d+", notification_content[card]["severity"])

        # Posting Summaries
        if severity and int(severity.group()) < 3:
            channel = ini["high_severity_slack_channel"]
        else:
            channel = ini["low_severity_slack_channel"]
        try:
            client.chat_postMessage(channel=channel, text=body)
        except SlackApiError as slack_error:
            logging.warning("failed to post to slack: %s", slack_error)


def make_pie_dict(stats):
    """Transform statistics into format suitable for pie chart rendering

    Converts statistics dictionary into a simplified structure with separate
    keys and values lists for by_severity and by_status categories, suitable
    for chart libraries.

    Args:
        stats: Statistics dictionary containing 'by_severity' and 'by_status'
            sub-dictionaries

    Returns:
        dict: Dictionary with 'by_severity' and 'by_status' keys, each
            containing a tuple of (labels_list, values_list)
    """
    return {
        "by_severity": (
            list(stats["by_severity"].keys()),
            list(stats["by_severity"].values()),
        ),
        "by_status": (
            list(stats["by_status"].keys()),
            list(stats["by_status"].values()),
        ),
    }


def get_fake_data(path="data/fake_data.json"):
    """Retrieve fake data from JSON file

    Args:
        path (str, optional): Path to JSON. Defaults to "data/fake_data.json".

    Returns:
        dict: Dictionary that contains deserialized JSON data
    """
    path = os.path.abspath(path)
    with open(path, encoding="utf-8") as fake_data:
        data = json.load(fake_data)
    return data


def make_headers(token):
    """Builds the HTTP headers for API requests

    Args:
        token(str): A valid bearer token

    Returns:
        dict: valid headers for use with the requests module
    """
    headers = {"Accept": "application/json", "Authorization": "Bearer " + token}
    return headers


def int_or_none(value):
    """Coerce a config value to a positive int, or None when unset/invalid.

    ``max_portal_results`` and ``graphql_population_workers`` arrive as strings
    from the environment; treat a missing, non-numeric or non-positive value as
    "unset".

    Args:
        value: the raw config value (str, int or None).

    Returns:
        int or None: the positive integer, or None when there is no valid value.
    """
    try:
        result = int(value)
    except (TypeError, ValueError):
        return None
    return result if result > 0 else None


def is_support_case_number(case_number):
    """Return True if the value looks like a Red Hat support case number.

    Real support cases are all-digit numbers (often zero-padded, e.g.
    ``04542750``). The saved search occasionally also returns other record
    types (e.g. ``EN-*`` escalation notifications) which cannot be hydrated
    via the Hydra ``case(id)`` query (they 404) and must never become JIRA
    cards, so they are filtered out where the cases cache is built.

    Args:
        case_number: the raw case identifier from the saved search.

    Returns:
        bool: True when the value is an all-digit support case number.
    """
    return isinstance(case_number, str) and case_number.isdigit()


def chunked(items, size):
    """Yield successive ``size``-length chunks of ``items``."""
    for start in range(0, len(items), size):
        yield items[start : start + size]


def unescape_api_text(value):
    """Unescape an HTML-entity-encoded string from the API.

    Free-text fields come back entity-encoded (``&quot;manifest invalid&quot;``)
    exactly as ``Body__c`` does. Stored raw, the template escapes the ampersand
    again and the dashboard literally shows ``&quot;``.
    """
    return html.unescape(value) if isinstance(value, str) else value


def _comment_author_type(node):
    """Classify a comment's author as Customer, Associate or Internal.

    Returns None when neither flag came back at all. Defaulting that to
    "Internal" would be dangerous: My Queue discards Red Hat-side comments, so
    a field-level-security change that stopped returning these flags would
    class every portal comment as internal and silently empty every engineer's
    queue. Both flags present and false is a real internal comment.
    """
    customer = (node.get("IsCustomer__c") or {}).get("value")
    associate = (node.get("IsAssociate__c") or {}).get("value")
    if customer:
        return "Customer"
    if associate:
        return "Associate"
    if customer is None and associate is None:
        return None
    return "Internal"


def _visibility_to_is_public(node):
    """Map a comment node's ``Visibility__c`` picklist to a public/private flag.

    Returns True for "Public", False for any other value the API sends, and None
    when the field is absent or null (unknown, not "private").
    """
    visibility = (node.get("Visibility__c") or {}).get("value")
    if visibility is None:
        return None
    return visibility == "Public"


def uiapi_comment_to_dict(node):
    """Flatten a UIAPI ``RedHatSupportCaseComment__c`` node into a comment dict.

    Args:
        node: a ``RedHatSupportCaseComment__c`` node (``Body__c`` /
            ``IsCustomer__c`` / ``IsAssociate__c`` / ``CreatedDate`` / ...).

    Returns:
        dict: ``{"commentBody": str, "createdBy": str, "createdByType": str|None,
        "isPublic": bool|None, "createdDate": str|None}``. ``commentBody`` is
        Markdown. ``createdByType`` is "Customer", "Associate", "Internal", or
        None when the author flags are absent.
        ``isPublic`` is ``Visibility__c == "Public"`` (customer-visible), or
        ``None`` when the field carries no value at all.
    """
    created_by_type = _comment_author_type(node)
    # Body__c comes back HTML-entity-escaped (``&lt;p&gt;...``). Unescape to real
    # HTML, then convert to Markdown so the frontend renders clean, consistent
    # formatting (and never injects raw customer HTML). script/style are dropped.
    body = (node.get("Body__c") or {}).get("value") or ""
    markdown_body = markdownify(html.unescape(body), strip=["script", "style"])
    return {
        "commentBody": markdown_body.strip(),
        "createdBy": ((node.get("CreatedBy") or {}).get("Name") or {}).get("value")
        or "unknown",
        "createdByType": created_by_type,
        # Visibility__c is the authoritative public/private picklist: "Public"
        # -> public, any other value -> private. A missing/null field means the
        # API told us nothing, which is reported as None (unknown) rather than
        # as "private" - storing a guessed False would badge the whole history
        # "private" if the field ever stops being returned.
        "isPublic": _visibility_to_is_public(node),
        "createdDate": (node.get("CreatedDate") or {}).get("value"),
    }


def format_date(the_date):
    """Converts a date string in to the required format

    Args:
        date(str): A date stored as a string

    Returns:
        datetime.date: A datetime object
    """
    formatted_date = datetime.datetime.strptime(the_date, "%Y-%m-%dT%H:%M:%SZ")
    return formatted_date


def format_comment(comment):
    """Format a JIRA comment for HTML display with clickable links

    Converts JIRA text formatting to HTML by:
    - Converting plain URLs to clickable anchor tags
    - Converting JIRA [text|url] link syntax to HTML anchor tags
    - Setting links to open in new tabs (target='_blank')

    Args:
        comment: JIRA comment object with body attribute

    Returns:
        str: HTML-formatted comment body with clickable links
    """
    body = comment.body
    body = re.sub(
        (
            r"(?<!\||\s)\s*?((http|ftp|https):\/\/([\w_-]+(?:(?:\.[\w_-]+)+))"
            r"([\w.,@?^=%&:\/~+#-]*[\w@?^=%&\/~+#-])?)"
        ),
        '<a href="' + r"\g<0>" + "\" target='_blank'>" + r"\g<0>" "</a>",
        body,
    )
    body = re.sub(
        (
            r'\[([\s\w!"#$%&\'()*+,-.\/:;<=>?@[^_`{|}~]*?\s*?)\|\s*?'
            r"((http|ftp|https):\/\/([\w_-]+(?:(?:\.[\w_-]+)+))"
            r"([\w.,@?^=%&:\/~+#-]*[\w@?^=%&\/~+#-])?[\s]*)\]"
        ),
        '<a href="' + r"\2" + "\" target='_blank'>" + r"\1" + "</a>",
        body,
    )
    return body
