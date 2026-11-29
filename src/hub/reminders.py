"""Agenda reminders delivered as Web Push notifications.

Reminders live in a small index document (hub_meta/reminders) so the
scheduler tick reads one document instead of scanning every item.
Push subscriptions and the VAPID key pair live in hub_meta/webpush.
"""

from __future__ import annotations

import base64
import json
import logging
from datetime import datetime
from threading import Lock
from typing import Any

from hub.finance import _TZ
from hub.schema import InboxItem, now_iso
from hub.store import store

log = logging.getLogger(__name__)
_lock = Lock()

_REMINDERS = "reminders"
_WEBPUSH = "webpush"


def local_now() -> str:
    return datetime.now(_TZ).strftime("%Y-%m-%dT%H:%M")


def clean_when(value: str | None) -> str | None:
    raw = (value or "").strip()[:16]
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%Y-%m-%dT%H:%M").strftime("%Y-%m-%dT%H:%M")
    except ValueError as exc:
        raise ValueError("invalid reminder time") from exc


def sync_reminder(item: InboxItem) -> None:
    """Keep the reminder index in step with one item."""
    wanted = bool(item.remind_at) and not item.reminder_sent_at and item.status not in {"done", "discarded"}
    with _lock:
        data = store.meta_get(_REMINDERS, fresh=True)
        index: dict[str, Any] = dict(data.get("items") or {})
        before = json.dumps(index, sort_keys=True)
        if wanted:
            index[item.id] = {
                "at": item.remind_at,
                "title": item.title or "Lembrete",
                "body": (item.body or "")[:200],
            }
        else:
            index.pop(item.id, None)
        if json.dumps(index, sort_keys=True) != before:
            store.meta_put(_REMINDERS, {"items": index})


def drop_reminder(item_id: str) -> None:
    with _lock:
        data = store.meta_get(_REMINDERS, fresh=True)
        index = dict(data.get("items") or {})
        if index.pop(item_id, None) is not None:
            store.meta_put(_REMINDERS, {"items": index})


# --- Web Push -------------------------------------------------------------


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _keys() -> dict[str, str]:
    """VAPID key pair, generated once and kept in hub_meta/webpush."""
    data = store.meta_get(_WEBPUSH, fresh=True)
    if data.get("private_pem") and data.get("public_key"):
        return data
    from cryptography.hazmat.primitives import serialization
    from py_vapid import Vapid

    vapid = Vapid()
    vapid.generate_keys()
    public = vapid.public_key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    data = {
        **data,
        "private_pem": vapid.private_pem().decode(),
        "public_key": _b64url(public),
        "subs": data.get("subs") or [],
    }
    store.meta_put(_WEBPUSH, data)
    return data


def public_key() -> str:
    with _lock:
        return _keys()["public_key"]


def add_subscription(sub: dict[str, Any], contact: str) -> int:
    endpoint = str(sub.get("endpoint") or "")
    keys = sub.get("keys") or {}
    if not endpoint.startswith("https://") or not keys.get("p256dh") or not keys.get("auth"):
        raise ValueError("invalid subscription")
    with _lock:
        data = _keys()
        subs = [s for s in data.get("subs") or [] if s.get("endpoint") != endpoint]
        subs.append({"endpoint": endpoint, "keys": {"p256dh": keys["p256dh"], "auth": keys["auth"]}, "added_at": now_iso()})
        data["subs"] = subs[-10:]
        if contact:
            data["contact"] = contact
        store.meta_put(_WEBPUSH, data)
        return len(data["subs"])


def send_push(title: str, body: str, url: str = "/") -> dict[str, int]:
    from py_vapid import Vapid
    from pywebpush import WebPushException, webpush

    with _lock:
        data = _keys()
    subs = data.get("subs") or []
    if not subs:
        return {"sent": 0, "failed": 0, "devices": 0}
    vapid = Vapid.from_pem(data["private_pem"].encode())
    payload = json.dumps({"title": title, "body": body, "url": url}, ensure_ascii=False)
    sent = failed = 0
    dead: set[str] = set()
    for sub in subs:
        try:
            webpush(
                subscription_info={"endpoint": sub["endpoint"], "keys": sub["keys"]},
                data=payload,
                vapid_private_key=vapid,
                vapid_claims={"sub": data.get("contact") or "mailto:hub@example.com"},
                ttl=3600,
            )
            sent += 1
        except WebPushException as exc:
            failed += 1
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in {404, 410}:
                dead.add(sub["endpoint"])
            log.warning("push failed (%s): %s", status, exc)
        except Exception as exc:  # network errors etc.
            failed += 1
            log.warning("push failed: %s", exc)
    if dead:
        with _lock:
            fresh = _keys()
            fresh["subs"] = [s for s in fresh.get("subs") or [] if s.get("endpoint") not in dead]
            store.meta_put(_WEBPUSH, fresh)
    return {"sent": sent, "failed": failed, "devices": len(subs) - len(dead)}


def run_due() -> dict[str, Any]:
    """Send every reminder whose time has come; called by the scheduler."""
    now = local_now()
    with _lock:
        data = store.meta_get(_REMINDERS, fresh=True)
        index = dict(data.get("items") or {})
        due = {key: row for key, row in index.items() if str(row.get("at") or "") <= now}
        if not due:
            return {"due": 0}
        for key in due:
            index.pop(key, None)
        store.meta_put(_REMINDERS, {"items": index})
    results = []
    for item_id, row in due.items():
        item = store.get(item_id)
        if item is None or item.status in {"done", "discarded"}:
            continue
        outcome = send_push(row.get("title") or "Lembrete", row.get("body") or "", f"/?folder={item.folder}&item={item.id}")
        item.reminder_sent_at = now_iso()
        store.upsert(item)
        results.append({"id": item_id, **outcome})
    return {"due": len(due), "results": results}
