"""
Product usage tracking for Welth Lab, Market Regime and Welth AI Assistant.

POST /api/events                          record 1-20 events (public; JWT optional)
GET  /api/admin/product-analytics         summary for the admin tab (admin only)
GET  /api/admin/product-analytics/events  recent raw events (admin only)

Each record lives in the `product_events` collection:
  product, event, user_id | anon_id, session_id, email, plan, created_at,
  success, error, duration_ms, details{}, page, referrer, utm{}, device,
  browser, country.

Privacy: no IP addresses are stored (country only, from Cloudflare's
CF-IPCountry header) and no chat message text (callers send type/length).
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta

from bson import ObjectId
from flask import Blueprint, jsonify, request

from middleware.feature_limit import admin_required

logger = logging.getLogger(__name__)

product_events_bp = Blueprint("product_events", __name__)

PRODUCTS = {"welth_lab", "market_regime", "ai_assistant", "site"}
MAX_BATCH = 20
_EVENT_RE = re.compile(r"^[a-z0-9_]{1,48}$")
_ANON_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")

_db = None
_indexes_ready = False


def _get_db():
    global _db, _indexes_ready
    if _db is None:
        from pymongo import MongoClient
        from config import get_config

        c = get_config()
        _db = MongoClient(c.MONGODB_URI)[c.DB_NAME]
    if not _indexes_ready:
        try:
            col = _db.product_events
            col.create_index([("created_at", -1)])
            col.create_index([("product", 1), ("event", 1), ("created_at", -1)])
            col.create_index([("user_id", 1), ("created_at", -1)])
            col.create_index([("anon_id", 1)])
            _indexes_ready = True
        except Exception as e:  # never block tracking on index creation
            logger.warning("product_events index creation failed: %s", e)
    return _db


def _current_user_id() -> str | None:
    try:
        from flask_jwt_extended import get_jwt_identity, verify_jwt_in_request

        verify_jwt_in_request(optional=True)
        ident = get_jwt_identity()
        return str(ident) if ident else None
    except Exception:
        return None


def _clean(value, depth: int = 0):
    """Keep `details` small and JSON-safe: scalars, short strings, shallow lists/dicts."""
    if depth > 2:
        return None
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:200]
    if isinstance(value, list):
        return [_clean(v, depth + 1) for v in value[:20]]
    if isinstance(value, dict):
        return {str(k)[:40]: _clean(v, depth + 1) for k, v in list(value.items())[:25]}
    return str(value)[:200]


def _device_and_browser(ua: str) -> tuple[str, str]:
    u = ua.lower()
    if "ipad" in u or "tablet" in u:
        device = "tablet"
    elif "mobi" in u or "android" in u or "iphone" in u:
        device = "mobile"
    else:
        device = "desktop"
    if "edg/" in u:
        browser = "Edge"
    elif "opr/" in u or "opera" in u:
        browser = "Opera"
    elif "samsungbrowser" in u:
        browser = "Samsung"
    elif "chrome/" in u or "crios" in u:
        browser = "Chrome"
    elif "firefox" in u or "fxios" in u:
        browser = "Firefox"
    elif "safari" in u:
        browser = "Safari"
    elif "bot" in u or "spider" in u or "crawl" in u:
        browser = "Bot"
    else:
        browser = "Other"
    return device, browser


@product_events_bp.route("/api/events", methods=["POST"])
def record_events():
    body = request.get_json(silent=True) or {}
    events = body.get("events") if isinstance(body.get("events"), list) else [body]
    events = [e for e in events if isinstance(e, dict)][:MAX_BATCH]
    if not events:
        return jsonify({"success": False, "error": "no events"}), 400

    user_id = _current_user_id()
    anon_id = str(body.get("anon_id") or "")
    anon_id = anon_id if _ANON_RE.match(anon_id) else None
    session_id = str(body.get("session_id") or "")[:64] or None
    ua = request.headers.get("User-Agent", "")[:300]
    device, browser = _device_and_browser(ua)
    if browser == "Bot":
        return jsonify({"success": True, "recorded": 0})
    country = (request.headers.get("CF-IPCountry") or "").upper()[:2] or None

    db = _get_db()
    email = plan = None
    if user_id:
        try:
            u = db.users.find_one({"_id": ObjectId(user_id)}, {"email": 1, "subscription": 1})
            if u:
                email = u.get("email")
                sub = u.get("subscription") or {}
                plan = sub.get("tier") or sub.get("plan")
        except Exception:
            pass

    utm = _clean(body.get("utm")) if isinstance(body.get("utm"), dict) else None
    now = datetime.utcnow()
    docs = []
    for e in events:
        product = str(e.get("product") or "")
        event = str(e.get("event") or "")
        if product not in PRODUCTS or not _EVENT_RE.match(event):
            continue
        docs.append({
            "product": product,
            "event": event,
            "user_id": user_id,
            "anon_id": anon_id,
            "session_id": session_id,
            "email": email,
            "plan": plan,
            "created_at": now,
            "success": e.get("success") if isinstance(e.get("success"), bool) else None,
            "error": str(e["error"])[:200] if e.get("error") else None,
            "duration_ms": int(e["duration_ms"]) if isinstance(e.get("duration_ms"), (int, float)) else None,
            "details": _clean(e.get("details")) if isinstance(e.get("details"), dict) else {},
            "page": str(e.get("page") or body.get("page") or "")[:200] or None,
            "referrer": str(body.get("referrer") or "")[:300] or None,
            "utm": utm,
            "device": device,
            "browser": browser,
            "country": country,
        })
    if not docs:
        return jsonify({"success": False, "error": "no valid events"}), 400

    try:
        db.product_events.insert_many(docs, ordered=False)
        # Visitor -> account linking: once a visitor logs in, attach their
        # earlier anonymous events to the account.
        if user_id and anon_id:
            db.product_events.update_many(
                {"anon_id": anon_id, "user_id": None},
                {"$set": {"user_id": user_id, "email": email, "linked_from_anon": True}},
            )
    except Exception as e:
        logger.error("product_events insert failed: %s", e)
        return jsonify({"success": False}), 500
    return jsonify({"success": True, "recorded": len(docs)})


# ── Admin ───────────────────────────────────────────────────────────────────

def _range():
    try:
        days = max(1, min(365, int(request.args.get("days", 30))))
    except ValueError:
        days = 30
    return days, datetime.utcnow() - timedelta(days=days)


@product_events_bp.route("/api/admin/product-analytics", methods=["GET"])
@admin_required
def analytics_summary():
    days, since = _range()
    col = _get_db().product_events
    match = {"created_at": {"$gte": since}}
    who = {"$ifNull": ["$user_id", {"$concat": ["anon:", {"$ifNull": ["$anon_id", "unknown"]}]}]}

    per_product = list(col.aggregate([
        {"$match": match},
        {"$group": {
            "_id": "$product",
            "events": {"$sum": 1},
            "users": {"$addToSet": "$user_id"},
            "visitors": {"$addToSet": {"$cond": [{"$eq": ["$user_id", None]}, "$anon_id", None]}},
            "failures": {"$sum": {"$cond": [{"$eq": ["$success", False]}, 1, 0]}},
        }},
        {"$project": {
            "events": 1, "failures": 1,
            "logged_in_users": {"$size": {"$setDifference": ["$users", [None]]}},
            "visitors": {"$size": {"$setDifference": ["$visitors", [None]]}},
        }},
    ]))

    per_event = list(col.aggregate([
        {"$match": match},
        {"$group": {"_id": {"product": "$product", "event": "$event"}, "count": {"$sum": 1},
                    "people": {"$addToSet": who},
                    "failures": {"$sum": {"$cond": [{"$eq": ["$success", False]}, 1, 0]}}}},
        {"$project": {"count": 1, "failures": 1, "people": {"$size": "$people"}}},
        {"$sort": {"count": -1}},
    ]))

    daily = list(col.aggregate([
        {"$match": match},
        {"$group": {"_id": {"day": {"$dateToString": {"format": "%Y-%m-%d", "date": "$created_at"}},
                            "product": "$product"},
                    "events": {"$sum": 1}, "people": {"$addToSet": who}}},
        {"$project": {"events": 1, "people": {"$size": "$people"}}},
        {"$sort": {"_id.day": 1}},
    ]))

    top_users = list(col.aggregate([
        {"$match": {**match, "user_id": {"$ne": None}}},
        {"$group": {"_id": {"user_id": "$user_id", "product": "$product"},
                    "email": {"$last": "$email"}, "plan": {"$last": "$plan"},
                    "count": {"$sum": 1}, "last_seen": {"$max": "$created_at"}}},
        {"$sort": {"count": -1}},
        {"$limit": 50},
    ]))

    def breakdown(field):
        return list(col.aggregate([
            {"$match": match},
            {"$group": {"_id": f"${field}", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}}, {"$limit": 10},
        ]))

    top_errors = list(col.aggregate([
        {"$match": {**match, "success": False}},
        {"$group": {"_id": {"product": "$product", "error": "$error"}, "count": {"$sum": 1}}},
        {"$sort": {"count": -1}}, {"$limit": 10},
    ]))

    def top_detail(product, event, key):
        return list(col.aggregate([
            {"$match": {**match, "product": product, "event": event, f"details.{key}": {"$nin": [None, ""]}}},
            {"$unwind": f"$details.{key}"},
            {"$group": {"_id": f"$details.{key}", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}}, {"$limit": 10},
        ]))

    converted = len(col.distinct("anon_id", {**match, "linked_from_anon": True}))

    return jsonify({
        "success": True,
        "days": days,
        "per_product": per_product,
        "per_event": per_event,
        "daily": daily,
        "top_users": [{**u, "last_seen": u["last_seen"].isoformat() + "Z"} for u in top_users],
        "devices": breakdown("device"),
        "browsers": breakdown("browser"),
        "countries": breakdown("country"),
        "sources": breakdown("utm.source"),
        "top_errors": top_errors,
        "top_strategies": top_detail("welth_lab", "run", "strategy"),
        "top_symbols": top_detail("market_regime", "analyze", "symbols"),
        "top_question_types": top_detail("ai_assistant", "message_sent", "question_type"),
        "visitors_converted": converted,
    })


@product_events_bp.route("/api/admin/product-analytics/events", methods=["GET"])
@admin_required
def analytics_events():
    days, since = _range()
    q = {"created_at": {"$gte": since}}
    for f in ("product", "event"):
        if request.args.get(f):
            q[f] = request.args[f]
    if request.args.get("user"):
        term = re.escape(request.args["user"][:100])
        q["$or"] = [{"email": {"$regex": term, "$options": "i"}}, {"user_id": request.args["user"]},
                    {"anon_id": request.args["user"]}]
    try:
        limit = max(1, min(500, int(request.args.get("limit", 200))))
    except ValueError:
        limit = 200
    rows = []
    for d in _get_db().product_events.find(q).sort("created_at", -1).limit(limit):
        d["_id"] = str(d["_id"])
        d["created_at"] = d["created_at"].isoformat() + "Z"
        rows.append(d)
    return jsonify({"success": True, "events": rows})
