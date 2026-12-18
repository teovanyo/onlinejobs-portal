#!/usr/bin/env python3
import hashlib
import hmac
import html
import json
import os
import re
import time
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path

from flask import Flask, g, jsonify, request, render_template, make_response

BASE = Path(__file__).resolve().parent
MODE = os.environ.get("PORTAL_MODE", "indeed").strip().lower()
PREFIX = os.environ.get("MODULE_PREFIX", f"{MODE}:")
SOURCE_API = os.environ.get("SOURCE_API_URL", "https://onlinejobs.stealthagents.us").rstrip("/")
SOURCE_TOKEN = os.environ.get("SOURCE_TOKEN", os.environ.get("ADMIN_TOKEN", ""))
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "change-me")
SESSION_SECRET = os.environ.get("SESSION_SECRET", os.environ.get("ADMIN_TOKEN", "change-me"))
CACHE_TTL = 60
_cache = {"ts": 0, "contacts": []}

app = Flask(__name__, template_folder=str(BASE / "templates"), static_folder=str(BASE / "static"))


def admin_ok():
    token = request.headers.get("X-Admin-Token") or ""
    if token and hmac.compare_digest(token, SOURCE_TOKEN):
        return True
    cookie = request.cookies.get("oj_admin") or ""
    expected = hmac.new(SESSION_SECRET.encode(), b"admin-session", hashlib.sha256).hexdigest()
    return bool(cookie and hmac.compare_digest(cookie, expected))


def source_contacts():
    now = time.time()
    if _cache["contacts"] and now - _cache["ts"] < CACHE_TTL:
        return _cache["contacts"]
    out = []
    page = 1
    while True:
        req = urllib.request.Request(f"{SOURCE_API}/api/outreach/contacts?per_page=200&page={page}",
            headers={"X-Admin-Token": SOURCE_TOKEN, "Accept": "application/json", "User-Agent": "module-portal/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                d = json.load(r)
        except Exception as e:
            print("source fetch failed:", e, flush=True)
            break
        out.extend(d.get("items") or [])
        if page >= d.get("pages", 1):
            break
        page += 1
    _cache["contacts"] = [c for c in out if str(c.get("contact_key") or "").startswith(PREFIX)]
    _cache["ts"] = now
    return _cache["contacts"]


def clean(v):
    v = re.sub(r"<[^>]+>", " ", str(v or ""))
    v = html.unescape(v)
    v = re.sub(r"[\u2014\u2013]", "-", v)
    return re.sub(r"\s+", " ", v).strip()


def contact_view(c, admin=False):
    notes = {}
    try:
        notes = json.loads(c.get("notes") or "{}")
    except Exception:
        pass
    role = clean(notes.get("role") or notes.get("best_title") or c.get("contact_title") or "")
    email = c.get("email") or ""
    return {
        "contact_key": c.get("contact_key"),
        "company": clean(c.get("company")),
        "contact_person": clean(c.get("contact_person")),
        "contact_title": clean(c.get("contact_title")),
        "role": role,
        "domain": clean(c.get("domain")),
        "email": email if admin else "",
        "email_locked": bool(email and not admin),
        "email_verified": bool(c.get("email_verified")),
        "status": c.get("status") or "",
        "sent_at": c.get("sent_at") or "",
        "date": c.get("created_at") or "",
        "location": clean(notes.get("location") or ""),
        "url": notes.get("url") or "",
        "source": notes.get("source") or MODE.title(),
        "category": notes.get("category") or "",
        "kind": notes.get("kind") or "",
    }


@app.get("/healthz")
def healthz():
    cs = source_contacts()
    return jsonify({"ok": True, "module": MODE, "contacts": len(cs)})


@app.get("/")
def index():
    return render_template("module.html", mode=MODE, label=MODE.title())


@app.post("/api/admin/login")
def admin_login():
    data = request.get_json(silent=True) or {}
    if not hmac.compare_digest(str(data.get("password") or ""), str(ADMIN_PASSWORD)):
        return jsonify({"error": "invalid password"}), 401
    expected = hmac.new(SESSION_SECRET.encode(), b"admin-session", hashlib.sha256).hexdigest()
    resp = jsonify({"ok": True})
    resp.set_cookie("oj_admin", expected, httponly=True, secure=request.is_secure, samesite="Lax", max_age=7 * 86400)
    return resp


@app.post("/api/admin/logout")
def admin_logout():
    resp = jsonify({"ok": True})
    resp.delete_cookie("oj_admin")
    return resp


@app.get("/api/admin/check")
def admin_check():
    return jsonify({"authenticated": admin_ok()})


@app.get("/api/data")
def api_data():
    admin = admin_ok()
    cs = [contact_view(c, admin) for c in source_contacts()]
    statuses = Counter(c["status"] for c in cs)
    roles = Counter(c["role"] or "Other" for c in cs)
    sent_today = 0
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for c in cs:
        if c["status"] == "sent" and (c.get("sent_at") or "")[:10] == today:
            sent_today += 1
    stats = {
        "total": len(cs),
        "with_email": sum(1 for c in cs if c["status"] in ("new", "sent", "unverified", "skipped", "unsubscribed", "suppressed", "error") and c["email_verified"]),
        "verified_emails": sum(1 for c in cs if c.get("email_verified")),
        "sent": statuses.get("sent", 0),
        "sent_today": sent_today,
        "new": statuses.get("new", 0),
        "no_email": statuses.get("no_email", 0),
        "unverified": statuses.get("unverified", 0),
        "skipped": statuses.get("skipped", 0),
        "unsubscribed": statuses.get("unsubscribed", 0),
        "not_fit": statuses.get("not_fit", 0),
        "statuses": [{"status": k, "count": v} for k, v in statuses.most_common()],
        "roles": [{"role": k, "count": v} for k, v in roles.most_common(12)],
    }
    return jsonify({"module": MODE, "admin": admin, "stats": stats, "contacts": cs})


@app.errorhandler(404)
def not_found(e):
    if request.path.startswith("/api/"):
        return jsonify({"error": "not found"}), 404
    return render_template("module.html", mode=MODE, label=MODE.title()), 404


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "3000")))
