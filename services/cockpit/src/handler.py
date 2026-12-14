"""
MEET_RUDI platform cockpit — meetrudi-internal-prod-cockpit (Function URL, and admin.meetrudi.eu
through an API Gateway custom domain once its certificate exists).

One Lambda in eu-central-1 serves the cockpit's page, its files and its API from the same origin
(cockpit.md §1: internal plane, EU-hosted):

  GET  /                      the page (web/cockpit/index.html)
  GET  /static/...            its script, styles, brand fonts and images
  GET  /api/health            liveness, no sign-in
  POST /api/auth/...          start, verify, reset-start, reset-finish, sign-out
  GET  /api/me | /api/index   the signed-in person; names and ids for search
  GET  /api/page/<name>       everything one page shows (one Lambda run per page view)
  POST /api/action            one action, checked, reasoned and audited
  GET  /api/export?kind=      CSV (audit, tenants, margin), itself audited

A direct invoke with {"selfcheck": true} (aws lambda invoke, which needs IAM; the Function URL
always sends an HTTP event, so the page and the public cannot reach it) answers which AWS reads
the function's role allows, without any of the data: the check for USER-TODO #7 and #10 and for
the role that will replace meetrudi-lambda-runner.

{"limits_check": true}, sent every hour by the stack's EventBridge rule (never by the web, for
the same reason), checks the AI services' credits and limits (limits.py).

{"onboarding_access": {...}} and {"onboarding_complete": {...}} come from the welcome zone's
Lambda (stack meetrudi-internal-prod-welcome-zone, role meetrudi-lambda-runner, let in by the
template's WelcomeZoneInvoke permission): may an address open a tenant's welcome zone, and the
tenant sent it (Shaping → Onboarded, a notice to the team).

{"enable_auto": {...}} is this function invoking itself asynchronously after such a send while
automatic enabling is on (enable.py): the submission applied, the tenant's own texts sent to
Meta. The cockpit reaches the edge's admin function (EDGE_ADMIN_FUNCTION) by direct invoke.

On its own origin the session token travels only in a `__Host-` cookie (HttpOnly, Secure,
SameSite=Strict). Every POST must carry `X-Cockpit: 1` and JSON, and a cross-site Origin is
refused: a page elsewhere cannot act with somebody's session.

One other origin is let in: the copy of the page on GitHub Pages (COCKPIT_PAGES_URL, decision
#50). A browser does not send the cookie across sites, so for that origin alone the sign-in
answers the token in its body; the page keeps it for the tab (sessionStorage) and sends it as
`Authorization: Bearer`. CORS headers go to that origin only, never with credentials. The cost,
accepted by the user: a script that got into that page could read the token, which the
HttpOnly cookie never shows to a script.
"""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import traceback
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import boto3
from app import BadRequest, Cockpit, Forbidden
from auth import ACCOUNTS_KEY, Accounts, AuthError, SesMailer, admins_from_env
from awsreads import AwsReads
from backbone import from_env as backbone_from_env
from enable import lambda_invoker
from rudi_platform.naming import tenant_name
from s3docs import Conflict, Docs

REGION = os.environ.get("AWS_REGION", "eu-central-1")
DATA_BUCKET = os.environ.get("DATA_BUCKET", "")
RELEASE = os.environ.get("RELEASE", "")
STATIC_DIR = os.environ.get(
    "COCKPIT_STATIC", os.path.join(os.path.dirname(__file__), "..", "static")
)
COOKIE = "__Host-rudi_cockpit"
MAX_BODY = 64 * 1024


def _origin_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else ""


# The GitHub Pages copy of the page, e.g. https://meet-rudi.github.io/start-up-app/cockpit/.
PAGES_URL = os.environ.get("COCKPIT_PAGES_URL", "")
PAGES_ORIGIN = _origin_of(PAGES_URL)
# Where a mail sent without a request (the hourly check) sends people: admin.meetrudi.eu once
# it exists, else the Pages copy.
LINK = os.environ.get("COCKPIT_LINK", "") or PAGES_URL

CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; font-src 'self'; connect-src 'self'; form-action 'self'; "
    "frame-ancestors 'none'; base-uri 'none'"
)
SECURITY = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Strict-Transport-Security": "max-age=31536000",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}

_clients: dict[str, Any] = {}

# The edge's admin function, invoked by the Enable step (enable.py; the edge stack lets this
# function's role in). The name is built by rudi_platform.naming unless the stack sets it.
EDGE_ADMIN_FUNCTION = os.environ.get("EDGE_ADMIN_FUNCTION", "") or tenant_name(
    "prod", "pool", "edge-whatsapp-admin"
)
# One answer within the function's 30 seconds, never retried: a retry could submit a template
# or issue codes twice.
EDGE_READ_TIMEOUT_S = 25


def client(name: str, region: str = "") -> Any:
    key = f"{name}@{region or REGION}"
    if key not in _clients:
        _clients[key] = boto3.client(name, region_name=region or REGION)
    return _clients[key]


def _edge_client() -> Any:
    if "edge-lambda" not in _clients:
        try:
            from botocore.config import Config

            config = Config(
                read_timeout=EDGE_READ_TIMEOUT_S,
                connect_timeout=5,
                retries={"max_attempts": 0},
            )
            _clients["edge-lambda"] = boto3.client(
                "lambda", region_name=REGION, config=config
            )
        except ImportError:  # tests: the stub boto3
            _clients["edge-lambda"] = boto3.client("lambda", region_name=REGION)
    return _clients["edge-lambda"]


def edge_invoke(payload: dict[str, Any]) -> Any:
    return lambda_invoker(_edge_client(), EDGE_ADMIN_FUNCTION)(payload)


def self_invoke(event: dict[str, Any]) -> None:
    """This function, asynchronously, with `event` (the Enable step's automatic run)."""
    name = os.environ.get("AWS_LAMBDA_FUNCTION_NAME", "")
    if not name:
        raise RuntimeError("not running as a Lambda function")
    client("lambda").invoke(
        FunctionName=name,
        InvocationType="Event",
        Payload=json.dumps(event).encode("utf-8"),
    )


def _resp(
    status: int,
    body: Any,
    headers: dict[str, str] | None = None,
    cookies: list[str] | None = None,
) -> dict[str, Any]:
    out = {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json; charset=utf-8",
            "Cache-Control": "no-store",
            **SECURITY,
            **(headers or {}),
        },
        "body": json.dumps(body, ensure_ascii=False, default=str),
    }
    if cookies:
        out["cookies"] = cookies
    return out


def _error(status: int, message: str) -> dict[str, Any]:
    return _resp(status, {"error": message})


def _session_cookie(token: str) -> str:
    return f"{COOKIE}={token}; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=43200"


def _clear_cookie() -> str:
    return f"{COOKIE}=; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=0"


def _headers(event: dict[str, Any]) -> dict[str, str]:
    return {k.lower(): v for k, v in (event.get("headers") or {}).items()}


def _pages(event: dict[str, Any]) -> str:
    """The GitHub Pages origin when the request comes from that copy of the page, else ""."""
    h = _headers(event)
    origin = h.get("origin", "")
    if PAGES_ORIGIN and origin == PAGES_ORIGIN != "https://" + h.get("host", ""):
        return origin
    return ""


def _token(event: dict[str, Any]) -> str:
    """The session token: the cookie on the cockpit's own origin, the bearer header from Pages."""
    for c in event.get("cookies") or []:
        name, _, value = c.partition("=")
        if name.strip() == COOKIE:
            return value.strip()
    scheme, _, value = _headers(event).get("authorization", "").partition(" ")
    return value.strip() if scheme.lower() == "bearer" else ""


def _signed_in(event: dict[str, Any], token: str) -> dict[str, Any]:
    """A sign-in's answer: the cookie on the own origin, the token in the body for Pages only."""
    if _pages(event):
        return _resp(200, {"ok": True, "token": token})
    return _resp(200, {"ok": True}, cookies=[_session_cookie(token)])


def _cors(origin: str) -> dict[str, str]:
    return {
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Expose-Headers": "Content-Disposition",
        "Vary": "Origin",
    }


def _static(path: str) -> dict[str, Any]:
    rel = path[len("/static/") :] if path.startswith("/static/") else "index.html"
    root = os.path.realpath(STATIC_DIR)
    full = os.path.realpath(os.path.join(root, rel))
    if not full.startswith(root + os.sep) or not os.path.isfile(full):
        return _error(404, "Not found.")
    ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
    if full.endswith(".woff2"):
        ctype = "font/woff2"
    with open(full, "rb") as fh:
        data = fh.read()
    text = ctype.startswith("text/") or ctype in (
        "application/javascript",
        "image/svg+xml",
    )
    if ctype.startswith("text/") or ctype == "application/javascript":
        ctype += "; charset=utf-8"
    cache = "no-cache" if rel == "index.html" else "public, max-age=300"
    return {
        "statusCode": 200,
        "headers": {"Content-Type": ctype, "Cache-Control": cache, **SECURITY},
        "body": data.decode("utf-8")
        if text
        else base64.b64encode(data).decode("ascii"),
        "isBase64Encoded": not text,
    }


def _body(event: dict[str, Any]) -> dict[str, Any]:
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8")
    if len(raw) > MAX_BODY:
        raise BadRequest("Too much data.", 413)
    try:
        data = json.loads(raw or "{}")
    except ValueError as e:
        raise BadRequest("Send JSON.") from e
    if not isinstance(data, dict):
        raise BadRequest("Send a JSON object.")
    return data


def _from_page(event: dict[str, Any]) -> bool:
    """A POST from the cockpit page: its header, JSON, and its own origin or the Pages copy's."""
    headers = _headers(event)
    if headers.get("x-cockpit") != "1":
        return False
    if "application/json" not in headers.get("content-type", ""):
        return False
    origin = headers.get("origin", "")
    host = headers.get("host", "")
    return not origin or origin == "https://" + host or bool(_pages(event))


def build(event: dict[str, Any]) -> tuple[Accounts, Cockpit]:
    docs = Docs(client("s3"), DATA_BUCKET)
    host = _headers(event).get("host", "")
    if _pages(event):
        base = PAGES_URL
    elif host:
        base = f"https://{host}/"
    else:  # the hourly check: no request, so the address the stack names
        base = LINK
    mailer = SesMailer(
        client("ses"),
        os.environ.get("MAIL_FROM", ""),
        os.environ.get("MAIL_FROM_NAME", ""),
        base_url=base,
    )
    accounts = Accounts(docs, mailer, admins_from_env())
    return accounts, Cockpit(
        docs,
        accounts,
        client,
        release=RELEASE,
        link=base,
        invite_to=os.environ.get("ONBOARDING_INVITE_TO", "").strip(),
        onboarding_url=os.environ.get("ONBOARDING_URL", "").strip(),
        notify_to=os.environ.get("ONBOARDING_NOTIFY_TO", ""),
        notify_cc=os.environ.get("ONBOARDING_NOTIFY_CC", ""),
        edge_invoke=edge_invoke,
        self_invoke=self_invoke,
        # PlanetScale (migration 0005): on when DB_HOST is set; connects on first use only.
        backbone=backbone_from_env(lambda: client("secretsmanager"), docs),
    )


def onboarding_invite(params: dict[str, Any]) -> dict[str, Any]:
    """A request's onboarding invitation, sent again or ahead of "Create tenant", to the team's
    address (app.Cockpit.resend_onboarding_invite). Only a direct invoke of the function sends
    {"onboarding_invite": {"request_id": "prs_...", "slug": "...", "name": "..."}}; a Function URL
    request always carries requestContext. Answers ids and outcome only."""
    try:
        _accounts, cockpit = build({})
        out = cockpit.resend_onboarding_invite(
            str(params.get("request_id", "")),
            str(params.get("slug", "")),
            str(params.get("name", "")),
        )
    except Exception as e:  # noqa: BLE001 - the caller reads the outcome
        print(f"onboarding.invite_invoke failed error={type(e).__name__}")
        return {"release": RELEASE, "ok": False, "error": type(e).__name__}
    return {"release": RELEASE, **out}


def onboarding_access(params: dict[str, Any]) -> dict[str, Any]:
    """{"onboarding_access": {"slug": "...", "email": "..."}} from the welcome zone's Lambda: may
    this address open the tenant's welcome zone (app.Cockpit.onboarding_access)? Only a direct
    invoke sends it; a Function URL request always carries requestContext. Answers {"ok": bool},
    the same for an unknown tenant and a wrong address, and "error" only when the cockpit itself
    failed. The address is never logged or answered."""
    try:
        _accounts, cockpit = build({})
        ok = cockpit.onboarding_access(
            str(params.get("slug", "")), str(params.get("email", ""))
        )
    except Exception as e:  # noqa: BLE001 - the caller reads the outcome
        print(f"onboarding.access_invoke failed error={type(e).__name__}")
        return {"ok": False, "error": type(e).__name__}
    return {"ok": ok}


def onboarding_complete(params: dict[str, Any]) -> dict[str, Any]:
    """{"onboarding_complete": {"slug", "email", "submission", "submitted_at"}} from the welcome
    zone's Lambda when the tenant sends it (app.Cockpit.onboarding_complete). Direct invoke only,
    like onboarding_access. Answers {"ok": false} for an address that does not match, else
    {"ok": true, "moved": bool, "stage": int, "mailed": bool}."""
    try:
        _accounts, cockpit = build({})
        return cockpit.onboarding_complete(
            str(params.get("slug", "")),
            str(params.get("email", "")),
            str(params.get("submission", "")),
            str(params.get("submitted_at", "")),
        )
    except Exception as e:  # noqa: BLE001 - the caller reads the outcome and may send again
        print(f"onboarding.complete_invoke failed error={type(e).__name__}")
        return {"ok": False, "error": type(e).__name__}


def onboarding_progress(params: dict[str, Any]) -> dict[str, Any]:
    """{"onboarding_progress": {"slug", "email", "draft"}} from the welcome zone's Lambda after a
    saved step (app.Cockpit.onboarding_progress). Direct invoke only, sent asynchronously, like
    onboarding_complete. Answers ids and outcome only; the address is never logged."""
    try:
        _accounts, cockpit = build({})
        return cockpit.onboarding_progress(
            str(params.get("slug", "")),
            str(params.get("email", "")),
            str(params.get("draft", "")),
        )
    except Exception as e:  # noqa: BLE001 - an async save: the S3 draft stands
        print(f"onboarding.progress_invoke failed error={type(e).__name__}")
        return {"ok": False, "error": type(e).__name__}


def enable_auto(params: dict[str, Any]) -> dict[str, Any]:
    """{"enable_auto": {"slug", "submission"}}: the Enable step's automatic run, started by this
    function for itself after a welcome-zone send with Automate on (app.Cockpit.onboarding_
    complete). Direct invoke only, like the events above. Answers ids and counts only."""
    try:
        _accounts, cockpit = build({})
        return cockpit.run_enable_auto(
            str(params.get("slug", "")), str(params.get("submission", ""))
        )
    except Exception as e:  # noqa: BLE001 - an async run: no retry storm, the page shows it
        print(f"enable.auto_invoke failed error={type(e).__name__}")
        return {"ok": False, "error": type(e).__name__}


def backbone_sync() -> dict[str, Any]:
    """{"backbone_sync": true}: every tenant's stage and the shared libraries into PlanetScale
    (app.Cockpit.sync_backbone). deploy.py sends it after each cockpit deploy; the Function URL
    cannot (it always carries requestContext). Answers counts and reasons only."""
    try:
        _accounts, cockpit = build({})
        out = cockpit.sync_backbone(None)
    except Exception as e:  # noqa: BLE001 - the caller prints the outcome
        print(f"backbone.sync_invoke failed error={type(e).__name__}")
        return {"release": RELEASE, "ok": False, "error": type(e).__name__}
    return {"release": RELEASE, **out}


def limits_check() -> dict[str, Any]:
    """The hourly check of the AI services' credits and limits (an EventBridge schedule sends
    {"limits_check": true}; nothing from the web can). Answers counts only."""
    try:
        _accounts, cockpit = build({})
        out = cockpit.limits.check("schedule")
    except Exception as e:  # noqa: BLE001 - no retry storm: the next hour checks again
        print(f"limits.check failed error={type(e).__name__}")
        return {"release": RELEASE, "ok": False, "error": type(e).__name__}
    return {"release": RELEASE, "ok": True, **out}


class _Recorded:
    """An AWS client that keeps the message of each refusal (role and action, never data)."""

    def __init__(self, real: Any, refusals: list[str]) -> None:
        self.real, self.refusals = real, refusals

    def __getattr__(self, attr: str) -> Any:
        fn = getattr(self.real, attr)

        def call(*a: Any, **k: Any) -> Any:
            try:
                return fn(*a, **k)
            except Exception as e:
                if "NoSuchKey" not in type(e).__name__:
                    self.refusals.append(str(e)[:400])
                raise

        return call


def selfcheck() -> dict[str, Any]:
    """Which AWS reads this function's role allows: "ok", or what it waits for, with AWS's own
    refusal messages. Never the data."""
    refusals: list[str] = []
    docs = Docs(client("s3"), DATA_BUCKET)
    reads = AwsReads(lambda n, region="": _Recorded(client(n, region), refusals), docs)
    out: dict[str, Any] = {}
    try:
        docs.read(ACCOUNTS_KEY)
        out["data_bucket"] = "ok"
    except Exception as e:  # noqa: BLE001
        out["data_bucket"] = type(e).__name__
    for label, run in (
        ("cloudwatch", lambda: reads.lambda_figures(hours=1)),
        ("lambda_settings", reads.quotas),
        ("stacks", reads.stacks),
        ("aws_costs", reads.aws_costs),
        ("arena", reads.arena),
        ("ses_quota", reads.send_quota),
    ):
        got = run()
        out[label] = (
            "ok" if got.get("available") else got.get("needs") or got.get("error", "?")
        )
    return {"release": RELEASE, "reads": out, "refusals": refusals}


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    if "requestContext" not in event and event.get("selfcheck") is True:
        return selfcheck()
    if "requestContext" not in event and event.get("limits_check") is True:
        return limits_check()
    if "requestContext" not in event and event.get("backbone_sync") is True:
        return backbone_sync()
    if "requestContext" not in event and isinstance(
        event.get("onboarding_invite"), dict
    ):
        return onboarding_invite(event["onboarding_invite"])
    if "requestContext" not in event and isinstance(
        event.get("onboarding_access"), dict
    ):
        return onboarding_access(event["onboarding_access"])
    if "requestContext" not in event and isinstance(
        event.get("onboarding_complete"), dict
    ):
        return onboarding_complete(event["onboarding_complete"])
    if "requestContext" not in event and isinstance(
        event.get("onboarding_progress"), dict
    ):
        return onboarding_progress(event["onboarding_progress"])
    if "requestContext" not in event and isinstance(event.get("enable_auto"), dict):
        return enable_auto(event["enable_auto"])
    out = _route(event)
    origin = _pages(event)
    if origin and (event.get("rawPath") or "").startswith("/api/"):
        out["headers"] = {**(out.get("headers") or {}), **_cors(origin)}
    return out


def _route(event: dict[str, Any]) -> dict[str, Any]:
    http = (event.get("requestContext") or {}).get("http") or {}
    method = http.get("method", "GET")
    path = event.get("rawPath") or "/"
    try:
        if method == "OPTIONS":
            if not _pages(event) or not path.startswith("/api/"):
                return _error(403, "Refused.")
            return {
                "statusCode": 204,
                "headers": {
                    "Access-Control-Allow-Methods": "GET, POST",
                    "Access-Control-Allow-Headers": "authorization, content-type, x-cockpit",
                    "Access-Control-Max-Age": "600",
                },
                "body": "",
            }
        if method == "GET" and (path == "/" or path.startswith("/static/")):
            return _static(path)
        if path == "/api/health":
            return _resp(200, {"ok": True, "release": RELEASE})
        if not path.startswith("/api/"):
            return _error(404, "Not found.")
        if method == "POST" and not _from_page(event):
            return _error(
                403, "Refused: this request did not come from the cockpit page."
            )
        accounts, cockpit = build(event)
        if path.startswith("/api/auth/"):
            return _auth(event, path, accounts, cockpit)
        me = accounts.session(_token(event))
        if me is None:
            return _resp(
                401,
                {"error": "Please sign in.", "signed_out": True},
                cookies=[_clear_cookie()],
            )
        query = dict(parse_qsl(event.get("rawQueryString") or ""))
        if method == "GET" and path == "/api/me":
            return _resp(200, cockpit.me(me))
        if method == "GET" and path == "/api/index":
            return _resp(200, cockpit.index(me))
        if method == "GET" and path.startswith("/api/page/"):
            return _resp(200, cockpit.page(me, path[len("/api/page/") :], query))
        if method == "POST" and path == "/api/action":
            return _resp(200, cockpit.act(me, _body(event)))
        if method == "GET" and path == "/api/export":
            text, name = cockpit.export(me, query.get("kind", ""))
            return {
                "statusCode": 200,
                "body": text,
                "headers": {
                    "Content-Type": "text/csv; charset=utf-8",
                    "Content-Disposition": f'attachment; filename="{name}"',
                    "Cache-Control": "no-store",
                    **SECURITY,
                },
            }
        return _error(404, "Not found.")
    except AuthError as e:
        return _error(e.status, e.message)
    except BadRequest as e:
        return _error(e.status, e.message)
    except Forbidden:
        return _error(403, "Your role does not allow this.")
    except Conflict:
        return _error(
            409, "Someone else changed this at the same moment. Reload and try again."
        )
    except Exception as e:  # noqa: BLE001 - never leak internals to the page
        print(f"cockpit.error path={path} type={type(e).__name__}")
        traceback.print_exc()
        return _error(500, "Something went wrong. It is logged; try again.")


def _auth(
    event: dict[str, Any], path: str, accounts: Accounts, cockpit: Cockpit
) -> dict:
    action = path[len("/api/auth/") :]
    body = _body(event) if event.get("body") else {}
    if action == "start":
        challenge = accounts.start(
            str(body.get("email", "")), str(body.get("password", ""))
        )
        return _resp(200, {"challenge": challenge})
    if action == "verify":
        token, acc = accounts.verify(
            str(body.get("challenge", "")), str(body.get("code", ""))
        )
        cockpit.audit.add(acc, "auth.sign_in", target=acc["id"])
        return _signed_in(event, token)
    if action == "reset-start":
        challenge = accounts.start_set_password(str(body.get("email", "")))
        return _resp(200, {"challenge": challenge})
    if action == "reset-finish":
        token, acc = accounts.set_password(
            str(body.get("challenge", "")),
            str(body.get("code", "")),
            str(body.get("password", "")),
        )
        cockpit.audit.add(acc, "auth.password_set", target=acc["id"])
        return _signed_in(event, token)
    if action == "sign-out":
        token = _token(event)
        me = accounts.session(token)
        if me:
            accounts.end(token)
            cockpit.audit.add(me, "auth.sign_out", target=me["id"])
        return _resp(200, {"ok": True}, cookies=[_clear_cookie()])
    return _error(404, "Not found.")


mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("text/css", ".css")
