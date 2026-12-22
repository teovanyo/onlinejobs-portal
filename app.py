#!/usr/bin/env python3
import csv
import hmac
import hashlib
import io
import json
import os
import re
import secrets
import sqlite3
from datetime import datetime, timezone, timedelta
from functools import wraps
from pathlib import Path

from flask import Flask, g, jsonify, request, send_from_directory, render_template, make_response, Response

BASE = Path(__file__).resolve().parent
JOBS_DB = Path(os.environ.get("JOBS_DB", "/data/onlinejobs.db"))
if not JOBS_DB.exists():
    for cand in (BASE / "onlinejobs.db", BASE / "seed" / "onlinejobs.db"):
        if cand.exists():
            JOBS_DB = cand
            break
OUTREACH_DB = Path(os.environ.get("OUTREACH_DB", "/data/outreach.db"))
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "change-me")
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "change-me-token")
UNSUB_SECRET = os.environ.get("UNSUB_SECRET", ADMIN_TOKEN)
SESSION_SECRET = os.environ.get("SESSION_SECRET", ADMIN_TOKEN)

app = Flask(__name__, template_folder=str(BASE / "templates"), static_folder=str(BASE / "static"))


def job_conn():
    if "jobs_db" not in g:
        g.jobs_db = sqlite3.connect(f"file:{JOBS_DB}?mode=ro", uri=True, timeout=10)
        g.jobs_db.row_factory = sqlite3.Row
    return g.jobs_db


def out_conn():
    if "out_db" not in g:
        p = OUTREACH_DB
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(p), timeout=15)
        except Exception:
            conn = sqlite3.connect(str(BASE / "outreach.db"), timeout=15)
        conn.row_factory = sqlite3.Row
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS contacts (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          contact_key TEXT UNIQUE,
          employer_id INTEGER,
          company TEXT,
          contact_person TEXT,
          contact_title TEXT,
          domain TEXT,
          email TEXT,
          email_verified INTEGER DEFAULT 0,
          email_source TEXT,
          job_ids TEXT,
          job_titles TEXT,
          max_monthly_usd INTEGER,
          hours_per_week INTEGER,
          employment_type TEXT,
          status TEXT DEFAULT 'new',
          unsubscribe_token TEXT UNIQUE,
          created_at TEXT,
          updated_at TEXT,
          sent_at TEXT,
          resend_id TEXT,
          subject TEXT,
          notes TEXT,
          error TEXT
        );
        CREATE TABLE IF NOT EXISTS send_log (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          contact_id INTEGER,
          email TEXT,
          resend_id TEXT,
          subject TEXT,
          status TEXT,
          error TEXT,
          created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS suppressions (
          email TEXT PRIMARY KEY,
          reason TEXT,
          contact_id INTEGER,
          created_at TEXT,
          domain TEXT,
          company TEXT,
          company_norm TEXT,
          source TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_contacts_status ON contacts(status);
        CREATE INDEX IF NOT EXISTS idx_contacts_email ON contacts(email);
        """)
        for col in ("email_text", "email_html"):
            try:
                conn.execute(f"ALTER TABLE contacts ADD COLUMN {col} TEXT")
            except Exception:
                pass
        for col in ("domain", "company", "company_norm", "source"):
            try:
                conn.execute(f"ALTER TABLE suppressions ADD COLUMN {col} TEXT")
            except Exception:
                pass
        conn.commit()
        backfill_suppressions(conn)
        conn.commit()
        g.out_db = conn
    return g.out_db


@app.teardown_appcontext
def close_dbs(exc):
    for k in ("jobs_db", "out_db"):
        db = g.pop(k, None)
        if db is not None:
            try:
                db.close()
            except Exception:
                pass


def now_iso():
    return datetime.now(timezone.utc).isoformat()


FREE_EMAIL_DOMAINS = {"gmail.com", "googlemail.com", "yahoo.com", "hotmail.com", "outlook.com", "icloud.com", "proton.me", "protonmail.com", "aol.com", "live.com", "msn.com"}


def norm_domain(value):
    d = (value or "").strip().lower()
    if "@" in d:
        d = d.split("@")[-1]
    d = re.sub(r"^[a-z]+://", "", d)
    if d.startswith("www."):
        d = d[4:]
    d = d.split("/")[0].split(":")[0].strip(".")
    return d if "." in d and " " not in d else ""


def norm_company(value):
    v = re.sub(r"[^a-z0-9]+", "", (value or "").lower())
    for suf in ("llc", "inc", "corp", "ltd", "limited", "co", "company", "plc"):
        if v.endswith(suf) and len(v) > len(suf) + 2:
            v = v[:-len(suf)]
    return v


def load_suppressions(conn):
    rows = [dict(r) for r in conn.execute("SELECT email, domain, company, company_norm, reason, source, contact_id, created_at FROM suppressions ORDER BY created_at DESC").fetchall()]
    emails, domains, companies = set(), set(), set()
    for r in rows:
        em = (r.get("email") or "").strip().lower()
        if em:
            emails.add(em)
        dom = norm_domain(r.get("domain") or "")
        if not dom and em and "@" in em:
            dom = norm_domain(em.split("@")[-1])
        if dom and dom not in FREE_EMAIL_DOMAINS:
            domains.add(dom)
        cn = r.get("company_norm") or norm_company(r.get("company") or "")
        if cn:
            companies.add(cn)
    return rows, emails, domains, companies


def contact_is_suppressed(conn, email="", domain="", company=""):
    _, emails, domains, companies = load_suppressions(conn)
    em = (email or "").strip().lower()
    dom = norm_domain(domain or (em.split("@")[-1] if "@" in em else ""))
    cn = norm_company(company or "")
    return bool((em and em in emails) or (dom and dom not in FREE_EMAIL_DOMAINS and dom in domains) or (cn and cn in companies))


def add_suppression(conn, email="", domain="", company="", reason="do not contact", contact_id=None, source="dashboard"):
    now = now_iso()
    email = (email or "").strip().lower()
    if not contact_id and email:
        c0 = conn.execute("SELECT id FROM contacts WHERE lower(email)=?", (email,)).fetchone()
        if c0:
            contact_id = c0["id"]
    if contact_id and (not email or not domain or not company):
        c = conn.execute("SELECT email, domain, company FROM contacts WHERE id=?", (contact_id,)).fetchone()
        if c:
            email = email or (c["email"] or "").strip().lower()
            domain = domain or c["domain"] or ""
            company = company or c["company"] or ""
    if not domain and email and "@" in email:
        domain = email.split("@")[-1]
    dom = norm_domain(domain or "")
    if dom in FREE_EMAIL_DOMAINS:
        dom = ""
    company = (company or "").strip()
    cn = norm_company(company)
    if email:
        row = conn.execute("SELECT rowid FROM suppressions WHERE email=?", (email,)).fetchone()
        if row:
            conn.execute("""UPDATE suppressions SET reason=COALESCE(NULLIF(?,''),reason), contact_id=COALESCE(?,contact_id),
                domain=COALESCE(NULLIF(?,''),domain), company=COALESCE(NULLIF(?,''),company),
                company_norm=COALESCE(NULLIF(?,''),company_norm), source=COALESCE(NULLIF(?,''),source) WHERE email=?""",
                (reason, contact_id, dom, company, cn, source, email))
        else:
            conn.execute("INSERT INTO suppressions (email,reason,contact_id,created_at,domain,company,company_norm,source) VALUES (?,?,?,?,?,?,?,?)",
                         (email, reason, contact_id, now, dom, company, cn, source))
    elif dom or cn:
        row = None
        if dom:
            row = conn.execute("SELECT rowid FROM suppressions WHERE email IS NULL AND domain=?", (dom,)).fetchone()
        if not row and cn:
            row = conn.execute("SELECT rowid FROM suppressions WHERE email IS NULL AND company_norm=? AND (domain IS NULL OR domain='')", (cn,)).fetchone()
        if row:
            conn.execute("""UPDATE suppressions SET reason=COALESCE(NULLIF(?,''),reason), contact_id=COALESCE(?,contact_id),
                domain=COALESCE(NULLIF(?,''),domain), company=COALESCE(NULLIF(?,''),company),
                company_norm=COALESCE(NULLIF(?,''),company_norm), source=COALESCE(NULLIF(?,''),source) WHERE rowid=?""",
                (reason, contact_id, dom, company, cn, source, row["rowid"]))
        else:
            conn.execute("INSERT INTO suppressions (email,reason,contact_id,created_at,domain,company,company_norm,source) VALUES (NULL,?,?,?,?,?,?,?)",
                         (reason, contact_id, now, dom, company, cn, source))
    return dom, cn


def backfill_suppressions(conn):
    rows = conn.execute("""SELECT s.email, s.contact_id, s.domain AS sdomain, s.company AS scompany, s.company_norm AS scn, s.source,
        c.domain AS cdomain, c.company AS ccompany
        FROM suppressions s LEFT JOIN contacts c ON c.id=s.contact_id
        WHERE s.domain IS NULL OR s.company IS NULL OR s.company_norm IS NULL OR s.source IS NULL""").fetchall()
    for r in rows:
        email = (r["email"] or "").strip().lower()
        dom = norm_domain(r["sdomain"] or r["cdomain"] or (email.split("@")[-1] if "@" in email else ""))
        if dom in FREE_EMAIL_DOMAINS:
            dom = ""
        company = r["scompany"] or r["ccompany"] or ""
        cn = r["scn"] or norm_company(company)
        conn.execute("UPDATE suppressions SET domain=COALESCE(domain,?), company=COALESCE(company,?), company_norm=COALESCE(company_norm,?), source=COALESCE(source,?) WHERE email IS ? AND contact_id IS ?",
                     (dom, company, cn, r["source"] or "legacy", email if email else None, r["contact_id"]))


def mark_company_contacts_suppressed(conn, email="", domain="", company="", keep_status=None, error="do-not-contact suppression"):
    _, emails, domains, companies = load_suppressions(conn)
    em = (email or "").strip().lower()
    dom = norm_domain(domain or (em.split("@")[-1] if "@" in em else ""))
    cn = norm_company(company or "")
    changed = 0
    for c in conn.execute("SELECT id, email, domain, company, status FROM contacts").fetchall():
        cem = (c["email"] or "").strip().lower()
        cdom = norm_domain(c["domain"] or (cem.split("@")[-1] if "@" in cem else ""))
        ccn = norm_company(c["company"] or "")
        hit = bool((em and cem == em) or (dom and dom not in FREE_EMAIL_DOMAINS and cdom == dom) or (cn and ccn == cn))
        if hit:
            new_status = keep_status if (keep_status and cem == em) else "suppressed"
            if new_status != (c["status"] or ""):
                conn.execute("UPDATE contacts SET status=?, error=?, updated_at=? WHERE id=?", (new_status, error, now_iso(), c["id"]))
                changed += 1
    return changed


def admin_ok():
    token = request.headers.get("X-Admin-Token") or ""
    auth = request.headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
    if token and hmac.compare_digest(token, ADMIN_TOKEN):
        return True
    cookie = request.cookies.get("oj_admin") or ""
    if cookie:
        expected = hmac.new(SESSION_SECRET.encode(), b"admin-session", hashlib.sha256).hexdigest()
        if hmac.compare_digest(cookie, expected):
            return True
    return False


def require_admin(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not admin_ok():
            return jsonify({"error": "unauthorized"}), 401
        return fn(*args, **kwargs)
    return wrapper


@app.get("/healthz")
def healthz():
    try:
        n = job_conn().execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        out_conn().execute("SELECT 1").fetchone()
        return jsonify({"ok": True, "jobs": n})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.get("/")
def index():
    return render_template("index.html")


def parse_filters(args):
    where = []
    params = []
    q = (args.get("q") or "").strip()
    status = (args.get("status") or "").strip()
    category = (args.get("category") or "").strip()
    etype = (args.get("type") or "").strip()
    company = (args.get("company") or "").strip()
    employer_id = (args.get("employer_id") or "").strip()
    min_usd = args.get("min_usd")
    max_usd = args.get("max_usd")
    min_hours = args.get("min_hours")
    high = args.get("high")
    date_from = (args.get("date_from") or "").strip()
    date_to = (args.get("date_to") or "").strip()
    if status:
        where.append("j.job_status = ?")
        params.append(status)
    if category:
        where.append("j.category = ?")
        params.append(category)
    if etype:
        where.append("j.employment_type = ?")
        params.append(etype)
    if company:
        where.append("(j.employer_name LIKE ? OR j.business_name LIKE ? OR j.contact_name LIKE ?)")
        params.extend([f"%{company}%"] * 3)
    if employer_id:
        where.append("j.employer_id = ?")
        params.append(int(employer_id))
    if min_usd not in (None, ""):
        where.append("j.monthly_usd_high IS NOT NULL AND j.monthly_usd_high >= ?")
        params.append(float(min_usd))
    if max_usd not in (None, ""):
        where.append("j.monthly_usd_low IS NOT NULL AND j.monthly_usd_low <= ?")
        params.append(float(max_usd))
    if min_hours not in (None, ""):
        where.append("j.hours_per_week >= ?")
        params.append(int(min_hours))
    if high in ("1", "true"):
        where.append("j.high_budget = 1")
    if date_from:
        where.append("j.date_added >= ?")
        params.append(date_from)
    if date_to:
        where.append("j.date_added <= ?")
        params.append(date_to)
    join_fts = ""
    if q:
        tokens = re.findall(r"[A-Za-z0-9_]+", q)
        if tokens:
            match = " AND ".join(f'"{t}"*' for t in tokens)
            join_fts = "JOIN jobs_fts f ON f.rowid = j.job_id"
            where.append("jobs_fts MATCH ?")
            params.append(match)
        else:
            where.append("(j.title LIKE ? OR j.employer_name LIKE ?)")
            params.extend([f"%{q}%", f"%{q}%"])
    return join_fts, where, params


SORTS = {
    "newest": "j.last_updated DESC",
    "date_added": "j.date_added DESC, j.job_id DESC",
    "salary_high": "j.monthly_usd_high IS NULL, j.monthly_usd_high DESC",
    "salary_low": "j.monthly_usd_low IS NULL, j.monthly_usd_low DESC",
    "fit": "j.fit_score DESC, j.last_updated DESC",
    "applications": "j.applications DESC, j.last_updated DESC",
    "hits": "j.hits DESC",
}


def row_job(r):
    return {
        "job_id": r["job_id"],
        "title": r["title"],
        "slug": r["slug"],
        "employer_id": r["employer_id"],
        "employer_name": r["employer_name"],
        "business_name": r["business_name"],
        "contact_name": r["contact_name"],
        "member_since": r["member_since"],
        "total_job_posts": r["total_job_posts"],
        "salary": r["salary"],
        "monthly_usd_low": r["monthly_usd_low"],
        "monthly_usd_high": r["monthly_usd_high"],
        "salary_currency": r["salary_currency"],
        "salary_period": r["salary_period"],
        "employment_type": r["employment_type"],
        "hours_per_week": r["hours_per_week"],
        "date_added": r["date_added"],
        "last_updated": r["last_updated"],
        "job_status": r["job_status"],
        "category": r["category"],
        "fit_score": r["fit_score"],
        "high_budget": bool(r["high_budget"]),
        "skills": r["skills"],
        "url": r["url"],
        "hits": r["hits"],
        "applications": r["applications"],
        "description_snippet": (r["description"] or "")[:280].replace("\n", " "),
    }


@app.get("/api/stats")
def api_stats():
    db = job_conn()
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S")
    total = db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    active = db.execute("SELECT COUNT(*) FROM jobs WHERE job_status='Active'").fetchone()[0]
    new24 = db.execute("SELECT COUNT(*) FROM jobs WHERE last_updated >= ?", (cutoff,)).fetchone()[0]
    new24active = db.execute("SELECT COUNT(*) FROM jobs WHERE last_updated >= ? AND job_status='Active'", (cutoff,)).fetchone()[0]
    employers = db.execute("SELECT COUNT(DISTINCT employer_id) FROM jobs").fetchone()[0]
    high = db.execute("SELECT COUNT(*) FROM jobs WHERE high_budget=1").fetchone()[0]
    high_active = db.execute("SELECT COUNT(*) FROM jobs WHERE high_budget=1 AND job_status='Active'").fetchone()[0]
    high_emp = db.execute("SELECT COUNT(DISTINCT employer_id) FROM jobs WHERE high_budget=1 AND job_status='Active'").fetchone()[0]
    max_updated = db.execute("SELECT MAX(last_updated) FROM jobs").fetchone()[0]
    cats = [dict(r) for r in db.execute("SELECT category, COUNT(*) c FROM jobs WHERE job_status='Active' GROUP BY category ORDER BY c DESC")]
    types = [dict(r) for r in db.execute("SELECT employment_type, COUNT(*) c FROM jobs WHERE job_status='Active' GROUP BY employment_type ORDER BY c DESC")]
    status_counts = [dict(r) for r in db.execute("SELECT job_status, COUNT(*) c FROM jobs GROUP BY job_status ORDER BY c DESC")]
    top_companies = [dict(r) for r in db.execute("""
        SELECT employer_id, COALESCE(NULLIF(MAX(business_name),''), MAX(employer_name)) company,
               MAX(employer_name) employer_name, COUNT(*) jobs,
               SUM(CASE WHEN high_budget=1 THEN 1 ELSE 0 END) high_budget_jobs,
               MAX(monthly_usd_high) max_monthly_usd, MAX(last_updated) last_updated
        FROM jobs WHERE employer_id IS NOT NULL GROUP BY employer_id
        ORDER BY jobs DESC LIMIT 15
    """)]
    out = {}
    try:
        odb = out_conn()
        out = {
            "contacts": odb.execute("SELECT COUNT(*) FROM contacts").fetchone()[0],
            "emails_found": odb.execute("SELECT COUNT(*) FROM contacts WHERE email IS NOT NULL AND email != ''").fetchone()[0],
            "sent": odb.execute("SELECT COUNT(*) FROM contacts WHERE status='sent'").fetchone()[0],
            "unsubscribed": odb.execute("SELECT COUNT(*) FROM suppressions").fetchone()[0],
            "bounced": odb.execute("SELECT COUNT(*) FROM contacts WHERE status='bounced'").fetchone()[0],
        }
    except Exception:
        pass
    return jsonify({
        "total_jobs": total, "active_jobs": active, "new_24h": new24, "new_24h_active": new24active,
        "employers": employers, "high_budget_jobs": high, "high_budget_active": high_active,
        "high_budget_employers_active": high_emp,
        "last_updated": max_updated, "categories": cats, "types": types,
        "statuses": status_counts, "top_companies": top_companies, "outreach": out,
    })


@app.get("/api/jobs")
def api_jobs():
    db = job_conn()
    join_fts, where, params = parse_filters(request.args)
    page = max(1, int(request.args.get("page") or 1))
    per_page = min(100, max(1, int(request.args.get("per_page") or 25)))
    sort = SORTS.get(request.args.get("sort") or "newest", SORTS["newest"])
    wsql = ("WHERE " + " AND ".join(where)) if where else ""
    base = f"FROM jobs j {join_fts} {wsql}"
    total = db.execute(f"SELECT COUNT(*) {base}", params).fetchone()[0]
    rows = db.execute(f"SELECT j.* {base} ORDER BY {sort} LIMIT ? OFFSET ?", params + [per_page, (page - 1) * per_page]).fetchall()
    return jsonify({
        "total": total, "page": page, "per_page": per_page, "pages": (total + per_page - 1) // per_page,
        "items": [row_job(r) for r in rows],
    })


@app.get("/api/job/<int:job_id>")
def api_job(job_id):
    r = job_conn().execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    if not r:
        return jsonify({"error": "not found"}), 404
    d = row_job(r)
    d["description"] = r["description"]
    d["employer_logo"] = r["employer_logo"]
    d["categories"] = r["categories"]
    d["subcategories"] = r["subcategories"]
    d["application_count"] = r["application_count"]
    d["external_link_click_count"] = r["external_link_click_count"]
    d["has_reached_application_limit"] = bool(r["has_reached_application_limit"])
    d["has_reached_external_click_limit"] = bool(r["has_reached_external_click_limit"])
    return jsonify(d)


@app.get("/api/companies")
def api_companies():
    db = job_conn()
    q = (request.args.get("q") or "").strip()
    page = max(1, int(request.args.get("page") or 1))
    per_page = min(100, max(1, int(request.args.get("per_page") or 25)))
    where = "WHERE j.employer_id IS NOT NULL"
    params = []
    if q:
        where += " AND (j.employer_name LIKE ? OR j.business_name LIKE ? OR j.contact_name LIKE ?)"
        params.extend([f"%{q}%"] * 3)
    if request.args.get("high") in ("1", "true"):
        where += " AND j.high_budget = 1"
    total = db.execute(f"SELECT COUNT(DISTINCT j.employer_id) FROM jobs j {where}", params).fetchone()[0]
    rows = db.execute(f"""
        SELECT j.employer_id,
               MAX(j.employer_name) employer_name,
               COALESCE(NULLIF(MAX(j.business_name),''), '') business_name,
               COALESCE(NULLIF(MAX(j.contact_name),''), '') contact_name,
               MAX(j.member_since) member_since,
               MAX(j.total_job_posts) total_job_posts,
               COUNT(*) jobs,
               SUM(CASE WHEN j.job_status='Active' THEN 1 ELSE 0 END) active_jobs,
               SUM(CASE WHEN j.high_budget=1 THEN 1 ELSE 0 END) high_budget_jobs,
               MAX(j.monthly_usd_high) max_monthly_usd,
               MAX(j.last_updated) last_updated,
               MAX(j.fit_score) fit_score
        FROM jobs j {where} GROUP BY j.employer_id
        ORDER BY high_budget_jobs DESC, jobs DESC, last_updated DESC
        LIMIT ? OFFSET ?
    """, params + [per_page, (page - 1) * per_page]).fetchall()
    return jsonify({"total": total, "page": page, "per_page": per_page,
                    "pages": (total + per_page - 1) // per_page,
                    "items": [dict(r) for r in rows]})


@app.get("/api/export.csv")
def api_export():
    db = job_conn()
    join_fts, where, params = parse_filters(request.args)
    sort = SORTS.get(request.args.get("sort") or "newest", SORTS["newest"])
    wsql = ("WHERE " + " AND ".join(where)) if where else ""
    q = db.execute(f"SELECT j.* FROM jobs j {join_fts} {wsql} ORDER BY {sort} LIMIT 50000", params)
    cols = ["job_id", "title", "job_status", "date_added", "last_updated", "employer_id", "employer_name",
            "business_name", "contact_name", "member_since", "total_job_posts", "salary", "monthly_usd_low",
            "monthly_usd_high", "salary_currency", "salary_period", "employment_type", "hours_per_week",
            "category", "fit_score", "high_budget", "skills", "url"]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    for r in q:
        w.writerow([r[c] for c in cols])
    resp = make_response(buf.getvalue())
    resp.headers["Content-Type"] = "text/csv; charset=utf-8"
    resp.headers["Content-Disposition"] = "attachment; filename=onlinejobs-jobs.csv"
    return resp


@app.get("/api/meta")
def api_meta():
    db = job_conn()
    cats = [r[0] for r in db.execute("SELECT DISTINCT category FROM jobs WHERE category IS NOT NULL ORDER BY category")]
    types = [r[0] for r in db.execute("SELECT DISTINCT employment_type FROM jobs WHERE employment_type IS NOT NULL ORDER BY employment_type")]
    statuses = [r[0] for r in db.execute("SELECT DISTINCT job_status FROM jobs WHERE job_status IS NOT NULL")]
    return jsonify({"categories": cats, "types": types, "statuses": statuses, "total": db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]})


@app.post("/api/admin/login")
def admin_login():
    data = request.get_json(silent=True) or {}
    pw = data.get("password") or ""
    if not hmac.compare_digest(str(pw), str(ADMIN_PASSWORD)):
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


def upsert_contact(conn, c):
    now = now_iso()
    key = str(c.get("contact_key") or f"emp:{c.get('employer_id')}" ).strip()
    row = conn.execute("SELECT * FROM contacts WHERE contact_key=?", (key,)).fetchone()
    email = (c.get("email") or "").strip().lower()
    suppressed = None
    if contact_is_suppressed(conn, email, c.get("domain") or "", c.get("company") or ""):
        suppressed = True
    fields = {
        "employer_id": c.get("employer_id"),
        "company": c.get("company") or "",
        "contact_person": c.get("contact_person") or "",
        "contact_title": c.get("contact_title") or "",
        "domain": c.get("domain") or "",
        "email": email,
        "email_verified": 1 if c.get("email_verified") else 0,
        "email_source": c.get("email_source") or "",
        "job_ids": json.dumps(c.get("job_ids") or []),
        "job_titles": json.dumps(c.get("job_titles") or []),
        "max_monthly_usd": c.get("max_monthly_usd"),
        "hours_per_week": c.get("hours_per_week"),
        "employment_type": c.get("employment_type") or "",
        "notes": c.get("notes") or "",
    }
    if row:
        if suppressed:
            fields["status"] = "suppressed"
        elif c.get("status") and row["status"] in ("new", "no_email", "unverified"):
            fields["status"] = c["status"]
        elif email and row["status"] == "no_email":
            fields["status"] = "new"
        sets = ", ".join(f"{k}=?" for k in fields)
        vals = list(fields.values())
        conn.execute(f"UPDATE contacts SET {sets}, updated_at=? WHERE contact_key=?", vals + [now, key])
        cid = row["id"]
        token = row["unsubscribe_token"]
    else:
        token = secrets.token_urlsafe(24)
        status = "suppressed" if suppressed else (c.get("status") or "new")
        cur = conn.execute("""
            INSERT INTO contacts (contact_key, employer_id, company, contact_person, contact_title, domain, email,
              email_verified, email_source, job_ids, job_titles, max_monthly_usd, hours_per_week, employment_type,
              status, unsubscribe_token, created_at, updated_at, notes)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (key, fields["employer_id"], fields["company"], fields["contact_person"], fields["contact_title"],
              fields["domain"], fields["email"], fields["email_verified"], fields["email_source"],
              fields["job_ids"], fields["job_titles"], fields["max_monthly_usd"], fields["hours_per_week"],
              fields["employment_type"], status, token, now, now, fields["notes"]))
        cid = cur.lastrowid
    r = conn.execute("SELECT * FROM contacts WHERE id=?", (cid,)).fetchone()
    return dict(r)


@app.route("/api/outreach/contacts", methods=["GET", "POST"])
def outreach_contacts():
    if request.method == "GET":
        if not admin_ok():
            return jsonify({"error": "unauthorized"}), 401
        conn = out_conn()
        status = (request.args.get("status") or "").strip()
        q = (request.args.get("q") or "").strip()
        page = max(1, int(request.args.get("page") or 1))
        per_page = min(200, max(1, int(request.args.get("per_page") or 50)))
        where = []
        params = []
        if status:
            where.append("status = ?")
            params.append(status)
        if q:
            where.append("(company LIKE ? OR contact_person LIKE ? OR email LIKE ? OR contact_key LIKE ?)")
            params.extend([f"%{q}%"] * 4)
        w = ("WHERE " + " AND ".join(where)) if where else ""
        total = conn.execute(f"SELECT COUNT(*) FROM contacts {w}", params).fetchone()[0]
        rows = conn.execute(f"SELECT * FROM contacts {w} ORDER BY updated_at DESC LIMIT ? OFFSET ?", params + [per_page, (page - 1) * per_page]).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            notes = {}
            try:
                notes = json.loads(d.get("notes") or "{}")
            except Exception:
                pass
            d["job_url"] = notes.get("url") or ""
            d["role"] = notes.get("role") or notes.get("best_title") or ""
            d["location"] = notes.get("location") or ""
            d["source"] = notes.get("source") or ("OnlineJobs.ph" if str(d.get("contact_key") or "").startswith("emp:") else "")
            d["has_email_preview"] = bool(d.get("email_text") or d.get("email_html"))
            items.append(d)
        return jsonify({"total": total, "page": page, "per_page": per_page, "pages": (total + per_page - 1) // per_page, "items": items})
    if not admin_ok():
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    contacts = data.get("contacts") if isinstance(data, dict) else data
    if not isinstance(contacts, list):
        return jsonify({"error": "expected list"}), 400
    conn = out_conn()
    out = []
    for c in contacts:
        out.append(upsert_contact(conn, c))
    conn.commit()
    return jsonify({"ok": True, "count": len(out), "contacts": out})


@app.post("/api/outreach/mark-sent")
def outreach_mark_sent():
    if not admin_ok():
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    key = data.get("contact_key")
    if not key:
        return jsonify({"error": "contact_key required"}), 400
    conn = out_conn()
    row = conn.execute("SELECT * FROM contacts WHERE contact_key=?", (key,)).fetchone()
    if not row:
        return jsonify({"error": "contact not found"}), 404
    ts = data.get("sent_at") or now_iso()
    conn.execute("UPDATE contacts SET status='sent', sent_at=?, resend_id=?, subject=?, email_text=COALESCE(?, email_text), email_html=COALESCE(?, email_html), error=NULL, updated_at=? WHERE contact_key=?",
                 (ts, data.get("resend_id") or "", data.get("subject") or "", data.get("email_text"), data.get("email_html"), now_iso(), key))
    conn.execute("INSERT INTO send_log (contact_id,email,resend_id,subject,status,error,created_at) VALUES (?,?,?,?,?,?,?)",
                 (row["id"], row["email"], data.get("resend_id") or "", data.get("subject") or "", "sent", "", ts))
    conn.commit()
    return jsonify({"ok": True})


@app.post("/api/outreach/update-notes")
def outreach_update_notes():
    if not admin_ok():
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    key = data.get("contact_key")
    patch = data.get("notes")
    if not key or not isinstance(patch, dict):
        return jsonify({"error": "contact_key and notes object required"}), 400
    conn = out_conn()
    row = conn.execute("SELECT id, notes FROM contacts WHERE contact_key=?", (key,)).fetchone()
    if not row:
        return jsonify({"error": "contact not found"}), 404
    try:
        notes = json.loads(row["notes"] or "{}")
    except Exception:
        notes = {}
    notes.update(patch)
    conn.execute("UPDATE contacts SET notes=? WHERE id=?", (json.dumps(notes, ensure_ascii=False), row["id"]))
    conn.commit()
    return jsonify({"ok": True, "contact_key": key, "notes": notes})


@app.post("/api/outreach/mark-status")
def outreach_mark_status():
    if not admin_ok():
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    key = data.get("contact_key")
    status = data.get("status") or ""
    if not key or not status:
        return jsonify({"error": "contact_key and status required"}), 400
    conn = out_conn()
    row = conn.execute("SELECT * FROM contacts WHERE contact_key=?", (key,)).fetchone()
    if not row:
        return jsonify({"error": "contact not found"}), 404
    conn.execute("UPDATE contacts SET status=?, error=?, updated_at=? WHERE contact_key=?",
                 (status, data.get("error") or "", now_iso(), key))
    if status == "bounced":
        add_suppression(conn, email=row["email"], reason=status, contact_id=row["id"], source="resend_bounce")
        mark_company_contacts_suppressed(conn, email=row["email"], domain=row["domain"] or "", company=row["company"] or "", error="suppressed after bounce")
    if status == "complaint":
        add_suppression(conn, email=row["email"], domain=row["domain"] or "", company=row["company"] or "", reason=status, contact_id=row["id"], source="resend_complaint")
        mark_company_contacts_suppressed(conn, email=row["email"], domain=row["domain"] or "", company=row["company"] or "", error="suppressed after complaint")
    if data.get("resend_id"):
        conn.execute("INSERT INTO send_log (contact_id,email,resend_id,subject,status,error,created_at) VALUES (?,?,?,?,?,?,?)",
                     (row["id"], row["email"], data.get("resend_id"), data.get("subject") or "", status, data.get("error") or "", now_iso()))
    conn.commit()
    return jsonify({"ok": True})


@app.route("/api/outreach/suppressions", methods=["GET", "POST"])
def outreach_suppressions():
    if not admin_ok():
        return jsonify({"error": "unauthorized"}), 401
    conn = out_conn()
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip().lower()
        domain = (data.get("domain") or "").strip()
        company = (data.get("company") or "").strip()
        reason = (data.get("reason") or "do not contact request").strip()
        contact_id = None
        key = data.get("contact_key")
        if key:
            row = conn.execute("SELECT id, email, domain, company FROM contacts WHERE contact_key=?", (key,)).fetchone()
            if not row:
                return jsonify({"error": "contact not found"}), 404
            contact_id = row["id"]
            email = email or (row["email"] or "").strip().lower()
            domain = domain or row["domain"] or ""
            company = company or row["company"] or ""
        if email and "@" not in email:
            return jsonify({"error": "valid email required"}), 400
        if not email and not domain and not company:
            return jsonify({"error": "email, domain, company, or contact_key required"}), 400
        dom, cn = add_suppression(conn, email=email, domain=domain, company=company, reason=reason, contact_id=contact_id, source=data.get("source") or "dashboard")
        changed = mark_company_contacts_suppressed(conn, email=email, domain=domain, company=company, error=reason)
        conn.commit()
        return jsonify({"ok": True, "email": email, "domain": dom, "company": company, "company_norm": cn, "updated_contacts": changed})
    rows, _, _, _ = load_suppressions(conn)
    return jsonify({"items": rows, "count": len(rows)})


@app.get("/api/outreach/stats")
def outreach_stats():
    if not admin_ok():
        return jsonify({"error": "unauthorized"}), 401
    conn = out_conn()
    def c(sql, p=()):
        return conn.execute(sql, p).fetchone()[0]
    by_status = [dict(r) for r in conn.execute("SELECT status, COUNT(*) c FROM contacts GROUP BY status ORDER BY c DESC")]
    recent = [dict(r) for r in conn.execute("SELECT * FROM contacts WHERE status='sent' ORDER BY sent_at DESC LIMIT 10")]
    return jsonify({
        "contacts": c("SELECT COUNT(*) FROM contacts"),
        "with_email": c("SELECT COUNT(*) FROM contacts WHERE email IS NOT NULL AND email != ''"),
        "verified": c("SELECT COUNT(*) FROM contacts WHERE email_verified=1"),
        "sent": c("SELECT COUNT(*) FROM contacts WHERE status='sent'"),
        "new": c("SELECT COUNT(*) FROM contacts WHERE status='new'"),
        "suppressed": c("SELECT COUNT(*) FROM suppressions"),
        "by_status": by_status, "recent_sent": recent,
    })


@app.get("/api/module/<name>")
def api_module(name):
    if name not in ("indeed", "linkedin", "freelance", "facebook", "reddit", "xthreads", "reviews", "careers", "funded"):
        return jsonify({"error": "not found"}), 404
    conn = out_conn()
    rows = conn.execute("SELECT * FROM contacts WHERE contact_key LIKE ? ORDER BY CASE WHEN status='sent' THEN 0 ELSE 1 END, COALESCE(sent_at, updated_at) DESC", (name + ":%",)).fetchall()
    admin = admin_ok()
    from collections import Counter
    statuses = Counter()
    roles = Counter()
    items = []
    for r in rows:
        notes = {}
        try:
            notes = json.loads(r["notes"] or "{}")
        except Exception:
            pass
        role = (notes.get("role") or notes.get("best_title") or r["contact_title"] or "").strip()
        status = r["status"] or ""
        statuses[status] += 1
        roles[role or "Other"] += 1
        email = (r["email"] or "").strip()
        items.append({
            "contact_key": r["contact_key"],
            "company": r["company"] or "",
            "contact_person": r["contact_person"] or "",
            "contact_title": r["contact_title"] or "",
            "role": role,
            "domain": r["domain"] or "",
            "email": email if admin else "",
            "email_locked": bool(email and not admin),
            "email_verified": bool(r["email_verified"]),
            "status": status,
            "sent_at": r["sent_at"] or "",
            "location": notes.get("location") or "",
            "url": notes.get("url") or "",
            "source": notes.get("source") or name.title(),
            "kind": notes.get("kind") or "",
            "category": notes.get("category") or "",
        })
    today = now_iso()[:10]
    stats = {
        "total": len(items),
        "verified_emails": sum(1 for x in items if x["email_verified"]),
        "sent": statuses.get("sent", 0),
        "sent_today": sum(1 for x in items if x["status"] == "sent" and (x.get("sent_at") or "")[:10] == today),
        "new": statuses.get("new", 0),
        "no_email": statuses.get("no_email", 0),
        "unverified": statuses.get("unverified", 0),
        "skipped": statuses.get("skipped", 0),
        "unsubscribed": statuses.get("unsubscribed", 0),
        "statuses": [{"status": k, "count": v} for k, v in statuses.most_common()],
        "roles": [{"role": k, "count": v} for k, v in roles.most_common(12)],
    }
    return jsonify({"module": name, "admin": admin, "stats": stats, "contacts": items})


@app.post("/api/outreach/email-preview")
def outreach_email_preview_save():
    if not admin_ok():
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    key = data.get("contact_key")
    if not key:
        return jsonify({"error": "contact_key required"}), 400
    conn = out_conn()
    row = conn.execute("SELECT id FROM contacts WHERE contact_key=?", (key,)).fetchone()
    if not row:
        return jsonify({"error": "contact not found"}), 404
    conn.execute("UPDATE contacts SET subject=COALESCE(?, subject), email_text=?, email_html=?, updated_at=? WHERE contact_key=?",
                 (data.get("subject"), data.get("email_text") or "", data.get("email_html") or "", now_iso(), key))
    conn.commit()
    return jsonify({"ok": True})


@app.get("/api/outreach/email")
def outreach_email_preview():
    if not admin_ok():
        return jsonify({"error": "unauthorized"}), 401
    key = request.args.get("contact_key") or ""
    if not key:
        return jsonify({"error": "contact_key required"}), 400
    row = out_conn().execute("SELECT * FROM contacts WHERE contact_key=?", (key,)).fetchone()
    if not row:
        return jsonify({"error": "not found"}), 404
    notes = {}
    try:
        notes = json.loads(row["notes"] or "{}")
    except Exception:
        pass
    return jsonify({
        "contact_key": row["contact_key"],
        "company": row["company"] or "",
        "contact_person": row["contact_person"] or "",
        "email": row["email"] or "",
        "role": notes.get("role") or notes.get("best_title") or row["contact_title"] or "",
        "subject": row["subject"] or "",
        "text": row["email_text"] or "",
        "html": row["email_html"] or "",
        "sent_at": row["sent_at"] or "",
        "resend_id": row["resend_id"] or "",
    })


@app.get("/unsubscribe")
def unsubscribe():
    token = request.args.get("t") or request.args.get("token") or ""
    if not token:
        return render_template("unsubscribe.html", ok=False, message="Missing unsubscribe token."), 400
    conn = out_conn()
    row = conn.execute("SELECT * FROM contacts WHERE unsubscribe_token=?", (token,)).fetchone()
    if not row:
        return render_template("unsubscribe.html", ok=False, message="This unsubscribe link is not valid."), 404
    add_suppression(conn, email=row["email"], domain=row["domain"] or "", company=row["company"] or "", reason="unsubscribe request", contact_id=row["id"], source="unsubscribe_link")
    mark_company_contacts_suppressed(conn, email=row["email"], domain=row["domain"] or "", company=row["company"] or "", keep_status="unsubscribed", error="company do-not-contact suppression")
    conn.execute("UPDATE contacts SET status='unsubscribed', updated_at=? WHERE id=?", (now_iso(), row["id"]))
    conn.commit()
    return render_template("unsubscribe.html", ok=True, email=row["email"],
                           message="You have been removed from Stealth Agents outreach emails.")


@app.errorhandler(404)
def not_found(e):
    if request.path.startswith("/api/"):
        return jsonify({"error": "not found"}), 404
    return render_template("index.html"), 404


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "3000")), debug=False)
