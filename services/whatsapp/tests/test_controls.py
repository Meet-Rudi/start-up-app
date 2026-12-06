"""
Tenant-wide controls from the platform cockpit's war room (controls.py): replies, proactive
messages and calls can be paused for CM; unreadable controls mean nothing is paused.

Run:  python -m unittest discover -s services/whatsapp/tests -v
"""

from __future__ import annotations

import json
import os
import sys
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, os.path.join(HERE, "..", "src"))
sys.path.insert(0, HERE)

from fake_s3 import FakeS3  # noqa: E402

import controls  # noqa: E402
import i18n  # noqa: E402
import store  # noqa: E402

BUCKET = "meetrudi-ai-data-test"


def _services():
    """processor and reengage, imported only when a test runs.

    Both read their settings and capture an S3 client at import, and they are one module across
    the whole discover run. Importing them here, after every test module has been imported,
    leaves the first import (and its settings) to the suites that own them.
    """
    if "boto3" not in sys.modules:
        stub = types.ModuleType("boto3")
        stub.client = lambda name, *a, **k: FakeS3()
        sys.modules["boto3"] = stub
    os.environ.setdefault("DATA_BUCKET", BUCKET)
    os.environ.setdefault("PSEUDONYMIZE_SALT", "test-salt")
    os.environ.setdefault("AI_RESPONDER", "false")
    os.environ.setdefault("OBJECTION_CLASSIFIER", "false")
    import processor
    import reengage
    return processor, reengage


def _put_controls(s3, **values):
    s3.put_object(Bucket=BUCKET, Key=controls.CONTROLS_KEY,
                  Body=json.dumps({"schema": "rudi-tenant-controls@1", **values}).encode())


class _Broken:
    def get_object(self, **_):
        raise RuntimeError("s3 down")


processor = reengage = None  # bound by _services() in setUp


class ControlsModuleTests(unittest.TestCase):
    def setUp(self):
        controls.reset_cache()
        self.s3 = FakeS3()

    def test_key_is_the_tenant_folder(self):
        sys.path.insert(0, os.path.join(ROOT, "packages"))
        from rudi_platform.naming import tenant_s3_key
        self.assertEqual(controls.CONTROLS_KEY, tenant_s3_key("cm", "runtime", "controls.json"))

    def test_missing_object_means_nothing_paused(self):
        ctl = controls.load(self.s3, BUCKET, now=0)
        self.assertEqual(ctl, {})
        for what in ("replies", "proactive", "calls"):
            self.assertFalse(controls.is_paused(ctl, what))

    def test_unreadable_store_fails_open(self):
        self.assertEqual(controls.load(_Broken(), BUCKET, now=0), {})

    def test_malformed_object_fails_open(self):
        self.s3.put_object(Bucket=BUCKET, Key=controls.CONTROLS_KEY, Body=b"[1, 2]")
        self.assertEqual(controls.load(self.s3, BUCKET, now=0), {})

    def test_only_true_pauses(self):
        self.assertFalse(controls.is_paused({"replies_paused": "yes"}, "replies"))
        self.assertTrue(controls.is_paused({"replies_paused": True}, "replies"))

    def test_cached_for_the_ttl(self):
        _put_controls(self.s3, replies_paused=True)
        self.assertTrue(controls.is_paused(controls.load(self.s3, BUCKET, now=100), "replies"))
        _put_controls(self.s3, replies_paused=False)
        self.assertTrue(controls.is_paused(controls.load(self.s3, BUCKET, now=110), "replies"))
        later = 100 + controls.TTL_SECONDS + 1
        self.assertFalse(controls.is_paused(controls.load(self.s3, BUCKET, now=later), "replies"))

    def test_holding_line_once_per_pause(self):
        ctl = {"replies_paused": True, "replies_paused_at": "2026-12-03T10:00:00+00:00"}
        self.assertTrue(controls.should_send_holding(ctl, ""))
        self.assertTrue(controls.should_send_holding(ctl, "2026-12-03T09:59:00+00:00"))
        self.assertFalse(controls.should_send_holding(ctl, "2026-12-03T10:00:01.5+00:00"))
        # A pause without a start time: only someone who never heard from us gets the line.
        self.assertFalse(controls.should_send_holding({"replies_paused": True},
                                                      "2026-12-03T09:00:00+00:00"))


class ProcessorPauseTests(unittest.TestCase):
    def setUp(self):
        global processor
        processor, _ = _services()
        controls.reset_cache()
        self.s3 = FakeS3()
        # processor is one module across the whole discover run: put back what we replace.
        self._orig = (processor._s3, processor.STORE, processor.provider.send_text,
                      processor.AI_RESPONDER)
        processor._s3 = self.s3
        processor.STORE = store.ConversationStore(self.s3, BUCKET)
        self.sent = []
        processor.provider.send_text = lambda phone, text: self.sent.append((phone, text))

    def tearDown(self):
        (processor._s3, processor.STORE, processor.provider.send_text,
         processor.AI_RESPONDER) = self._orig
        controls.reset_cache()

    def _inbound(self, text, sid):
        processor.handler({"Records": [{"body": json.dumps({
            "user_phone": "+32470000099", "type": "text", "text": text,
            "provider_msg_id": sid})}]}, None)

    def test_paused_replies_hold_once_and_store_everything(self):
        _put_controls(self.s3, replies_paused=True, replies_paused_at=store.iso_now())
        processor.AI_RESPONDER = True   # would answer if not paused
        self._inbound("hello there", "SMp1")
        self._inbound("are you there?", "SMp2")
        self.assertEqual([t for _, t in self.sent], [i18n.t("paused", "en")])
        uid = store.user_id("+32470000099", processor.SALT)
        thread = processor.STORE.list_messages(uid)
        self.assertEqual(sorted(m.direction for m in thread), ["in", "in", "out"])
        self.assertEqual([m.operator_id for m in thread if m.direction == "out"],
                         ["system:paused"])

    def test_objection_gate_still_fires_while_paused(self):
        _put_controls(self.s3, replies_paused=True, replies_paused_at=store.iso_now())
        self._inbound("wrong number, stop messaging me", "SMp3")
        meta = processor.STORE.get_meta(store.user_id("+32470000099", processor.SALT))
        self.assertEqual(meta.status, "frozen")
        self.assertNotIn(i18n.t("paused", "en"), [t for _, t in self.sent])

    def test_unpaused_is_unchanged(self):
        processor.AI_RESPONDER = False
        self._inbound("hello", "SMp4")
        self.assertEqual(self.sent, [])


class ReengagePauseTests(unittest.TestCase):
    def setUp(self):
        global reengage
        _, reengage = _services()
        controls.reset_cache()
        self.s3 = FakeS3()
        self._orig = (reengage._s3, reengage.STORE)
        reengage._s3 = self.s3
        reengage.STORE = store.ConversationStore(self.s3, BUCKET)

    def tearDown(self):
        reengage._s3, reengage.STORE = self._orig
        controls.reset_cache()

    def test_paused_sends_nothing(self):
        _put_controls(self.s3, proactive_paused=True)
        out = reengage.handler({}, None)
        self.assertTrue(out.get("paused"))
        self.assertEqual(out["sent"], 0)

    def test_unpaused_runs(self):
        out = reengage.handler({}, None)
        self.assertNotIn("paused", out)


if __name__ == "__main__":
    unittest.main()
