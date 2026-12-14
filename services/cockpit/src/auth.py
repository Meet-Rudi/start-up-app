"""
MEET_RUDI platform cockpit — platform accounts, sign-in and roles (cockpit.md A1–A3).

Sign-in is an e-mail and a password, then a 6-digit one-time code e-mailed through SES (the same
EU sender as the other consoles). A session lasts 30 minutes of inactivity and 12 hours at most;
its token lives only in an HttpOnly cookie and is stored as its SHA-256.

The first super-admins are the addresses in COCKPIT_ADMINS (deploy.local.json, cockpit_admins):
they set their password with "First time here" (an e-mailed code), like anyone a super-admin
invites. There is no password in any secret or file.

Stored under platform/cockpit/access/ (objects of no tenant, decision #41):
  accounts.json                 every platform account (password as PBKDF2-SHA256)
  sign-ins/sgn_….json           a pending one-time code (its SHA-256), 10 minutes, 5 tries
  sessions/<sha256>.json        a session, by the hash of its token
Logs carry account ids and outcomes only, never an address, a password or a code.
"""

from __future__ import annotations

import base64
import contextlib
import datetime
import hashlib
import hmac
import os
import secrets
from typing import Any

from rudi_platform.ids import Cat, new_id
from rudi_platform.naming import platform_s3_key
from s3docs import Docs

PBKDF2_ROUNDS = 600_000
CODE_MINUTES = 10
CODE_TRIES = 5
IDLE_MINUTES = 30
MAX_HOURS = 12
FAILED_LOGINS_LOCK = 5
LOCK_MINUTES = 15
TOUCH_SECONDS = 60

ACCOUNTS_KEY = platform_s3_key("cockpit", "access", "accounts.json")

# Roles as the cockpit's v1 knows them (A2). The finance role stays with the super-admin for now
# (decided 2026-12-03); roles as data in PlanetScale come with A4 in v2.
PERMISSIONS: dict[str, str] = {
    "tenants.read": "See tenants, clones and their stage",
    "tenants.manage": "Change a tenant's owner, next step, criteria and settings",
    "stage.move": "Move a tenant's stage, or ask for a move",
    "stage.approve": "Approve a move someone else asked for",
    "requests.read": "See requests and their answers",
    "requests.contact": "See a requester's contact details (audited)",
    "requests.manage": "Review, decline or plan a call",
    "warroom.enter": "Open a tenant's war room (states and timings, never text)",
    "conversation.intervene": "Pause, resume, hand over a conversation",
    "tenant.controls": "Pause a tenant's replies, proactive messages or calls",
    "routes.manage": "Change a tenant's model route",
    "skills.read": "See the skill catalogue",
    "skills.propose": "Propose a catalogue entry or an improvement",
    "skills.approve": "Approve a proposed catalogue entry",
    "ops.read": "See operations, channels and AI",
    "ops.manage": "Acknowledge and assign alerts; check the AI services now",
    "limits.manage": "Change the warning and critical levels of the AI services",
    "money.read": "See revenue, contracts, costs and margin",
    "money.manage": "Change prices, contracts, costs and budgets",
    "compliance.read": "See contracts' DPA state and sub-processors",
    "accounts.manage": "Invite, lock and remove platform accounts",
    "audit.read": "Read and export the audit trail",
    "platform.read": "See the platform page",
    "platform.manage": "Write the cockpit's records and the shared libraries to the platform "
    "database",
    "enable.read": "See a tenant's Enable checklist",
    "enable.manage": "Apply a tenant's choices, submit its templates, issue test codes, run "
    "the smoke test",
    "enable.automate": "Switch automatic enabling on or off (platform-wide)",
}

ROLES: dict[str, dict[str, Any]] = {
    "super-admin": {
        "label": "Platform super-admin",
        "perms": sorted(PERMISSIONS),
    },
    "support": {
        "label": "Platform support",
        "perms": [
            "tenants.read",
            "tenants.manage",
            "stage.move",
            "stage.approve",
            "requests.read",
            "requests.contact",
            "requests.manage",
            "warroom.enter",
            "conversation.intervene",
            "tenant.controls",
            "skills.read",
            "ops.read",
            "ops.manage",
            "compliance.read",
            "audit.read",
            "enable.read",
        ],
    },
    "skill-tester": {
        "label": "Skill tester",
        "perms": [
            "tenants.read",
            "skills.read",
            "skills.propose",
            "ops.read",
            "warroom.enter",
        ],
    },
}


def now_utc() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def iso(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.UTC).isoformat(timespec="seconds")


def parse(value: str | None) -> datetime.datetime | None:
    if not value:
        return None
    try:
        dt = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=datetime.UTC)


def perms_of(role: str) -> set[str]:
    return set(ROLES.get(role, {}).get("perms", []))


# ---------------------------------------------------------------------------- passwords
def hash_password(password: str, rounds: int | None = None) -> str:
    rounds = rounds or PBKDF2_ROUNDS
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, rounds)
    salt_b64 = base64.b64encode(salt).decode()
    digest_b64 = base64.b64encode(digest).decode()
    return f"pbkdf2_sha256${rounds}${salt_b64}${digest_b64}"


def check_password(password: str, stored: str | None) -> bool:
    try:
        algo, rounds, salt_b64, digest_b64 = (stored or "").split("$")
        if algo != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), base64.b64decode(salt_b64), int(rounds)
        )
        return hmac.compare_digest(digest, base64.b64decode(digest_b64))
    except (ValueError, TypeError):
        return False


_DUMMY = None


def _burn_time(password: str) -> None:
    """Spend a password check's time on an unknown address, so timing does not tell."""
    global _DUMMY
    if _DUMMY is None:
        _DUMMY = hash_password("x")
    check_password(password, _DUMMY)


def password_problem(password: str) -> str:
    if len(password) < 12:
        return "Use at least 12 characters."
    if len(password) > 200:
        return "Use at most 200 characters."
    return ""


def _code_hash(challenge_id: str, code: str) -> str:
    return hashlib.sha256((f"{challenge_id}|{code}").encode()).hexdigest()


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def normal_email(value: str) -> str:
    value = (value or "").strip().lower()
    if len(value) > 320 or "@" not in value or value.startswith("@") or " " in value:
        return ""
    return value


class AuthError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class Accounts:
    """Platform accounts, sign-in challenges and sessions."""

    def __init__(
        self,
        docs: Docs,
        mailer: Any,
        admins: list[str] | None = None,
        clock: Any = now_utc,
    ) -> None:
        self.docs = docs
        self.mailer = mailer
        self.admins = [a for a in (normal_email(x) for x in (admins or [])) if a]
        self.clock = clock

    # ------------------------------------------------------------------ accounts
    def all(self) -> list[dict[str, Any]]:
        return self.docs.read(ACCOUNTS_KEY, {"accounts": []}).get("accounts", [])

    def by_id(self, account_id: str) -> dict[str, Any] | None:
        return next((a for a in self.all() if a["id"] == account_id), None)

    def by_email(self, email: str) -> dict[str, Any] | None:
        return next((a for a in self.all() if a["email"] == email), None)

    def _change(self, fn: Any) -> Any:
        return self.docs.update(ACCOUNTS_KEY, fn, lambda: {"accounts": []})

    @staticmethod
    def public(acc: dict[str, Any]) -> dict[str, Any]:
        """An account as other screens may show it (no hash, no counters)."""
        return {
            "id": acc["id"],
            "email": acc["email"],
            "display_name": acc.get("display_name") or acc["email"].split("@")[0],
            "role": acc.get("role", ""),
            "role_label": ROLES.get(acc.get("role", ""), {}).get(
                "label", acc.get("role", "")
            ),
            "status": acc.get("status", "active"),
            "has_password": bool(acc.get("password_hash")),
            "created_at": acc.get("created_at", ""),
            "invited_by": acc.get("invited_by", ""),
            "last_sign_in_at": acc.get("last_sign_in_at", ""),
            "locked_until": acc.get("locked_until", ""),
        }

    def invite(
        self, actor_id: str, email: str, display_name: str, role: str
    ) -> dict[str, Any]:
        email = normal_email(email)
        if not email:
            raise AuthError(400, "That is not an e-mail address.")
        if role not in ROLES:
            raise AuthError(400, "Unknown role.")

        def change(doc: dict[str, Any]) -> dict[str, Any]:
            for acc in doc["accounts"]:
                if acc["email"] == email and acc.get("status") != "removed":
                    raise AuthError(
                        409, "There is already an account for that address."
                    )
            acc = {
                "id": new_id(Cat.ACCOUNT),
                "email": email,
                "display_name": display_name.strip()[:80],
                "role": role,
                "status": "invited",
                "password_hash": None,
                "failed": 0,
                "locked_until": "",
                "created_at": iso(self.clock()),
                "invited_by": actor_id,
                "last_sign_in_at": "",
                "follows": [],
                "views": [],
            }
            doc["accounts"].append(acc)
            return acc

        acc = self._change(change)
        self.mailer.invitation(email)
        return acc

    def set_fields(self, account_id: str, **fields: Any) -> dict[str, Any]:
        def change(doc: dict[str, Any]) -> dict[str, Any]:
            for acc in doc["accounts"]:
                if acc["id"] == account_id:
                    acc.update(fields)
                    return acc
            raise AuthError(404, "No such account.")

        return self._change(change)

    def admin_change(
        self, actor_id: str, account_id: str, what: str, role: str = ""
    ) -> dict:
        """lock, unlock, remove or role, by a super-admin; never leaves no active super-admin."""
        if account_id == actor_id and what in ("lock", "remove", "role"):
            raise AuthError(400, "Ask another super-admin to change your own account.")

        def change(doc: dict[str, Any]) -> dict[str, Any]:
            target = next((a for a in doc["accounts"] if a["id"] == account_id), None)
            if target is None:
                raise AuthError(404, "No such account.")
            if what == "lock":
                target["status"] = "locked"
            elif what == "unlock":
                target["status"] = (
                    "active" if target.get("password_hash") else "invited"
                )
                target["failed"] = 0
                target["locked_until"] = ""
            elif what == "remove":
                target["status"] = "removed"
                target["password_hash"] = None
            elif what == "role":
                if role not in ROLES:
                    raise AuthError(400, "Unknown role.")
                target["role"] = role
            else:
                raise AuthError(400, "Unknown change.")
            supers = [
                a
                for a in doc["accounts"]
                if a.get("role") == "super-admin" and a.get("status") == "active"
            ]
            if not supers:
                raise AuthError(400, "At least one active super-admin must remain.")
            return target

        return self._change(change)

    # ------------------------------------------------------------------ sign-in
    def _challenge(self, account: dict[str, Any], purpose: str) -> str:
        challenge_id = new_id(Cat.SIGN_IN)
        code = f"{secrets.randbelow(1_000_000):06d}"
        now = self.clock()
        self.docs.put(
            platform_s3_key("cockpit", "access", "sign-ins", challenge_id + ".json"),
            {
                "id": challenge_id,
                "account_id": account["id"],
                "purpose": purpose,
                "code_sha256": _code_hash(challenge_id, code),
                "created_at": iso(now),
                "expires_at": iso(now + datetime.timedelta(minutes=CODE_MINUTES)),
                "tries": 0,
                "used": False,
            },
            create=True,
        )
        self.mailer.code(account["email"], code, purpose)
        return challenge_id

    def start(self, email: str, password: str) -> str:
        """Password step. Returns a challenge id; the code goes to the account's address."""
        email = normal_email(email)
        acc = self.by_email(email) if email else None
        if (
            acc is None
            or acc.get("status") in ("removed", "invited")
            or not acc.get("password_hash")
        ):
            _burn_time(password or "")
            print("auth.start outcome=refused")
            raise AuthError(401, "That e-mail and password do not match an account.")
        if acc.get("status") == "locked":
            print("auth.start account={} outcome=locked".format(acc["id"]))
            raise AuthError(
                423, "This account is locked. Ask a super-admin to unlock it."
            )
        until = parse(acc.get("locked_until"))
        if until and until > self.clock():
            print("auth.start account={} outcome=cooling-down".format(acc["id"]))
            raise AuthError(423, "Too many wrong passwords. Try again in 15 minutes.")
        if not check_password(password or "", acc.get("password_hash")):
            failed = int(acc.get("failed") or 0) + 1
            fields: dict[str, Any] = {"failed": failed}
            if failed >= FAILED_LOGINS_LOCK:
                fields = {
                    "failed": 0,
                    "locked_until": iso(
                        self.clock() + datetime.timedelta(minutes=LOCK_MINUTES)
                    ),
                }
            self.set_fields(acc["id"], **fields)
            print("auth.start account={} outcome=wrong-password".format(acc["id"]))
            raise AuthError(401, "That e-mail and password do not match an account.")
        self.set_fields(acc["id"], failed=0, locked_until="")
        print("auth.start account={} outcome=code-sent".format(acc["id"]))
        return self._challenge(acc, "sign_in")

    def start_set_password(self, email: str) -> str:
        """ "First time here" and "Forgot your password": a code to the address if it may use
        the cockpit. The answer is the same either way, so it does not tell who has an account."""
        email = normal_email(email)
        acc = self.by_email(email) if email else None
        if acc is None and email and email in self.admins:
            acc = self._bootstrap_admin(email)
        if acc is None or acc.get("status") in ("removed", "locked"):
            print("auth.reset outcome=ignored")
            return new_id(Cat.SIGN_IN)  # looks the same; no such challenge is stored
        print("auth.reset account={} outcome=code-sent".format(acc["id"]))
        return self._challenge(acc, "set_password")

    def _bootstrap_admin(self, email: str) -> dict[str, Any]:
        def change(doc: dict[str, Any]) -> dict[str, Any]:
            existing = next((a for a in doc["accounts"] if a["email"] == email), None)
            if existing:
                return existing
            acc = {
                "id": new_id(Cat.ACCOUNT),
                "email": email,
                "display_name": "",
                "role": "super-admin",
                "status": "invited",
                "password_hash": None,
                "failed": 0,
                "locked_until": "",
                "created_at": iso(self.clock()),
                "invited_by": "bootstrap",
                "last_sign_in_at": "",
                "follows": [],
                "views": [],
            }
            doc["accounts"].append(acc)
            return acc

        return self._change(change)

    def _redeem(self, challenge_id: str, code: str, purpose: str) -> dict[str, Any]:
        key = platform_s3_key("cockpit", "access", "sign-ins", challenge_id + ".json")
        try:
            chal, etag = self.docs.get(key)
        except Exception:  # noqa: BLE001 - a malformed id is just a wrong code
            chal, etag = None, None
        bad = AuthError(401, "That code is not right, or it has expired.")
        if not chal or chal.get("purpose") != purpose or chal.get("used"):
            raise bad
        if (parse(chal.get("expires_at")) or self.clock()) < self.clock():
            raise bad
        if int(chal.get("tries") or 0) >= CODE_TRIES:
            raise AuthError(429, "Too many tries. Start again.")
        ok = hmac.compare_digest(
            chal.get("code_sha256", ""), _code_hash(challenge_id, code or "")
        )
        chal["tries"] = int(chal.get("tries") or 0) + 1
        if ok:
            chal["used"] = True
        self.docs.put(key, chal, etag=etag)  # a parallel redeem loses here (Conflict)
        if not ok:
            print("auth.code account={} outcome=wrong".format(chal.get("account_id")))
            raise bad
        acc = self.by_id(chal["account_id"])
        if acc is None or acc.get("status") in ("removed", "locked"):
            raise bad
        return acc

    def verify(self, challenge_id: str, code: str) -> tuple[str, dict[str, Any]]:
        acc = self._redeem(challenge_id, code, "sign_in")
        return self._open_session(acc), acc

    def set_password(
        self, challenge_id: str, code: str, password: str
    ) -> tuple[str, dict]:
        problem = password_problem(password or "")
        if problem:
            raise AuthError(400, problem)
        acc = self._redeem(challenge_id, code, "set_password")
        self.set_fields(
            acc["id"],
            password_hash=hash_password(password),
            status="active",
            failed=0,
            locked_until="",
        )
        print("auth.password account={} outcome=set".format(acc["id"]))
        return self._open_session(acc), self.by_id(acc["id"]) or acc

    # ------------------------------------------------------------------ sessions
    def _open_session(self, acc: dict[str, Any]) -> str:
        token = secrets.token_urlsafe(32)
        now = self.clock()
        self.docs.put(
            platform_s3_key(
                "cockpit", "access", "sessions", token_hash(token) + ".json"
            ),
            {
                "id": new_id(Cat.SESSION),
                "account_id": acc["id"],
                "created_at": iso(now),
                "last_seen_at": iso(now),
                "expires_at": iso(now + datetime.timedelta(hours=MAX_HOURS)),
                "ended": False,
            },
            create=True,
        )
        self.set_fields(acc["id"], last_sign_in_at=iso(now))
        print("auth.session account={} outcome=opened".format(acc["id"]))
        return token

    def session(self, token: str) -> dict[str, Any] | None:
        """The signed-in account for a session token, or None. Keeps an active session alive."""
        if not token or len(token) > 100:
            return None
        key = platform_s3_key(
            "cockpit", "access", "sessions", token_hash(token) + ".json"
        )
        try:
            ses, etag = self.docs.get(key)
        except Exception:  # noqa: BLE001
            return None
        if not ses or ses.get("ended"):
            return None
        now = self.clock()
        last = parse(ses.get("last_seen_at")) or now
        if (parse(ses.get("expires_at")) or now) <= now:
            return None
        if now - last > datetime.timedelta(minutes=IDLE_MINUTES):
            return None
        acc = self.by_id(ses["account_id"])
        if acc is None or acc.get("status") != "active":
            return None
        if (now - last).total_seconds() > TOUCH_SECONDS:
            ses["last_seen_at"] = iso(now)
            # A lost touch only shortens the idle window.
            with contextlib.suppress(Exception):
                self.docs.put(key, ses, etag=etag)
        return {**acc, "session_id": ses["id"], "session_expires_at": ses["expires_at"]}

    def end(self, token: str) -> None:
        key = platform_s3_key(
            "cockpit", "access", "sessions", token_hash(token) + ".json"
        )
        ses, etag = self.docs.get(key)
        if ses and not ses.get("ended"):
            ses["ended"] = True
            ses["ended_at"] = iso(self.clock())
            self.docs.put(key, ses, etag=etag)


class SesMailer:
    """The cockpit's mails (codes, invitations, AI-service notices), through SES in
    eu-central-1, from the consoles' sender."""

    def __init__(
        self, ses: Any, sender: str, sender_name: str, base_url: str = ""
    ) -> None:
        self.ses = ses
        self.sender = sender
        self.sender_name = sender_name or "Rudi platform cockpit"
        self.base_url = base_url

    def _send(
        self,
        to: str | list[str],
        subject: str,
        body: str,
        html: str = "",
        cc: list[str] | tuple[str, ...] = (),
    ) -> bool:
        if not self.sender:
            print("mail.skipped reason=no-sender")
            return False
        content: dict[str, Any] = {"Text": {"Data": body, "Charset": "UTF-8"}}
        if html:
            content["Html"] = {"Data": html, "Charset": "UTF-8"}
        destination: dict[str, list[str]] = {
            "ToAddresses": [to] if isinstance(to, str) else list(to)
        }
        if cc:
            destination["CcAddresses"] = list(cc)
        self.ses.send_email(
            Source=f"{self.sender_name} <{self.sender}>",
            Destination=destination,
            Message={
                "Subject": {"Data": subject, "Charset": "UTF-8"},
                "Body": content,
            },
        )
        return True

    def message(
        self,
        to: str | list[str],
        subject: str,
        text: str,
        html: str = "",
        cc: list[str] | tuple[str, ...] = (),
    ) -> bool:
        """Any other mail (onboarding.py: the invitation to a tenant's welcome zone, one address;
        the notice that a tenant sent it, to the team's list with copies). False when no sender
        is set; SES errors are raised to the caller."""
        return self._send(to, subject, text, html, cc)

    def code(self, to: str, code: str, purpose: str) -> None:
        what = "sign in to" if purpose == "sign_in" else "set your password for"
        self._send(
            to,
            f"Your Rudi cockpit code: {code}",
            f"Your code to {what} the Rudi platform cockpit is\n\n    {code}\n\n"
            f"It works once, for {CODE_MINUTES} minutes.\n\nIf you did not ask for it, "
            "someone typed your address. Nothing happens without the code; tell the platform "
            "team if it repeats.\n",
        )

    def notice(self, to: str, subject: str, body: str) -> None:
        """A platform notice to a super-admin (limits.py: AI services near their limits)."""
        self._send(to, subject, body)

    def invitation(self, to: str) -> None:
        where = self.base_url or "the Rudi platform cockpit"
        self._send(
            to,
            "You are invited to the Rudi platform cockpit",
            "A Rudi super-admin invited you to the platform cockpit.\n\n"
            f'Open {where}, choose "First time here?" and enter this address. We e-mail you a code, '
            "and you choose your password.\n",
        )


def admins_from_env() -> list[str]:
    return [
        a.strip() for a in os.environ.get("COCKPIT_ADMINS", "").split(",") if a.strip()
    ]
