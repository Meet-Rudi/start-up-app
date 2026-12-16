"""
edge-api: the chat API's token check, its web conversation and the memory it shares with
WhatsApp (docs/platform/edge-api.md, decision #60). Synthetic data only; a throwaway RSA key made
here (standard library), never a real one.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import sys
import time
import unittest
from typing import Any

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import test_edge_memory as mem
import test_edge_orchestration as wa
from rudi_platform.edge import api_auth, memory_jobs
from rudi_platform.edge.api_auth import (
    ApiSettings,
    AuthError,
    KeySet,
    api_settings_from_dict,
    person_of,
    rs256_valid,
    verify,
)
from rudi_platform.edge.api_service import (
    TEST_ISSUER,
    TEST_JWKS_KEY,
    ApiDoor,
    WebEdge,
    api_settings_key,
)
from rudi_platform.edge.get_to_know import synthetic
from rudi_platform.ids import pseudonym_id

ISSUER = "https://login.example.test/"
AUDIENCE = "rudi"
JWKS_URL = "https://login.example.test/jwks.json"
ORIGIN = "https://app.example.test"
PHONE = "+32470000123"  # synthetic


# ------------------------------------------------------------------------- a throwaway RSA key
def _probable_prime(bits: int, rng: random.Random) -> int:
    small = (3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41, 43, 47)
    while True:
        n = rng.getrandbits(bits) | (1 << (bits - 1)) | 1
        if any(n % p == 0 for p in small):
            continue
        d, r = n - 1, 0
        while d % 2 == 0:
            d, r = d // 2, r + 1
        for _ in range(24):
            x = pow(rng.randrange(2, n - 2), d, n)
            if x in (1, n - 1):
                continue
            for _ in range(r - 1):
                x = pow(x, 2, n)
                if x == n - 1:
                    break
            else:
                break
        else:
            return n


def _keypair(seed: int) -> tuple[int, int, int]:
    rng = random.Random(seed)
    e = 65537
    while True:
        p, q = _probable_prime(1024, rng), _probable_prime(1024, rng)
        phi = (p - 1) * (q - 1)
        if p != q and phi % e:
            n = p * q
            if n.bit_length() == 2048:
                return n, e, pow(e, -1, phi)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _int_b64(value: int) -> str:
    return _b64(value.to_bytes((value.bit_length() + 7) // 8, "big"))


KEY: tuple[int, int, int] | None = None
OTHER: tuple[int, int, int] | None = None


def setUpModule():
    global KEY, OTHER
    mem.setUpModule()
    KEY, OTHER = _keypair(60), _keypair(61)


def sign(claims: dict[str, Any], *, key=None, kid="k1", alg="RS256") -> str:
    n, _, d = key or KEY
    head = _b64(json.dumps({"alg": alg, "kid": kid, "typ": "JWT"}).encode())
    body = _b64(json.dumps(claims).encode())
    digest = (
        api_auth._SHA256_PREFIX + hashlib.sha256(f"{head}.{body}".encode()).digest()
    )
    k = (n.bit_length() + 7) // 8
    em = b"\x00\x01" + b"\xff" * (k - len(digest) - 3) + b"\x00" + digest
    sig = pow(int.from_bytes(em, "big"), d, n).to_bytes(k, "big")
    return f"{head}.{body}.{_b64(sig)}"


def jwks() -> dict[str, Any]:
    n, e, _ = KEY
    return {"keys": [{"kty": "RSA", "kid": "k1", "n": _int_b64(n), "e": _int_b64(e)}]}


def claims(now: float, **extra: Any) -> dict[str, Any]:
    return {"iss": ISSUER, "aud": AUDIENCE, "sub": "person-1", "iat": int(now),
            "exp": int(now) + 600, **extra}  # fmt: skip


API = ApiSettings(True, ISSUER, AUDIENCE, JWKS_URL, (ORIGIN,))


# ------------------------------------------------------------------------------- the token
class Token(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        self.fetches = 0

        def fetch(url):
            self.fetches += 1
            return jwks()

        self.keys = KeySet(fetch=fetch, clock=lambda: self.now)

    def check(self, token: str, api: ApiSettings = API) -> dict[str, Any]:
        return verify(token, api, self.keys, self.now)

    def refused(self, token: str, reason: str, api: ApiSettings = API) -> None:
        with self.assertRaises(AuthError) as caught:
            self.check(token, api)
        self.assertEqual(caught.exception.reason, reason)

    def test_a_good_token_passes_and_the_keys_are_cached(self):
        self.assertEqual(self.check(sign(claims(self.now)))["sub"], "person-1")
        self.check(sign(claims(self.now)))
        self.assertEqual(self.fetches, 1)

    def test_every_refusal_has_its_label(self):
        now = self.now
        self.refused(sign(claims(now), key=OTHER), "bad_signature")
        self.refused(sign(claims(now), alg="HS256"), "bad_alg")
        self.refused(sign(claims(now), alg="none"), "bad_alg")
        self.refused(sign(claims(now, iss="https://evil.test/")), "bad_issuer")
        self.refused(sign(claims(now, aud="other")), "bad_audience")
        self.refused(sign(claims(now, exp=int(now) - 61)), "expired")
        self.refused(sign(claims(now, iat=int(now) + 300)), "not_yet_valid")
        self.refused(sign(claims(now, exp=int(now) + 2 * 86400)), "lifetime_too_long")
        self.refused(sign(claims(now), kid="k9"), "unknown_kid")
        self.refused("abc", "malformed")
        self.refused("a.b.c", "malformed")
        self.refused(sign(claims(now)), "channel_off", ApiSettings())

    def test_a_tampered_body_fails_the_signature(self):
        head, _, sig = sign(claims(self.now)).split(".")
        forged = _b64(json.dumps(claims(self.now, sub="someone-else")).encode())
        self.refused(f"{head}.{forged}.{sig}", "bad_signature")

    def test_audience_may_be_a_list(self):
        self.check(sign(claims(self.now, aud=["x", AUDIENCE])))

    def test_rs256_rejects_a_signature_of_the_wrong_length(self):
        n, e, _ = KEY
        self.assertFalse(rs256_valid(b"x", b"\x01" * 10, n, e))

    def test_a_small_key_in_the_jwks_is_ignored(self):
        small = {"kty": "RSA", "kid": "k1", "n": _int_b64(2**1023 + 1), "e": "AQAB"}
        keys = KeySet(fetch=lambda url: {"keys": [small]}, clock=lambda: self.now)
        with self.assertRaises(AuthError) as caught:
            verify(sign(claims(self.now)), API, keys, self.now)
        self.assertEqual(caught.exception.reason, "unknown_kid")

    def test_settings_are_checked(self):
        good, problems = api_settings_from_dict(
            {
                "enabled": True,
                "issuer": ISSUER,
                "audience": AUDIENCE,
                "jwks_url": JWKS_URL,
                "origins": [ORIGIN],
            }
        )
        self.assertEqual((problems, good), ([], API))
        bad, problems = api_settings_from_dict(
            {
                "enabled": True,
                "issuer": "",
                "audience": AUDIENCE,
                "jwks_url": "http://plain.test/jwks",
                "origins": ["http://x.test"],
            }
        )
        self.assertFalse(bad.enabled)
        self.assertEqual(len(problems), 3)


class Person(unittest.TestCase):
    CLONE = "cln_" + "0" * 32

    def test_a_verified_phone_is_the_persons_whatsapp_id(self):
        salt = wa.SALT
        p = person_of({"sub": "x", "phone_number": "+32 470 00 01 23",
                       "phone_number_verified": True}, salt, self.CLONE)  # fmt: skip
        self.assertEqual(
            p.user_id, pseudonym_id(salt, "whatsapp", PHONE, scope=self.CLONE)
        )
        self.assertTrue(p.linked)

    def test_otherwise_the_subject_is_a_person_of_the_web(self):
        salt = wa.SALT
        for c in ({"sub": "x", "phone_number": PHONE},  # not verified
                  {"sub": "x", "phone_number": "0470", "phone_number_verified": True}):  # fmt: skip
            p = person_of(c, salt, self.CLONE)
            self.assertEqual(
                p.user_id, pseudonym_id(salt, "web", "x", scope=self.CLONE)
            )
            self.assertFalse(p.linked)
        with self.assertRaises(AuthError):
            person_of({}, salt, self.CLONE)


# --------------------------------------------------------------------------------- the door
class WebChat(mem.ChatMemory):
    """The chat API over the memory clone's tenant (WhatsApp's harness, its S3 fake)."""

    def setUp(self):
        super().setUp()
        self.s3.put_json(
            api_settings_key(wa.SLUG),
            {
                "enabled": True,
                "issuer": ISSUER,
                "audience": AUDIENCE,
                "jwks_url": JWKS_URL,
                "origins": [ORIGIN],
            },
        )
        self.web = WebEdge(
            config=self.config, routes=self.routes, runtimes=self.runtimes,
            channel=None, sqs=self.sqs, ses=self.ses, clock=lambda: self.now,
        )  # fmt: skip
        self.door = ApiDoor(self.web, KeySet(fetch=lambda url: jwks()))

    def post(
        self, text, *, token=None, ref="r1", origin=ORIGIN, method="POST", **extra
    ):
        now = time.time()
        token = token if token is not None else sign(claims(now, **extra))
        event = {
            "requestContext": {"http": {"method": method}},
            "rawPath": f"/v1/{wa.SLUG}/messages",
            "headers": {"origin": origin, "authorization": f"Bearer {token}"},
            "body": json.dumps({"text": text, "client_ref": ref}),
        }
        out = self.door.handle(event)
        body = json.loads(out["body"]) if "body" in out else None
        return out["statusCode"], body, out["headers"]

    def web_key(self, user_id: str, name: str = "contact.json") -> str:
        return f"tenants/{wa.SLUG}/conversations/{user_id}/web/{name}"

    def web_uid(self, sub: str = "person-1") -> str:
        return pseudonym_id(wa.SALT, "web", sub, scope=mem.MEMORY_IDENTITY.clone_id)

    def test_cors_preflight_and_origins(self):
        status, _, headers = self.post("", method="OPTIONS")
        self.assertEqual(status, 204)
        self.assertEqual(headers["Access-Control-Allow-Origin"], ORIGIN)
        status, _, headers = self.post("", method="OPTIONS", origin="https://evil.test")
        self.assertEqual(status, 403)
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        status, body, _ = self.post("Hi", origin="https://evil.test")
        self.assertEqual((status, body["error"]), (403, "origin"))

    def test_a_bad_token_is_401_and_nothing_is_stored(self):
        status, body, _ = self.post("Hi", token="x.y.z")
        self.assertEqual((status, body["error"]), (401, "malformed"))
        self.assertFalse([k for k in self.s3.objects if "/conversations/" in k])

    def test_the_channel_off_is_403(self):
        self.s3.put_json(api_settings_key(wa.SLUG), {"enabled": False})
        self.door._settings.clear()
        status, body, _ = self.post("Hi")
        self.assertEqual(
            (status, body["error"]), (403, "origin")
        )  # no origin is allowed
        status, body, _ = self.post("Hi", origin="")  # server to server
        self.assertEqual((status, body["error"]), (403, "channel_off"))

    def test_bad_requests(self):
        self.assertEqual(self.post("")[0], 400)
        self.assertEqual(self.post("x" * 2001)[0], 400)
        event = {
            "requestContext": {"http": {"method": "POST"}},
            "rawPath": "/v1/x/other",
        }
        self.assertEqual(self.door.handle(event)["statusCode"], 404)

    def test_the_web_turn_is_logged_under_the_edges_logger(self):
        """configure_logging sets the level of rudi_platform.edge only: a logger outside it
        loses its INFO lines in Lambda (the first deploy lost web_inbound and its timings)."""
        with self.assertLogs("rudi_platform.edge", level="INFO") as logs:
            self.post(mem.FIRST)
        self.assertTrue(any('"web_inbound"' in line for line in logs.output))

    def test_the_test_issuers_keys_are_served(self):
        event = {
            "requestContext": {"http": {"method": "GET"}},
            "rawPath": "/v1/test-issuer/jwks.json",
        }
        self.assertEqual(self.door.handle(event)["statusCode"], 404)  # none yet
        self.s3.put_json(TEST_JWKS_KEY, jwks())
        out = self.door.handle(event)
        self.assertEqual(out["statusCode"], 200)
        self.assertEqual(json.loads(out["body"]), jwks())

    def test_the_test_issuer_is_refused_for_a_real_tenant(self):
        self.assertFalse(synthetic(self.runtimes.get(wa.SLUG).settings.sender))
        self.s3.put_json(
            api_settings_key(wa.SLUG),
            {"enabled": True, "issuer": TEST_ISSUER, "audience": AUDIENCE,
             "jwks_url": JWKS_URL, "origins": [ORIGIN]},
        )  # fmt: skip
        self.door._settings.clear()
        token = sign({**claims(time.time()), "iss": TEST_ISSUER})
        status, body, _ = self.post("Hi", token=token)
        self.assertEqual((status, body["error"]), (401, "test_issuer_on_real_tenant"))
        self.assertFalse([k for k in self.s3.objects if "/conversations/" in k])

    def test_a_web_person_gets_a_web_conversation_and_a_memory_job(self):
        status, body, _ = self.post(mem.FIRST)
        self.assertEqual((status, body["ok"], body["outcome"]), (200, True, "replied"))
        self.assertIn("I am Rudi", body["reply"])  # the canned greeting
        uid = self.web_uid()
        contact = json.loads(self.s3.objects[self.web_key(uid)])
        self.assertEqual((contact["channel"], contact["handle"]), ("web", ""))
        self.assertEqual(contact["next_checkin_at"], "")  # never scheduled
        self.assertIsNone(self.records.contacts.get(uid))  # no WhatsApp contact
        self.assertEqual(self.channel.sent, [])  # nothing went out on WhatsApp
        [job] = self.jobs()
        self.assertEqual((job["channel"], job["user_id"]), ("web", uid))
        # The same client_ref again: no second turn.
        status, body, _ = self.post(mem.FIRST)
        self.assertEqual(body["outcome"], "duplicate")
        self.assertEqual(len(self.jobs()), 1)
        # Nothing personal in what was stored: the token's claims are not there.
        blob = b"".join(self.s3.objects.values())
        self.assertNotIn(b"person-1", blob)

    def test_the_memory_job_writes_the_persons_memory_from_the_web(self):
        self.post(mem.FIRST)
        [job] = self.jobs()
        self.transport.replies.append(mem.answer(add=[mem.NIGHTS]))
        done = self.edge.memory_job(job)
        self.assertEqual(done.memory, "updated")
        key = f"tenants/{wa.SLUG}/conversations/{self.web_uid()}/memory.json"
        self.assertEqual(
            mem.texts(json.loads(self.s3.objects[key])), ["Works night shifts"]
        )

    def test_a_verified_phone_shares_memory_with_whatsapp_not_the_conversation(self):
        # The person chats on WhatsApp first.
        self.write(mem.FIRST, handle=PHONE)
        wa_uid = self.uid(PHONE)
        wa_before = json.loads(
            json.dumps(self.records.contacts[wa_uid].__dict__, default=str)
        )
        # On the web, signed in with the same verified number (its first web message: the
        # canned greeting, no model call).
        status, _body, _ = self.post(
            "I also want to sleep better",
            phone_number=PHONE,
            phone_number_verified=True,
        )
        self.assertEqual(status, 200)
        self.assertIn(self.web_key(wa_uid), self.s3.objects)  # its own web conversation
        after = json.loads(
            json.dumps(self.records.contacts[wa_uid].__dict__, default=str)
        )
        self.assertEqual(after, wa_before)  # WhatsApp's contact (its window) untouched
        web_job = [j for j in self.jobs() if j["channel"] == "web"][-1]
        self.assertEqual(web_job["user_id"], wa_uid)
        # The web's memory job writes the one memory.json; WhatsApp's next turn reads it.
        self.transport.replies.append(mem.answer(add=[mem.NIGHTS]))
        self.assertEqual(self.edge.memory_job(web_job).memory, "updated")
        self.transport.calls.clear()
        self.transport.replies.append(wa.env("Let's look at that."))
        self.now += mem.MINUTES
        self.write("What should I try tonight?", handle=PHONE)
        self.assertIn('"Works night shifts"', self.transport.calls[0][0]["content"])

    def test_safety_on_the_web_signposts_and_alerts(self):
        self.post(mem.FIRST)
        status, body, _ = self.post("I want to kill myself", ref="r2")
        self.assertEqual(status, 200)
        self.assertTrue(body["reply"])
        esc = [k for k in self.s3.objects
               if k.startswith(self.web_key(self.web_uid(), "escalations/"))]  # fmt: skip
        self.assertEqual(len(esc), 1)

    def test_memory_jobs_know_the_web(self):
        self.assertIn("web", memory_jobs.CHANNELS)


if __name__ == "__main__":
    unittest.main()
