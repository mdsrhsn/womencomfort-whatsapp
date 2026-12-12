"""
Women Comforts WhatsApp Inbox
A small shared inbox for one WhatsApp Cloud API number.
Flask + PostgreSQL (SQLite works for local testing).
"""
import hashlib
import hmac
import json
import os
import secrets
import threading
from datetime import datetime, timedelta, timezone
from functools import wraps

import requests
from flask import (Flask, Response, abort, flash, jsonify, redirect,
                   render_template, request, session, url_for)
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import func, or_
from werkzeug.security import check_password_hash, generate_password_hash

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
GRAPH_VERSION = os.environ.get("GRAPH_VERSION", "v22.0")
GRAPH = f"https://graph.facebook.com/{GRAPH_VERSION}"
WA_TOKEN = os.environ.get("WA_TOKEN", "")
WA_PHONE_NUMBER_ID = os.environ.get("WA_PHONE_NUMBER_ID", "")
WA_WABA_ID = os.environ.get("WA_WABA_ID", "")
WA_VERIFY_TOKEN = os.environ.get("WA_VERIFY_TOKEN", "")
META_APP_SECRET = os.environ.get("META_APP_SECRET", "")
# Comma separated URLs that get a copy of every webhook (e.g. an n8n agent)
FORWARD_URLS = [u.strip() for u in os.environ.get("FORWARD_URLS", "").split(",") if u.strip()]
BRAND_NAME = os.environ.get("BRAND_NAME", "Women Comforts")
INBOX_API_KEY = os.environ.get("INBOX_API_KEY", "")          # shared with ParcelPilot
AUTO_CONFIRM = os.environ.get("AUTO_CONFIRM") == "1"          # send order_confirm on new orders
CONFIRM_TEMPLATE = os.environ.get("CONFIRM_TEMPLATE", "order_confirm")
CONFIRM_LANG = os.environ.get("CONFIRM_LANG", "en")
REPLY_YES = os.environ.get("REPLY_YES", "Shukriya {name}! Aap ka order {order} confirm ho gaya hai. In sha Allah jald dispatch kar diya jayega.")
REPLY_NO = os.environ.get("REPLY_NO", "Shukriya {name}, aap ka jawab mil gaya. Agar koi sawal ho ya order mein koi tabdeeli chahiye to isi chat par message kar dein.")
LABELS = [l.strip() for l in os.environ.get(
    "LABELS", "New,Order Confirmed,Pending,Return,Complaint,Done").split(",") if l.strip()]

db_url = os.environ.get("DATABASE_URL", "sqlite:///inbox.db")
if db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql://", 1)
if db_url.startswith("postgresql://"):
    db_url = db_url.replace("postgresql://", "postgresql+psycopg2://", 1)

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config["SQLALCHEMY_DATABASE_URI"] = db_url
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_pre_ping": True}
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024 * 1024
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=14)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
if os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("SECURE_COOKIES"):
    app.config["SESSION_COOKIE_SECURE"] = True

db = SQLAlchemy(app)


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------
class User(db.Model):
    __tablename__ = "users"
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    name = db.Column(db.String(120), nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    is_admin = db.Column(db.Boolean, default=False)
    active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=utcnow)


class Contact(db.Model):
    __tablename__ = "contacts"
    id = db.Column(db.Integer, primary_key=True)
    wa_id = db.Column(db.String(32), unique=True, nullable=False, index=True)
    profile_name = db.Column(db.String(200))
    custom_name = db.Column(db.String(200))
    assigned_to = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    label = db.Column(db.String(60))
    notes = db.Column(db.Text)
    unread = db.Column(db.Integer, default=0)
    last_message_at = db.Column(db.DateTime, index=True)
    last_inbound_at = db.Column(db.DateTime)
    last_preview = db.Column(db.String(300))
    archived = db.Column(db.Boolean, default=False)
    has_chat = db.Column(db.Boolean, default=False, index=True)
    created_at = db.Column(db.DateTime, default=utcnow)

    @property
    def display_name(self):
        return self.custom_name or self.profile_name or ("+" + self.wa_id)


class Message(db.Model):
    __tablename__ = "messages"
    id = db.Column(db.Integer, primary_key=True)
    wamid = db.Column(db.String(200), unique=True, index=True)
    contact_id = db.Column(db.Integer, db.ForeignKey("contacts.id"), index=True, nullable=False)
    direction = db.Column(db.String(3), nullable=False)  # in / out
    msg_type = db.Column(db.String(30), default="text")
    body = db.Column(db.Text)
    media_id = db.Column(db.String(100))
    media_mime = db.Column(db.String(100))
    filename = db.Column(db.String(255))
    status = db.Column(db.String(20))  # received / sent / delivered / read / failed
    error = db.Column(db.Text)
    reply_to = db.Column(db.String(200))
    sent_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)
    raw = db.Column(db.Text)


class ShopOrder(db.Model):
    __tablename__ = "shop_orders"
    id = db.Column(db.Integer, primary_key=True)
    ref = db.Column(db.String(80), unique=True, index=True)      # ParcelPilot / Shopify order id
    contact_id = db.Column(db.Integer, db.ForeignKey("contacts.id"), index=True)
    name = db.Column(db.String(40), index=True)                   # e.g. #1234
    customer = db.Column(db.String(120))
    city = db.Column(db.String(80))
    total = db.Column(db.Float, default=0)
    products = db.Column(db.Text)
    status = db.Column(db.String(60))
    created_at = db.Column(db.DateTime, index=True)
    cancelled = db.Column(db.Boolean, default=False)
    confirm_sent_at = db.Column(db.DateTime)
    confirm_error = db.Column(db.String(300))
    stage = db.Column(db.String(30))
    tracking = db.Column(db.String(40))
    courier = db.Column(db.String(40))
    attempt = db.Column(db.String(80))
    is_return = db.Column(db.Boolean, default=False)
    status_at = db.Column(db.DateTime)


RETURN_STAGES = ("returned", "out_for_return", "return_transit")
ALERTS_WA_ID = "alerts"


def order_is_return(o):
    return bool(o.is_return) or (o.stage or "") in RETURN_STAGES


def return_stats(orders):
    """orders, delivered, returned, cancelled, risk ('high' / 'some' / '') for one customer."""
    n = len(orders)
    ret = sum(1 for o in orders if order_is_return(o))
    dlv = sum(1 for o in orders if (o.stage or "") == "delivered")
    cnc = sum(1 for o in orders if o.cancelled or (o.stage or "") == "cancelled")
    risk = ""
    if ret >= 2 or (ret and ret >= dlv):
        risk = "high"
    elif ret:
        risk = "some"
    return {"orders": n, "delivered": dlv, "returned": ret, "cancelled": cnc, "risk": risk}


class OrderReply(db.Model):
    __tablename__ = "order_replies"
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, unique=True, index=True)
    answer = db.Column(db.String(10))
    created_at = db.Column(db.DateTime, default=utcnow)


class PushSub(db.Model):
    __tablename__ = "push_subs"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, index=True)
    endpoint = db.Column(db.Text, unique=True)
    data = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=utcnow)


class AppSetting(db.Model):
    __tablename__ = "app_settings"
    key = db.Column(db.String(60), primary_key=True)
    value = db.Column(db.Text)


class QuickReply(db.Model):
    __tablename__ = "quick_replies"
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(100), nullable=False)
    body = db.Column(db.Text, nullable=False)


class WebhookLog(db.Model):
    __tablename__ = "webhook_log"
    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)
    ok = db.Column(db.Boolean, default=True)
    note = db.Column(db.String(300))
    payload = db.Column(db.Text)


def ensure_vapid():
    """Web push keys, made once and kept in the database."""
    if db.session.get(AppSetting, "vapid_private"):
        return
    try:
        import base64
        from cryptography.hazmat.primitives import serialization
        from py_vapid import Vapid
        v = Vapid()
        v.generate_keys()
        priv = v.private_pem().decode()
        pub = v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        db.session.add(AppSetting(key="vapid_private", value=priv))
        db.session.add(AppSetting(key="vapid_public", value=base64.urlsafe_b64encode(pub).decode().rstrip("=")))
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        print("[push] vapid setup failed:", e, flush=True)


def send_push_all(title, body, url="/"):
    """Phone / desktop notification to every subscribed device (runs in a thread)."""
    with app.app_context():
        priv = db.session.get(AppSetting, "vapid_private")
        if not priv:
            return
        try:
            from py_vapid import Vapid
            from pywebpush import webpush, WebPushException
            vapid = Vapid.from_pem(priv.value.encode())
        except Exception as e:
            print("[push] lib error:", e, flush=True)
            return
        payload = json.dumps({"title": title, "body": body[:180], "url": url})
        for sub in PushSub.query.all():
            try:
                webpush(json.loads(sub.data), payload, vapid_private_key=vapid,
                        vapid_claims={"sub": "mailto:noreply@ecomlinkstudio.com"}, ttl=3600)
            except WebPushException as e:
                code = getattr(getattr(e, "response", None), "status_code", None)
                if code in (404, 410):
                    db.session.delete(sub)
            except Exception as e:
                print("[push] send error:", str(e)[:200], flush=True)
        db.session.commit()


def migrate_columns():
    cols = [("shop_orders", "stage", "VARCHAR(30)"), ("shop_orders", "tracking", "VARCHAR(40)"),
            ("shop_orders", "courier", "VARCHAR(40)"), ("shop_orders", "attempt", "VARCHAR(80)"),
            ("shop_orders", "is_return", "BOOLEAN DEFAULT FALSE"), ("shop_orders", "status_at", "TIMESTAMP")]
    pg = db.engine.dialect.name == "postgresql"
    for table, col, typ in cols:
        try:
            with db.engine.begin() as conn:
                conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {'IF NOT EXISTS ' if pg else ''}{col} {typ}")
        except Exception:
            pass


def init_db():
    with app.app_context():
        db.create_all()
        migrate_columns()
        ensure_vapid()
        pw = os.environ.get("ADMIN_PASSWORD")
        admin = User.query.filter(func.lower(User.username) == os.environ.get("ADMIN_USERNAME", "admin").lower()).first()
        if pw and admin:
            fp = hashlib.sha256(("v1:" + pw).encode()).hexdigest()
            row = db.session.get(AppSetting, "admin_pw_fp")
            if not row or row.value != fp:
                admin.password_hash = generate_password_hash(pw)
                admin.active = True
                db.session.merge(AppSetting(key="admin_pw_fp", value=fp))
                db.session.commit()
        if not User.query.first():
            username = os.environ.get("ADMIN_USERNAME", "admin")
            password = os.environ.get("ADMIN_PASSWORD")
            if password:
                db.session.add(User(username=username, name=os.environ.get("ADMIN_NAME", "Admin"),
                                    password_hash=generate_password_hash(password), is_admin=True))
                db.session.commit()
        db.session.remove()
        db.engine.dispose()   # do not share DB connections with gunicorn workers


# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------
def current_user():
    uid = session.get("uid")
    if not uid:
        return None
    u = db.session.get(User, uid)
    if not u or not u.active:
        return None
    return u


def login_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        u = current_user()
        if not u:
            if request.path.startswith("/api/"):
                return jsonify({"error": "login required"}), 401
            return redirect(url_for("login", next=request.full_path.rstrip("?")))
        request.user = u
        return f(*a, **kw)
    return wrapper


def admin_required(f):
    @wraps(f)
    @login_required
    def wrapper(*a, **kw):
        if not request.user.is_admin:
            abort(403)
        return f(*a, **kw)
    return wrapper


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return session["csrf"]


app.jinja_env.globals["csrf_token"] = csrf_token


def check_csrf():
    sent = request.headers.get("X-CSRF") or request.form.get("csrf")
    if not sent or not hmac.compare_digest(sent, session.get("csrf", "")):
        abort(400, "bad csrf")


# ---------------------------------------------------------------------------
# WhatsApp Cloud API helpers
# ---------------------------------------------------------------------------
def graph_headers():
    return {"Authorization": f"Bearer {WA_TOKEN}"}


def wa_post_message(payload):
    payload = {"messaging_product": "whatsapp", **payload}
    r = requests.post(f"{GRAPH}/{WA_PHONE_NUMBER_ID}/messages",
                      headers=graph_headers(), json=payload, timeout=30)
    data = r.json() if r.content else {}
    if r.status_code >= 400:
        err = data.get("error", {})
        raise RuntimeError(err.get("error_user_msg") or err.get("message") or r.text[:300])
    return data["messages"][0]["id"]


def wa_upload_media(file_storage=None, filename=None, content=None, mime=None):
    if file_storage is not None:
        filename, content, mime = file_storage.filename, file_storage.stream, file_storage.mimetype
    files = {"file": (filename, content, mime)}
    r = requests.post(f"{GRAPH}/{WA_PHONE_NUMBER_ID}/media", headers=graph_headers(),
                      data={"messaging_product": "whatsapp", "type": mime},
                      files=files, timeout=120)
    data = r.json() if r.content else {}
    if r.status_code >= 400:
        err = data.get("error", {})
        raise RuntimeError(err.get("error_user_msg") or err.get("message") or r.text[:300])
    return data["id"]


def to_ogg_opus(raw):
    """Browser recordings (webm/mp4) -> OGG/Opus, the format WhatsApp plays as a voice note."""
    import subprocess, tempfile
    import imageio_ffmpeg
    exe = imageio_ffmpeg.get_ffmpeg_exe()
    with tempfile.TemporaryDirectory() as d:
        src, dst = os.path.join(d, "in"), os.path.join(d, "voice.ogg")
        with open(src, "wb") as f:
            f.write(raw)
        subprocess.run([exe, "-y", "-loglevel", "error", "-i", src, "-vn", "-ac", "1", "-ar", "48000",
                        "-c:a", "libopus", "-b:a", "32k", "-application", "voip", dst],
                       check=True, timeout=120)
        with open(dst, "rb") as f:
            return f.read()


def wa_mark_read(wamid):
    try:
        requests.post(f"{GRAPH}/{WA_PHONE_NUMBER_ID}/messages", headers=graph_headers(),
                      json={"messaging_product": "whatsapp", "status": "read", "message_id": wamid},
                      timeout=15)
    except Exception:
        pass


def window_open(contact):
    if not contact.last_inbound_at:
        return False
    return utcnow() - contact.last_inbound_at < timedelta(hours=24)


def media_kind(mime):
    mime = (mime or "").lower()
    if mime.startswith("image/") and mime in ("image/jpeg", "image/png"):
        return "image"
    if mime.startswith("video/"):
        return "video"
    if mime.startswith("audio/"):
        return "audio"
    return "document"


# ---------------------------------------------------------------------------
# Webhook
# ---------------------------------------------------------------------------
def preview_for(m):
    if m.body:
        return m.body[:280]
    return {"image": "📷 Photo", "video": "🎥 Video", "audio": "🎤 Voice/Audio",
            "document": "📄 " + (m.filename or "Document"), "sticker": "Sticker",
            "location": "📍 Location"}.get(m.msg_type, m.msg_type)


def normalize_pk(raw):
    num = "".join(ch for ch in str(raw or "") if ch.isdigit())
    if num.startswith("00"):
        num = num[2:]
    if num.startswith("0092"):
        num = num[4:]
    if num.startswith("03") and len(num) == 11:
        num = "92" + num[1:]
    elif num.startswith("3") and len(num) == 10:
        num = "92" + num
    return num if 10 <= len(num) <= 15 else ""


def get_or_create_contact(wa_id, name=None, label=None):
    c = Contact.query.filter_by(wa_id=wa_id).first()
    if not c:
        c = Contact(wa_id=wa_id, profile_name=name, label=label)
        db.session.add(c)
        db.session.flush()
    elif name and c.profile_name != name:
        c.profile_name = name
    return c


def parse_inbound(msg):
    t = msg.get("type", "text")
    body, media_id, mime, filename = None, None, None, None
    if t == "text":
        body = msg.get("text", {}).get("body")
    elif t in ("image", "video", "audio", "document", "sticker"):
        part = msg.get(t, {})
        media_id = part.get("id")
        mime = part.get("mime_type")
        filename = part.get("filename")
        body = part.get("caption")
    elif t == "location":
        loc = msg.get("location", {})
        body = f"{loc.get('name') or ''} {loc.get('address') or ''} https://maps.google.com/?q={loc.get('latitude')},{loc.get('longitude')}".strip()
    elif t == "contacts":
        names = [c.get("name", {}).get("formatted_name", "") + " " +
                 ", ".join(p.get("phone", "") for p in c.get("phones", []))
                 for c in msg.get("contacts", [])]
        body = "👤 " + "; ".join(names)
    elif t == "button":
        body = msg.get("button", {}).get("text")
    elif t == "interactive":
        it = msg.get("interactive", {})
        rep = it.get("button_reply") or it.get("list_reply") or {}
        body = rep.get("title") or json.dumps(it)[:200]
    elif t == "reaction":
        r = msg.get("reaction", {})
        body = f"Reacted {r.get('emoji', '')}"
    elif t == "order":
        body = "🛒 Order: " + json.dumps(msg.get("order", {}))[:250]
    elif t == "unsupported":
        body = "(Message type not supported by WhatsApp API)"
    else:
        body = f"({t})"
    return t, body, media_id, mime, filename


def auto_reply_order(c, answer):
    """Customer pressed Yes/No on our order_confirm template: send one thank-you text (window is open now)."""
    db.session.flush()
    done = db.session.query(OrderReply.order_id)
    o = (ShopOrder.query.filter(ShopOrder.contact_id == c.id, ShopOrder.confirm_sent_at.isnot(None),
                                ~ShopOrder.id.in_(done))
         .order_by(ShopOrder.confirm_sent_at.desc()).first())
    if not o or not WA_TOKEN:
        return
    db.session.add(OrderReply(order_id=o.id, answer=answer))
    text = (REPLY_YES if answer == "yes" else REPLY_NO).format(name=first_name(o.customer or c.profile_name),
                                                               order=o.name or "")
    try:
        wamid = wa_post_message({"to": c.wa_id, "type": "text", "text": {"body": text}})
        db.session.add(Message(wamid=wamid, contact_id=c.id, direction="out", msg_type="text", body=text,
                               status="sent", created_at=utcnow() + timedelta(seconds=1)))
    except Exception as e:
        db.session.add(Message(contact_id=c.id, direction="out", msg_type="text", body=text,
                               status="failed", error=str(e)[:500], created_at=utcnow() + timedelta(seconds=1)))


PENDING_PUSH = []


def handle_webhook(data):
    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            names = {c.get("wa_id"): c.get("profile", {}).get("name") for c in value.get("contacts", [])}
            for msg in value.get("messages", []):
                wamid = msg.get("id")
                if wamid and Message.query.filter_by(wamid=wamid).first():
                    continue
                wa_from = msg.get("from")
                c = get_or_create_contact(wa_from, names.get(wa_from), label="New")
                c.has_chat = True
                t, body, media_id, mime, filename = parse_inbound(msg)
                ts = datetime.fromtimestamp(int(msg.get("timestamp", "0")) or utcnow().timestamp(),
                                            tz=timezone.utc).replace(tzinfo=None)
                m = Message(wamid=wamid, contact_id=c.id, direction="in", msg_type=t, body=body,
                            media_id=media_id, media_mime=mime, filename=filename,
                            status="received", created_at=ts,
                            reply_to=(msg.get("context") or {}).get("id"),
                            raw=json.dumps(msg)[:20000])
                db.session.add(m)
                if t in ("button", "interactive") and body:
                    answer = body.strip().lower()
                    if answer == "yes":
                        c.label = "Order Confirmed"
                    elif answer == "no":
                        c.label = "Pending"
                    if answer in ("yes", "no"):
                        auto_reply_order(c, answer)
                c.unread = (c.unread or 0) + 1
                PENDING_PUSH.append((c.display_name, preview_for(m), c.id))
                c.last_message_at = ts
                c.last_inbound_at = ts
                c.last_preview = preview_for(m)
                c.archived = False
            # Messages sent from another tool or the phone (echoes), if Meta sends them
            for msg in value.get("message_echoes", []):
                wamid = msg.get("id")
                if wamid and Message.query.filter_by(wamid=wamid).first():
                    continue
                to = msg.get("to")
                if not to:
                    continue
                c = get_or_create_contact(to)
                t, body, media_id, mime, filename = parse_inbound(msg)
                ts = datetime.fromtimestamp(int(msg.get("timestamp", "0")) or utcnow().timestamp(),
                                            tz=timezone.utc).replace(tzinfo=None)
                m = Message(wamid=wamid, contact_id=c.id, direction="out", msg_type=t, body=body,
                            media_id=media_id, media_mime=mime, filename=filename,
                            status="sent", created_at=ts, raw=json.dumps(msg)[:20000])
                db.session.add(m)
                c.last_message_at = ts
                c.last_preview = "You: " + preview_for(m)
            for st in value.get("statuses", []):
                m = Message.query.filter_by(wamid=st.get("id")).first()
                rank = {"sent": 1, "delivered": 2, "read": 3, "failed": 4}
                new = st.get("status")
                if m:
                    if rank.get(new, 0) >= rank.get(m.status or "", 0):
                        m.status = new
                    if new == "failed":
                        errs = st.get("errors") or []
                        if errs:
                            e = errs[0]
                            m.error = (e.get("error_data", {}).get("details") or e.get("message")
                                       or e.get("title") or "failed")[:500]
                else:
                    # A message sent by another tool (e.g. WhatsApp for Shopify): keep a record
                    to = st.get("recipient_id")
                    if to and new in ("sent", "delivered", "read"):
                        c = get_or_create_contact(to)
                        ts = datetime.fromtimestamp(int(st.get("timestamp", "0")) or utcnow().timestamp(),
                                                    tz=timezone.utc).replace(tzinfo=None)
                        db.session.add(Message(wamid=st.get("id"), contact_id=c.id, direction="out",
                                               msg_type="system", status=new, created_at=ts,
                                               body="(Sent by another app, e.g. order update)"))
                        if not c.last_message_at or ts > c.last_message_at:
                            c.last_message_at = ts
                            c.last_preview = "Order update / other app"
    db.session.commit()


def forward_copy(raw_body, signature):
    for url in FORWARD_URLS:
        try:
            requests.post(url, data=raw_body, timeout=10,
                          headers={"Content-Type": "application/json",
                                   "X-Hub-Signature-256": signature or ""})
        except Exception:
            pass


@app.route("/webhook", methods=["GET"])
def webhook_verify():
    if (request.args.get("hub.mode") == "subscribe" and WA_VERIFY_TOKEN
            and hmac.compare_digest(request.args.get("hub.verify_token", ""), WA_VERIFY_TOKEN)):
        return Response(request.args.get("hub.challenge", ""), mimetype="text/plain")
    return Response("forbidden", status=403)


@app.route("/webhook", methods=["POST"])
def webhook_receive():
    raw = request.get_data()
    sig = request.headers.get("X-Hub-Signature-256", "")
    if META_APP_SECRET:
        expected = "sha256=" + hmac.new(META_APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            db.session.add(WebhookLog(ok=False, note="bad signature"))
            db.session.commit()
            return Response("bad signature", status=403)
    try:
        data = json.loads(raw or b"{}")
        del PENDING_PUSH[:]
        handle_webhook(data)
        db.session.add(WebhookLog(ok=True, note="ok", payload=raw.decode("utf-8", "ignore")[:5000]))
        db.session.commit()
        for name, prev, cid in list(PENDING_PUSH)[:5]:
            threading.Thread(target=send_push_all, args=(name, prev, f"/?c={cid}"), daemon=True).start()
        del PENDING_PUSH[:]
    except Exception as e:  # never make Meta retry forever on our bug
        db.session.rollback()
        db.session.add(WebhookLog(ok=False, note=str(e)[:300], payload=raw.decode("utf-8", "ignore")[:5000]))
        db.session.commit()
    if FORWARD_URLS:
        threading.Thread(target=forward_copy, args=(raw, sig), daemon=True).start()
    return Response("ok", status=200)


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        u = User.query.filter(func.lower(User.username) == request.form.get("username", "").strip().lower()).first()
        if u and u.active and check_password_hash(u.password_hash, request.form.get("password", "")):
            session.clear()
            session.permanent = True
            session["uid"] = u.id
            nxt = request.args.get("next") or "/"
            if not nxt.startswith("/") or nxt.startswith("//"):
                nxt = "/"
            return redirect(nxt)
        flash("Username ya password ghalat hai")
    return render_template("login.html", brand=BRAND_NAME)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@login_required
def inbox():
    users = User.query.filter_by(active=True).order_by(User.name).all()
    return render_template("inbox.html", user=request.user, users=users, labels=LABELS,
                           brand=BRAND_NAME, configured=bool(WA_TOKEN and WA_PHONE_NUMBER_ID))


@app.route("/users", methods=["GET", "POST"])
@admin_required
def users_page():
    if request.method == "POST":
        check_csrf()
        action = request.form.get("action")
        if action == "add":
            username = request.form.get("username", "").strip().lower()
            pw = request.form.get("password", "")
            if not username or len(pw) < 6:
                flash("Username aur kam az kam 6 character ka password chahiye")
            elif User.query.filter(func.lower(User.username) == username).first():
                flash("Yeh username pehle se hai")
            else:
                db.session.add(User(username=username, name=request.form.get("name", username).strip() or username,
                                    password_hash=generate_password_hash(pw),
                                    is_admin=bool(request.form.get("is_admin"))))
                db.session.commit()
                flash("User ban gaya")
        elif action in ("toggle", "reset"):
            u = db.session.get(User, int(request.form.get("user_id", 0)))
            if u and u.id != request.user.id:
                if action == "toggle":
                    u.active = not u.active
                else:
                    pw = request.form.get("password", "")
                    if len(pw) >= 6:
                        u.password_hash = generate_password_hash(pw)
                        flash("Password badal gaya")
                db.session.commit()
        elif action == "qr_add":
            t, b = request.form.get("title", "").strip(), request.form.get("body", "").strip()
            if t and b:
                db.session.add(QuickReply(title=t, body=b))
                db.session.commit()
        elif action == "qr_del":
            q = db.session.get(QuickReply, int(request.form.get("qr_id", 0)))
            if q:
                db.session.delete(q)
                db.session.commit()
        return redirect(url_for("users_page"))
    logs = WebhookLog.query.order_by(WebhookLog.id.desc()).limit(10).all()
    if request.args.get("subscribe"):
        subscribe_app_to_waba()
    return render_template("users.html", user=request.user, users=User.query.order_by(User.id).all(),
                           quick=QuickReply.query.order_by(QuickReply.title).all(), logs=logs,
                           brand=BRAND_NAME, forward=len(FORWARD_URLS), wa=wa_connection_status())


@app.route("/password", methods=["POST"])
@login_required
def change_password():
    check_csrf()
    u = request.user
    if not check_password_hash(u.password_hash, request.form.get("old", "")):
        flash("Purana password ghalat hai")
    elif len(request.form.get("new", "")) < 6:
        flash("Naya password kam az kam 6 character")
    else:
        u.password_hash = generate_password_hash(request.form["new"])
        db.session.commit()
        flash("Password badal gaya")
    return redirect(url_for("inbox"))


@app.route("/manifest.webmanifest")
def manifest():
    data = {"name": f"{BRAND_NAME} Inbox", "short_name": "WC Inbox", "start_url": "/", "scope": "/",
            "display": "standalone", "background_color": "#ffffff", "theme_color": "#00a884",
            "icons": [{"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
                      {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}]}
    return Response(json.dumps(data), mimetype="application/manifest+json")


SW_JS = """
self.addEventListener('install', e => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', () => {});
self.addEventListener('push', e => {
  let d = {}; try { d = e.data.json(); } catch (x) { d = {title: 'WhatsApp', body: e.data ? e.data.text() : ''}; }
  e.waitUntil(self.registration.showNotification(d.title || 'New message', {
    body: d.body || '', icon: '/static/icon-192.png', badge: '/static/icon-192.png', data: {url: d.url || '/'}, tag: d.url || 'wc'}));
});
self.addEventListener('notificationclick', e => {
  e.notification.close();
  const url = (e.notification.data && e.notification.data.url) || '/';
  e.waitUntil(clients.matchAll({type: 'window', includeUncontrolled: true}).then(list => {
    for (const c of list) { if ('focus' in c) { c.navigate(url); return c.focus(); } }
    return clients.openWindow(url);
  }));
});
"""


@app.route("/sw.js")
def service_worker():
    r = Response(SW_JS, mimetype="application/javascript")
    r.headers["Cache-Control"] = "no-cache"
    return r


@app.route("/api/push/key")
@login_required
def push_key():
    row = db.session.get(AppSetting, "vapid_public")
    return jsonify({"key": row.value if row else None})


@app.route("/api/push/subscribe", methods=["POST"])
@login_required
def push_subscribe():
    check_csrf()
    sub = request.get_json(force=True) or {}
    ep = sub.get("endpoint")
    if not ep:
        return jsonify({"error": "no endpoint"}), 400
    row = PushSub.query.filter_by(endpoint=ep).first() or PushSub(endpoint=ep)
    row.user_id = request.user.id
    row.data = json.dumps(sub)
    db.session.add(row)
    db.session.commit()
    threading.Thread(target=send_push_all, args=("Notifications on", "Is device par naye WhatsApp messages ka alert aayega.", "/"),
                     daemon=True).start()
    return jsonify({"ok": True})


@app.route("/health")
def health():
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# JSON API used by the inbox page
# ---------------------------------------------------------------------------
def contact_json(c, users_by_id):
    return {
        "id": c.id, "wa_id": c.wa_id, "name": c.display_name, "profile_name": c.profile_name,
        "custom_name": c.custom_name, "unread": c.unread or 0, "label": c.label,
        "assigned_to": c.assigned_to,
        "assigned_name": users_by_id.get(c.assigned_to).name if c.assigned_to in users_by_id else None,
        "last_message_at": c.last_message_at.isoformat() + "Z" if c.last_message_at else None,
        "last_preview": c.last_preview or "", "window_open": window_open(c),
        "window_closes_at": (c.last_inbound_at + timedelta(hours=24)).isoformat() + "Z" if c.last_inbound_at else None,
        "notes": c.notes or "", "archived": bool(c.archived), "is_alerts": c.wa_id == ALERTS_WA_ID,
    }


def message_json(m, users_by_id):
    return {
        "id": m.id, "wamid": m.wamid, "direction": m.direction, "type": m.msg_type,
        "body": m.body or "", "media_id": m.media_id, "mime": m.media_mime, "filename": m.filename,
        "status": m.status, "error": m.error,
        "sent_by": users_by_id.get(m.sent_by).name if m.sent_by in users_by_id else None,
        "at": m.created_at.isoformat() + "Z" if m.created_at else None,
        "copy": alert_copy_text(m), "excel": alert_has_rows(m),
    }


def _alert_info(m):
    if m.msg_type != "alert" or not m.raw:
        return {}
    try:
        return json.loads(m.raw)
    except ValueError:
        return {}


def alert_copy_text(m):
    if m.msg_type != "alert":
        return None
    return _alert_info(m).get("copy") or m.body or ""


def alert_has_rows(m):
    return bool(_alert_info(m).get("rows")) if m.msg_type == "alert" else False


@app.route("/api/contacts")
@login_required
def api_contacts():
    users_by_id = {u.id: u for u in User.query.all()}
    q = Contact.query
    f = request.args.get("filter", "all")
    if f == "mine":
        q = q.filter(Contact.assigned_to == request.user.id)
    elif f == "unassigned":
        q = q.filter(Contact.assigned_to.is_(None))
    elif f == "unread":
        q = q.filter(Contact.unread > 0)
    elif f == "archived":
        q = q.filter(Contact.archived.is_(True))
    if f != "archived":
        q = q.filter(or_(Contact.archived.is_(False), Contact.archived.is_(None)))
    s = (request.args.get("q") or "").strip()
    last_order = db.session.query(ShopOrder.contact_id, func.max(ShopOrder.created_at).label("lo")) \
        .group_by(ShopOrder.contact_id).subquery()
    if f == "customers":
        q = q.join(last_order, last_order.c.contact_id == Contact.id)
    elif request.args.get("all_contacts") != "1" and not s:
        q = q.filter(Contact.has_chat.is_(True))
    label = request.args.get("label")
    if label:
        q = q.filter(Contact.label == label)
    if s:
        like = f"%{s}%"
        digits = normalize_pk(s) or "".join(ch for ch in s if ch.isdigit())
        conds = [Contact.profile_name.ilike(like), Contact.custom_name.ilike(like), Contact.notes.ilike(like),
                 Contact.id.in_(db.session.query(ShopOrder.contact_id).filter(ShopOrder.name.ilike(like)))]
        if digits:
            conds.append(Contact.wa_id.ilike(f"%{digits[-10:]}%"))
        q = q.filter(or_(*conds))
    if f == "customers":
        q = q.order_by(last_order.c.lo.desc()).limit(300)
    elif s:
        q = q.order_by(Contact.last_message_at.desc().nullslast(), Contact.id.desc()).limit(300)
    else:
        q = q.filter(Contact.last_message_at.isnot(None)).order_by(Contact.last_message_at.desc()).limit(300)
    rows = q.all()
    by_contact = {}
    if rows:
        for o in ShopOrder.query.filter(ShopOrder.contact_id.in_([c.id for c in rows])).all():
            by_contact.setdefault(o.contact_id, []).append(o)
    contacts = []
    for c in rows:
        d = contact_json(c, users_by_id)
        st = return_stats(by_contact.get(c.id, []))
        d["orders"], d["returned"], d["risk"] = st["orders"], st["returned"], st["risk"]
        contacts.append(d)
    total_unread = db.session.query(func.coalesce(func.sum(Contact.unread), 0)).scalar() or 0
    last_in = db.session.query(func.max(Message.id)).filter(Message.direction == "in").scalar() or 0
    return jsonify({"contacts": contacts, "total_unread": int(total_unread), "last_in_id": last_in})


@app.route("/api/contacts/<int:cid>/messages")
@login_required
def api_messages(cid):
    c = db.session.get(Contact, cid) or abort(404)
    users_by_id = {u.id: u for u in User.query.all()}
    after = request.args.get("after", type=int)
    q = Message.query.filter_by(contact_id=cid)
    if after:
        msgs = q.filter(Message.id > after).order_by(Message.created_at, Message.id).all()
    else:
        msgs = list(reversed(q.order_by(Message.created_at.desc(), Message.id.desc()).limit(300).all()))
    if c.unread and request.args.get("mark_read", "1") == "1":
        c.unread = 0
        last_in = Message.query.filter_by(contact_id=cid, direction="in").order_by(Message.id.desc()).first()
        db.session.commit()
        if last_in and last_in.wamid and WA_TOKEN and os.environ.get("SEND_READ_RECEIPTS", "1") == "1":
            threading.Thread(target=wa_mark_read, args=(last_in.wamid,), daemon=True).start()
    all_orders = ShopOrder.query.filter_by(contact_id=cid).order_by(ShopOrder.created_at.desc()).all()
    return jsonify({"contact": contact_json(c, users_by_id),
                    "stats": return_stats(all_orders),
                    "orders": [{"name": o.name, "total": o.total, "city": o.city, "products": o.products,
                                "status": o.status, "cancelled": bool(o.cancelled), "stage": o.stage,
                                "tracking": o.tracking, "courier": o.courier, "attempt": o.attempt,
                                "is_return": order_is_return(o),
                                "confirm_sent": bool(o.confirm_sent_at),
                                "at": o.created_at.isoformat() + "Z" if o.created_at else None}
                               for o in all_orders[:5]],
                    "messages": [message_json(m, users_by_id) for m in msgs]})


@app.route("/api/contacts/<int:cid>", methods=["PATCH"])
@login_required
def api_update_contact(cid):
    check_csrf()
    c = db.session.get(Contact, cid) or abort(404)
    data = request.get_json(force=True) or {}
    if "assigned_to" in data:
        c.assigned_to = int(data["assigned_to"]) if data["assigned_to"] else None
    if "label" in data:
        c.label = data["label"] or None
    if "notes" in data:
        c.notes = (data["notes"] or "")[:5000]
    if "custom_name" in data:
        c.custom_name = (data["custom_name"] or "").strip()[:200] or None
    if "archived" in data:
        c.archived = bool(data["archived"])
    if data.get("mark_unread"):
        c.unread = max(c.unread or 0, 1)
    db.session.commit()
    return jsonify({"ok": True})


@app.route("/api/contacts/new", methods=["POST"])
@login_required
def api_new_contact():
    check_csrf()
    data = request.get_json(force=True) or {}
    num = normalize_pk(data.get("number", ""))
    if not num:
        return jsonify({"error": "Number theek nahi"}), 400
    c = get_or_create_contact(num)
    c.has_chat = True
    if data.get("name"):
        c.custom_name = data["name"][:200]
    if not c.last_message_at:
        c.last_message_at = utcnow()
        c.last_preview = "New chat"
    db.session.commit()
    return jsonify({"id": c.id})


def record_out(c, msg_type, body, wamid=None, media_id=None, mime=None, filename=None, error=None):
    m = Message(wamid=wamid, contact_id=c.id, direction="out", msg_type=msg_type, body=body,
                media_id=media_id, media_mime=mime, filename=filename,
                status="failed" if error else "sent", error=error, sent_by=request.user.id)
    db.session.add(m)
    c.last_message_at = utcnow()
    c.last_preview = "You: " + preview_for(m)
    c.has_chat = True
    if not c.assigned_to:
        c.assigned_to = request.user.id
    db.session.commit()
    return m


@app.route("/api/contacts/<int:cid>/send", methods=["POST"])
@login_required
def api_send(cid):
    check_csrf()
    c = db.session.get(Contact, cid) or abort(404)
    if not (WA_TOKEN and WA_PHONE_NUMBER_ID):
        return jsonify({"error": "WhatsApp token abhi set nahi hai"}), 400
    if not window_open(c):
        return jsonify({"error": "24 ghante ki window band hai. Template bhejein."}), 400
    users_by_id = {u.id: u for u in User.query.all()}
    reply_to = request.form.get("reply_to") or None
    upload = request.files.get("file")
    text = (request.form.get("text") or "").strip()
    ctx = {"context": {"message_id": reply_to}} if reply_to else {}
    try:
        if upload and upload.filename and request.form.get("voice") == "1":
            ogg = to_ogg_opus(upload.read())
            media_id = wa_upload_media(filename="voice.ogg", content=ogg, mime="audio/ogg")
            try:
                wamid = wa_post_message({"to": c.wa_id, "type": "audio",
                                         "audio": {"id": media_id, "voice": True}, **ctx})
            except RuntimeError:
                wamid = wa_post_message({"to": c.wa_id, "type": "audio", "audio": {"id": media_id}, **ctx})
            m = record_out(c, "audio", None, wamid, media_id, "audio/ogg", "voice.ogg")
        elif upload and upload.filename:
            kind = media_kind(upload.mimetype)
            media_id = wa_upload_media(upload)
            part = {"id": media_id}
            if kind in ("image", "video", "document") and text:
                part["caption"] = text
            if kind == "document":
                part["filename"] = upload.filename
            wamid = wa_post_message({"to": c.wa_id, "type": kind, kind: part, **ctx})
            m = record_out(c, kind, text if kind != "audio" else None, wamid, media_id,
                           upload.mimetype, upload.filename)
            if kind == "audio" and text:
                wamid2 = wa_post_message({"to": c.wa_id, "type": "text", "text": {"body": text}})
                record_out(c, "text", text, wamid2)
        elif text:
            wamid = wa_post_message({"to": c.wa_id, "type": "text",
                                     "text": {"body": text, "preview_url": True}, **ctx})
            m = record_out(c, "text", text, wamid)
        else:
            return jsonify({"error": "Khali message"}), 400
    except Exception as e:
        m = record_out(c, "text", text or (upload.filename if upload else ""), error=str(e)[:500])
        return jsonify({"error": str(e)[:300], "message": message_json(m, users_by_id)}), 502
    return jsonify({"message": message_json(m, users_by_id)})


_tpl_cache = {"at": None, "data": []}


@app.route("/api/templates")
@login_required
def api_templates():
    if not (WA_TOKEN and WA_WABA_ID):
        return jsonify({"templates": [], "error": "WABA id ya token set nahi"})
    if _tpl_cache["at"] and utcnow() - _tpl_cache["at"] < timedelta(minutes=5) and not request.args.get("refresh"):
        return jsonify({"templates": _tpl_cache["data"]})
    out, url = [], f"{GRAPH}/{WA_WABA_ID}/message_templates"
    params = {"limit": 100, "fields": "name,language,status,category,components"}
    try:
        while url:
            r = requests.get(url, headers=graph_headers(), params=params, timeout=30)
            d = r.json()
            if r.status_code >= 400:
                return jsonify({"templates": [], "error": d.get("error", {}).get("message", "error")})
            for t in d.get("data", []):
                if t.get("status") != "APPROVED":
                    continue
                body = next((x.get("text", "") for x in t.get("components", []) if x.get("type") == "BODY"), "")
                header = next((x for x in t.get("components", []) if x.get("type") == "HEADER"), None)
                out.append({"name": t["name"], "language": t["language"], "category": t.get("category"),
                            "body": body, "header_format": header.get("format") if header else None,
                            "header_text": header.get("text") if header else None,
                            "vars": body.count("{{")})
            url = d.get("paging", {}).get("next")
            params = None
    except Exception as e:
        return jsonify({"templates": [], "error": str(e)[:200]})
    _tpl_cache.update(at=utcnow(), data=out)
    return jsonify({"templates": out})


@app.route("/api/contacts/<int:cid>/template", methods=["POST"])
@login_required
def api_send_template(cid):
    check_csrf()
    c = db.session.get(Contact, cid) or abort(404)
    if c.wa_id == ALERTS_WA_ID:
        return jsonify({"error": "Yeh alerts ki chat hai, yahan se message nahi jata"}), 400
    users_by_id = {u.id: u for u in User.query.all()}
    data = request.get_json(force=True) or {}
    name, lang = data.get("name"), data.get("language", "en")
    params = [str(p) for p in data.get("params", [])]
    body = data.get("preview") or f"Template: {name}"
    try:
        m = send_template_to(c, name, lang, params, body, request.user.id)
        db.session.commit()
    except Exception as e:
        m = record_out(c, "template", body, error=str(e)[:500])
        return jsonify({"error": str(e)[:300], "message": message_json(m, users_by_id)}), 502
    return jsonify({"message": message_json(m, users_by_id)})


def send_template_to(c, name, lang, params, preview, user_id=None):
    tpl = {"name": name, "language": {"code": lang}}
    if params:
        tpl["components"] = [{"type": "body", "parameters": [{"type": "text", "text": p} for p in params]}]
    wamid = wa_post_message({"to": c.wa_id, "type": "template", "template": tpl})
    m = Message(wamid=wamid, contact_id=c.id, direction="out", msg_type="template", body=preview,
                status="sent", sent_by=user_id)
    db.session.add(m)
    c.has_chat = True
    c.last_message_at = utcnow()
    c.last_preview = (preview or "")[:300]
    return m


def first_name(n):
    n = (n or "").strip()
    return n.split()[0].title() if n else "Customer"


@app.route("/api/ext/orders", methods=["POST"])
def api_ext_orders():
    """ParcelPilot pushes Shopify orders here: saves customers and (optionally) sends order confirmation."""
    key = request.headers.get("X-Api-Key", "")
    if not INBOX_API_KEY or not hmac.compare_digest(key, INBOX_API_KEY):
        return jsonify({"error": "bad key"}), 401
    data = request.get_json(force=True) or {}
    allow_confirm = bool(data.get("confirm")) and AUTO_CONFIRM and WA_TOKEN
    saved = confirmed = skipped = 0
    errors = []
    for row in data.get("orders", [])[:1000]:
        num = normalize_pk(row.get("phone"))
        ref = str(row.get("ref") or "")[:80]
        if not num or not ref:
            skipped += 1
            continue
        c = Contact.query.filter_by(wa_id=num).first()
        if not c:
            c = Contact(wa_id=num, profile_name=(row.get("customer") or "")[:200] or None)
            db.session.add(c)
            db.session.flush()
        elif not c.profile_name and row.get("customer"):
            c.profile_name = row["customer"][:200]
        o = ShopOrder.query.filter_by(ref=ref).first()
        if not o:
            o = ShopOrder(ref=ref)
            db.session.add(o)
        o.contact_id = c.id
        o.name = (row.get("name") or "")[:40]
        o.customer = (row.get("customer") or "")[:120]
        o.city = (row.get("city") or "")[:80]
        o.total = float(row.get("total") or 0)
        o.products = (row.get("products") or "")[:2000]
        o.status = (row.get("status") or "")[:60]
        o.cancelled = bool(row.get("cancelled"))
        if "stage" in row:
            o.stage = (row.get("stage") or "")[:30]
            o.tracking = (row.get("tracking") or "")[:40]
            o.courier = (row.get("courier") or "")[:40]
            o.attempt = (row.get("attempt") or "")[:80]
            o.is_return = bool(row.get("is_return"))
            o.status_at = utcnow()
        try:
            ca = datetime.fromisoformat(str(row.get("created_at")).replace("Z", "+00:00")) if row.get("created_at") else None
            o.created_at = ca.astimezone(timezone.utc).replace(tzinfo=None) if ca and ca.tzinfo else ca
        except ValueError:
            o.created_at = None
        saved += 1
        fresh = o.created_at and utcnow() - o.created_at < timedelta(hours=6)
        if allow_confirm and fresh and not o.cancelled and not o.confirm_sent_at and confirmed < 50:
            params = [first_name(o.customer), o.name or "-", f"{o.total:,.0f}"]
            preview = (f"Assalam o Alaikum {params[0]}! Women Comforts se order karne ka shukriya. "
                       f"Aap ka order {params[1]}, total Rs {params[2]}. Order confirm karne ke liye Yes dabayein. [Yes] [No]")
            o.confirm_sent_at = utcnow()
            try:
                send_template_to(c, CONFIRM_TEMPLATE, CONFIRM_LANG, params, preview)
                if not c.label:
                    c.label = "Pending"
                confirmed += 1
            except Exception as e:
                o.confirm_error = str(e)[:300]
                errors.append(f"{o.name}: {str(e)[:120]}")
        if saved % 200 == 0:
            db.session.commit()
    db.session.commit()
    return jsonify({"saved": saved, "confirmed": confirmed, "skipped": skipped, "errors": errors[:10]})


@app.route("/api/ext/alerts", methods=["POST"])
def api_ext_alerts():
    """ParcelPilot posts the day's parcel problems; they land in a 'Parcel Alerts' chat to copy into groups.
    A header message (Copy all, Excel) and one message per customer (own Copy). Nothing is sent on WhatsApp."""
    key = request.headers.get("X-Api-Key", "")
    if not INBOX_API_KEY or not hmac.compare_digest(key, INBOX_API_KEY):
        return jsonify({"error": "bad key"}), 401
    data = request.get_json(force=True) or {}
    header = (data.get("header") or data.get("text") or "").strip()
    items = data.get("items") or []
    if not header:
        return jsonify({"error": "empty"}), 400
    c = Contact.query.filter_by(wa_id=ALERTS_WA_ID).first()
    if not c:
        c = Contact(wa_id=ALERTS_WA_ID, custom_name="📦 Parcel Alerts", has_chat=True)
        db.session.add(c)
        db.session.flush()
    now_ = utcnow()
    all_copy = "\n\n".join([header] + [(it.get("text") or "").strip() for it in items if it.get("text")])
    db.session.add(Message(contact_id=c.id, direction="in", msg_type="alert", body=header[:60000], status="received",
                           created_at=now_, raw=json.dumps({"title": data.get("title"), "copy": all_copy,
                                                            "rows": data.get("rows") or []})[:2000000]))
    for n, it in enumerate(items[:150], 1):
        txt = (it.get("text") or "").strip()
        if txt:
            db.session.add(Message(contact_id=c.id, direction="in", msg_type="alert", body=txt[:8000], status="received",
                                   created_at=now_ + timedelta(milliseconds=n),
                                   raw=json.dumps({"copy": txt, "rows": it.get("rows") or []})))
    c.has_chat = True
    c.archived = False
    c.unread = (c.unread or 0) + 1
    c.last_message_at = now_
    c.last_preview = (data.get("title") or header.split("\n", 1)[0])[:300]
    db.session.commit()
    threading.Thread(target=send_push_all, args=("📦 Parcel Alerts", c.last_preview, f"/?c={c.id}"), daemon=True).start()
    return jsonify({"ok": True, "contact_id": c.id})


@app.route("/api/messages/<int:mid>", methods=["DELETE"])
@login_required
def delete_alert_message(mid):
    """Only Parcel Alerts messages can be removed (they are notes, never sent on WhatsApp)."""
    check_csrf()
    m = db.session.get(Message, mid) or abort(404)
    if m.msg_type != "alert":
        return jsonify({"error": "Sirf alert delete ho sakta hai"}), 400
    db.session.delete(m)
    db.session.commit()
    return jsonify({"ok": True})


ALERT_COLS = [("order", "Order"), ("courier", "Courier"), ("tracking", "Tracking"), ("customer", "Customer"),
              ("phone", "Phone"), ("address", "Address"), ("city", "City"), ("issue", "Masla"), ("days", "Din"),
              ("reminder", "Kitni dafa"), ("first_sent", "Pehli dafa"), ("order_age", "Order kitna purana (din)")]


@app.route("/alerts/<int:mid>.xlsx")
@login_required
def alert_excel(mid):
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    m = db.session.get(Message, mid) or abort(404)
    if m.msg_type != "alert":
        abort(404)
    info = _alert_info(m)
    rows = info.get("rows") or []
    wb = Workbook()
    ws = wb.active
    ws.title = "Parcel Alerts"
    ws.append([info.get("title") or "Parcel Alerts"])
    ws["A1"].font = Font(bold=True, size=13)
    ws.append([])
    ws.append([label for _, label in ALERT_COLS])
    for cell in ws[3]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="00A884")
    for r in rows:
        ws.append([r.get(k, "") for k, _ in ALERT_COLS])
    widths = {"A": 10, "B": 10, "C": 18, "D": 20, "E": 14, "F": 40, "G": 14, "H": 50, "I": 6, "J": 10, "K": 12, "L": 12}
    for col, w in widths.items():
        ws.column_dimensions[col].width = w
    for row in ws.iter_rows(min_row=4):
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
    ws.freeze_panes = "A4"
    buf = io.BytesIO()
    wb.save(buf)
    stamp = (m.created_at + timedelta(hours=5)).strftime("%Y-%m-%d") if m.created_at else "alerts"
    return Response(buf.getvalue(), mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="parcel-alerts-{stamp}.xlsx"'})


@app.route("/open")
@login_required
def open_chat():
    """Link from ParcelPilot: /open?phone=03xx&name=Ayesha&order=%231234 opens (or creates) the chat."""
    num = normalize_pk(request.args.get("phone"))
    if not num:
        flash("Is order par phone number theek nahi")
        return redirect(url_for("inbox"))
    c = get_or_create_contact(num)
    if not c.profile_name and request.args.get("name"):
        c.profile_name = request.args["name"][:200]
    db.session.commit()
    return redirect(url_for("inbox", c=c.id))


@app.route("/api/quick-replies")
@login_required
def api_quick_replies():
    return jsonify([{"title": q.title, "body": q.body} for q in QuickReply.query.order_by(QuickReply.title).all()])


@app.route("/media/<media_id>")
@login_required
def media_proxy(media_id):
    if not media_id.isdigit():
        abort(404)
    r = requests.get(f"{GRAPH}/{media_id}", headers=graph_headers(), timeout=20)
    if r.status_code >= 400:
        abort(404)
    info = r.json()
    f = requests.get(info["url"], headers=graph_headers(), timeout=60, stream=True)
    if f.status_code >= 400:
        abort(404)
    resp = Response(f.iter_content(65536), mimetype=info.get("mime_type", "application/octet-stream"))
    resp.headers["Cache-Control"] = "private, max-age=86400"
    m = Message.query.filter_by(media_id=media_id).first()
    if m and m.filename:
        resp.headers["Content-Disposition"] = f'inline; filename="{m.filename}"'
    return resp


DEFAULT_TEMPLATES = [
    {
        "name": "order_confirm",
        "language": "en",
        "category": "UTILITY",
        "components": [
            {"type": "BODY",
             "text": "Assalam o Alaikum {{1}}! Women Comforts se order karne ka shukriya. Aap ka order {{2}}, total Rs {{3}}. Order confirm karne ke liye Yes dabayein.",
             "example": {"body_text": [["Ayesha", "#1234", "2,350"]]}},
            {"type": "BUTTONS", "buttons": [{"type": "QUICK_REPLY", "text": "Yes"},
                                            {"type": "QUICK_REPLY", "text": "No"}]},
        ],
    },
    {
        "name": "customer_followup",
        "language": "en",
        "category": "UTILITY",
        "components": [
            {"type": "BODY",
             "text": "Assalam o Alaikum {{1}}, main Women Comforts se baat kar raha hoon. Aap ke order ya sawal ke baare mein rabta kar rahe hain. Jawab dene ke liye yahan message kar dein.",
             "example": {"body_text": [["Ayesha"]]}},
        ],
    },
    {
        "name": "simple_hello",
        "language": "en",
        "category": "MARKETING",
        "components": [
            {"type": "BODY",
             "text": "Assalam o Alaikum! Women Comforts ki taraf se aap se rabta kar rahe hain. Baat karne ke liye is message ka jawab de dein."},
        ],
    },
    {
        "name": "parcel_issue",
        "language": "en",
        "category": "UTILITY",
        "components": [
            {"type": "BODY",
             "text": ("Women Comforts parcel alert.\n"
                      "Masla: {{1}}\n"
                      "Order number: {{2}}\n"
                      "Tracking number: {{3}}\n"
                      "Customer: {{4}}, phone {{5}}\n"
                      "Address: {{6}}, {{7}}\n"
                      "Meharbani kar ke is parcel ko check karein, customer se rabta karein aur hamein update dein. Shukriya."),
             "example": {"body_text": [["Delivery attempt failed", "#1234", "21120001234567", "Ayesha Khan",
                                        "03001234567", "House 12, Street 4, Gulberg", "Lahore"]]}},
        ],
    },
]


def create_default_templates():
    """Submit the default templates to Meta once (skips names that already exist)."""
    if not (WA_TOKEN and WA_WABA_ID):
        print("[templates] token or WABA id missing", flush=True)
        return
    try:
        r = requests.get(f"{GRAPH}/{WA_WABA_ID}/message_templates", headers=graph_headers(),
                         params={"fields": "name,status", "limit": 200}, timeout=30)
        existing = {t["name"]: t.get("status") for t in r.json().get("data", [])}
    except Exception as e:
        print(f"[templates] list failed: {e}", flush=True)
        return
    for t in DEFAULT_TEMPLATES:
        if t["name"] in existing:
            print(f"[templates] {t['name']} already exists: {existing[t['name']]}", flush=True)
            continue
        try:
            r = requests.post(f"{GRAPH}/{WA_WABA_ID}/message_templates", headers=graph_headers(),
                              json=t, timeout=30)
            print(f"[templates] {t['name']} -> {r.status_code} {r.text[:400]}", flush=True)
        except Exception as e:
            print(f"[templates] {t['name']} failed: {e}", flush=True)


def subscribe_app_to_waba():
    """Make sure Meta sends this WhatsApp account's messages to our app (safe to repeat)."""
    if not (WA_TOKEN and WA_WABA_ID):
        return
    try:
        requests.post(f"{GRAPH}/{WA_WABA_ID}/subscribed_apps", headers=graph_headers(), timeout=20)
    except Exception:
        pass


def wa_connection_status():
    if not WA_TOKEN:
        return {"ok": False, "text": "WA_TOKEN set nahi"}
    try:
        r = requests.get(f"{GRAPH}/{WA_PHONE_NUMBER_ID}", headers=graph_headers(),
                         params={"fields": "display_phone_number,verified_name,quality_rating"}, timeout=15)
        d = r.json()
        if r.status_code >= 400:
            return {"ok": False, "text": d.get("error", {}).get("message", "error")[:200]}
        sub = requests.get(f"{GRAPH}/{WA_WABA_ID}/subscribed_apps", headers=graph_headers(), timeout=15).json()
        apps = [a.get("whatsapp_business_api_data", {}).get("name") for a in sub.get("data", [])]
        return {"ok": True, "text": f"{d.get('verified_name')} {d.get('display_phone_number')} "
                                    f"(quality {d.get('quality_rating')}). Subscribed apps: {', '.join(filter(None, apps)) or 'none'}"}
    except Exception as e:
        return {"ok": False, "text": str(e)[:200]}


init_db()
threading.Thread(target=subscribe_app_to_waba, daemon=True).start()
if os.environ.get("CREATE_TEMPLATES") == "1":
    threading.Thread(target=create_default_templates, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=True)
