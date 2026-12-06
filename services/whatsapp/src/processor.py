"""
MEET_RUDI — meetrudi-wa-processor handler.

Consumes inbound WhatsApp messages from the FIFO queue, pseudonymizes the phone number, and
persists the message into the ConversationStore. Then, when AI_RESPONDER is on (default), runs
the "Real Rudi" AI responder (learn → goal → commit, ported from meetrudi-rudi-chat) and sends
the reply. With AI_RESPONDER off it is persist-only (operator-console mode) — a human replies
from the console instead.

Either way every message is stored, so the operator console always sees the live conversation.
PII (§5): raw phone stays in meta.json (AWS-EU plane); logs carry the pseudonymous userId only.
"""

import os
import json

import boto3

import store
import i18n
import provider
import gateway
import deid
import responder
import personality
import objection
import alerts
import chat_engine
import controls

_s3 = boto3.client("s3")
_ses = boto3.client("ses")
DATA_BUCKET = os.environ["DATA_BUCKET"]
SALT = os.environ.get("PSEUDONYMIZE_SALT", "meetrudi-pilot-salt")
AI_RESPONDER = os.environ.get("AI_RESPONDER", "true").lower() == "true"
# The model layer of the objection gate. Off makes the gate lexicon-only — still safe, just
# blunter. The gate itself is NOT switchable: a wrong number must be catchable in every mode.
OBJECTION_CLASSIFIER = os.environ.get("OBJECTION_CLASSIFIER", "true").lower() == "true"
# ...but only for the opening turns of a thread. Somebody who has been coached for forty
# messages is demonstrably the right person; the stranger who realises we have the wrong number
# says so almost immediately. Bounding it this way caps the extra model spend at a handful of
# calls per CONTACT rather than one per message (§4), and costs the lexicon nothing — explicit
# opt-outs stay catchable forever, at any point in the thread.
OBJECTION_CLASSIFIER_TURNS = int(os.environ.get("OBJECTION_CLASSIFIER_TURNS", "5"))

STORE = store.ConversationStore(_s3, DATA_BUCKET)


# De-identification on the WhatsApp path. Same two tiers as the call service, same reasoning,
# but the session boundary is different: a call ends when the line drops, whereas a WhatsApp
# conversation has no natural end. The 24h free-form window is the session — the same boundary
# the product already uses for everything else — so a new window means a fresh vault and no
# alias mapping outlives the window that created it.
_DETECTOR = deid.HeuristicDetector()


# Thin wrappers over the shared helpers in deid.py, which the tester web chat uses too — one
# implementation for every text channel, so the two cannot drift apart (§5).
def _session_vault(prior_meta):
    """(vault, is_new_session). A closed window means the previous session is over."""
    return deid.session_vault(prior_meta)


def _scrub_inbound(vault, text, locale):
    """Clean before ANY persistence: this runs ahead of record_inbound, so the raw message is
    never written to S3, never shown in the operator console and never reaches a model."""
    masked, found = deid.scrub_inbound(vault, text, _DETECTOR, locale)
    if found:
        print("PII redacted %s" % sorted(found))
    return masked, found


def _restore_outbound(vault, text):
    """Placeholders back to real names in the last step before the send channel."""
    return deid.restore_outbound(vault, text)


def _to_message(msg: dict) -> store.Message:
    return store.Message(
        id=msg.get("provider_msg_id") or store.new_message_id(),
        direction="in",
        type=msg.get("type", "text"),
        text=msg.get("text", "") or "",
        media=msg.get("media", []) or [],
        twilio_sid=msg.get("provider_msg_id"),
        delivery_status="received",
    )


def _reply_and_persist(uid: str, phone: str, text: str, meta, vault) -> None:
    """Run the AI responder for one turn, send the reply, persist outbound + AI state + locale.

    `text` is already de-identified. The reply is stored in that same masked form and only
    un-masked for the send, so what sits in S3 stays non-identifying while the patient still
    reads a natural message.
    """
    locale = meta.locale or i18n.DEFAULT_LOCALE
    # One clock for the whole turn: the engine stamps history and the commitment with it, and
    # the schedule below is computed from the same instant, so the two can never disagree.
    now = store.now_dt()
    # Legacy responder or the platform engine (CHAT_ENGINE); same state, same reply contract.
    # The persona is the operator-chosen one, or the default; legacy renders its block itself.
    reply, new_state, info = chat_engine.respond(
        meta.ai_state, text, locale=locale, persona=meta.persona, tz=meta.timezone, now=now,
        vault=vault, legacy=responder, personas=personality)
    if info.get("halted"):
        # The platform's own inbound gate stopped the turn (the gate above normally fires
        # first). Treat it as that gate firing: freeze, tell them once, alert a human.
        h = info["halted"]
        _freeze_and_notify(uid, phone, meta,
                           objection.Detection(True, h.get("kind", ""), h.get("evidence", ""),
                                               h.get("source", "") or "lexicon"), locale)
        return
    new_locale = info.get("lang") or locale   # "last used language" (falls back to current)
    # If Rudi just told them he'd come back at a time, that sentence becomes the next scheduled
    # reach-out. Captured here, at the moment it is said, so the promise and the schedule cannot
    # drift apart.
    commit_at, commit_note = store.commitment_from_signals(info.get("signals") or {}, now)
    provider.send_text(phone, _restore_outbound(vault, reply))
    out = store.Message(id=store.new_message_id(), direction="out", type="text",
                        text=reply, operator_id="ai:rudi")
    STORE.record_outbound(uid, out, ai_state=new_state, locale=new_locale,
                          alias_vault=vault.to_dict(),
                          commitment_at=commit_at, commitment_note=commit_note)
    if commit_at:
        print("AI uid=%s promised a check-in at %s (%s)" % (uid, commit_at, commit_note or "-"))
    print("AI uid=%s phase=%s lang=%s model=%s engine=%s"
          % (uid, info.get("phase"), new_locale, info.get("model"), info.get("engine")))

    # End of a session → refresh the user profile (goal + a one-line 'recent development').
    # "committed" included: that is now where a lap of the loop ends, and it is the moment the
    # goal and the agreed step are freshest. Waiting for "concluded" meant the profile was only
    # ever refreshed when a conversation died — which is how a stale goal outlived its owner
    # changing it.
    if info.get("phase") in ("committed", "concluded"):
        _update_profile(uid, new_state)


def _update_profile(uid: str, ai_state: dict) -> None:
    try:
        development = responder.summarize(ai_state.get("history", []))
    except Exception as e:  # noqa: BLE001 - summary is best-effort
        print("WARN summarize uid=%s: %s" % (uid, e))
        development = None
    prof = STORE.write_profile(uid, extracted_goal=ai_state.get("goal"), development=development)
    print("PROFILE uid=%s goal=%s proactivity=%s" % (uid, bool(prof.get("extracted_goal_commitment")),
                                                     prof.get("proactivity_index")))


def _freeze_and_notify(uid, phone, meta, detection, locale):
    """Stop everything, tell the person once, and put it in front of a human.

    Order matters: the freeze is made durable FIRST, so a failure to send the acknowledgement or
    to raise the alert can never leave a contact we decided to stop messaging still schedulable.
    """
    frozen = STORE.freeze(uid, detection.kind, detection.evidence, detection.source) or meta
    print("FROZEN uid=%s kind=%s source=%s" % (uid, detection.kind, detection.source))

    # One canned line, then silence. Sent even in operator-console mode: this is a safety
    # response, not a conversational one, and it should not wait for someone to notice.
    try:
        ack = i18n.t("frozen_ack", locale)
        provider.send_text(phone, ack)
        STORE.record_outbound(uid, store.Message(id=store.new_message_id(), direction="out",
                                                 type="text", text=ack,
                                                 operator_id="system:frozen"))
    except Exception as e:  # noqa: BLE001 - they are already un-messageable; don't fail the batch
        print("WARN frozen ack not delivered uid=%s: %s" % (uid, type(e).__name__))

    try:
        alerts.conversation_frozen(_s3, DATA_BUCKET, uid, frozen, detection, ses=_ses)
    except Exception as e:  # noqa: BLE001 - the freeze stands regardless
        print("ERROR alert failed uid=%s: %s" % (uid, type(e).__name__))


def _hold(uid, phone, meta, ctl, locale):
    """Replies are paused for the whole tenant: one holding line per person per pause."""
    if not controls.should_send_holding(ctl, meta.last_outbound_at):
        print("PAUSED uid=%s — stored, no reply" % uid)
        return
    line = i18n.t("paused", locale)
    provider.send_text(phone, line)
    STORE.record_outbound(uid, store.Message(id=store.new_message_id(), direction="out",
                                             type="text", text=line,
                                             operator_id="system:paused"))
    print("PAUSED uid=%s — holding line sent" % uid)


def handler(event, context):
    for record in event.get("Records", []):
        phone = ""
        try:
            msg = json.loads(record["body"])
            phone = msg.get("user_phone", "")
            if not phone:
                continue
            uid = store.user_id(phone, SALT)
            # Read the contact BEFORE recording, so the message can be scrubbed on the way in
            # rather than cleaned up afterwards.
            prior = STORE.get_meta(uid)
            vault, new_session = _session_vault(prior)
            locale = (prior.locale if prior else "") or i18n.DEFAULT_LOCALE
            if new_session and prior is not None:
                print("SESSION new window uid=%s — alias vault reset" % uid)

            scrubbed, _found = _scrub_inbound(vault, msg.get("text", "") or "", locale)
            meta = STORE.record_inbound(uid, phone, _to_message(dict(msg, text=scrubbed)))
            meta.alias_vault = vault.to_dict()
            locale = meta.locale or i18n.DEFAULT_LOCALE
            print("INBOUND uid=%s type=%s sid=%s" % (uid, msg.get("type"), msg.get("provider_msg_id")))

            # ---- objection gate (§6, inbound side) --------------------------------------
            # Ahead of EVERYTHING that could send: the media acknowledgement and the operator
            # mode included. A frozen contact hears nothing further from us, whatever they send.
            # The message is still stored — an operator investigating needs to read it.
            if meta.status == "frozen":
                print("FROZEN uid=%s — stored, no reply (kind=%s)" % (uid, meta.frozen_kind))
                continue

            use_model = OBJECTION_CLASSIFIER and meta.msg_user <= OBJECTION_CLASSIFIER_TURNS
            detection = objection.detect(scrubbed, use_model=use_model)
            if detection.fired:
                _freeze_and_notify(uid, phone, meta, detection, locale)
                continue

            # ---- tenant-wide pause from the cockpit's war room ----------------------------
            # After the objection gate (safety is never paused), before the model. The message
            # is stored; the person hears a fixed holding line once per pause, then nothing
            # until replies resume. Unreadable controls mean "not paused" (controls.py).
            ctl = controls.load(_s3, DATA_BUCKET)
            if controls.is_paused(ctl, "replies"):
                _hold(uid, phone, meta, ctl, locale)
                continue

            if not AI_RESPONDER:
                continue  # operator-console mode: a human answers from the console

            text = scrubbed
            if not text:  # media/non-text: acknowledge (localized), don't advance the AI session
                provider.send_text(phone, i18n.t("media_ack", locale, kind=(msg.get("type") or "message")))
                continue
            _reply_and_persist(uid, phone, text, meta, vault)

        except gateway.AllRateLimited:
            if phone:
                try:
                    provider.send_text(phone, i18n.t("tired", _locale_for(phone)))
                except Exception:  # noqa: BLE001
                    pass
        except Exception as e:  # noqa: BLE001 - one bad record must not poison the batch
            print("ERROR processor: %s" % e)
            if phone:
                try:
                    provider.send_text(phone, i18n.t("error", _locale_for(phone)))
                except Exception:  # noqa: BLE001
                    pass
    return {"ok": True}


def _locale_for(phone: str) -> str:
    """Best-effort locale for error/rate-limit messages (never raises)."""
    try:
        meta = STORE.get_meta(store.user_id(phone, SALT))
        return (meta.locale if meta else "") or i18n.DEFAULT_LOCALE
    except Exception:  # noqa: BLE001
        return i18n.DEFAULT_LOCALE
