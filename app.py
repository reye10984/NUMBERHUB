"""NumberHub: real 5SIM/SMSPool orders with Telegram linking and SMS forwarding."""
import hmac, json, os, re, secrets, sqlite3, time, urllib.request
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from datetime import datetime, timezone
from functools import wraps
from flask import (Flask, abort, current_app, flash, g, jsonify, redirect,
                   render_template, request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash
from db_backend import connect_database
from wallet import (
    ensure_wallet_schema, ensure_pending_payment_schema,
    create_pending_payment, complete_pending_payment,
)
from paystack import (
    initialize_transaction, verify_transaction, PaystackError,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL,
  password_hash TEXT NOT NULL, created_at TEXT NOT NULL,
  referral_code TEXT UNIQUE, referred_by INTEGER REFERENCES users(id),
  role TEXT NOT NULL DEFAULT 'CUSTOMER');
CREATE TABLE IF NOT EXISTS ledger(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
  amount_cents INTEGER NOT NULL, kind TEXT NOT NULL, note TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS numbers(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
  number TEXT UNIQUE NOT NULL, is_demo INTEGER NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, number_id INTEGER NOT NULL REFERENCES numbers(id),
  sender TEXT NOT NULL, body TEXT NOT NULL, is_demo INTEGER NOT NULL, provider_id TEXT, received_at TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS idx_msg_provider ON messages(provider_id) WHERE provider_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS five_sim_orders(
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id),
  provider_order_id TEXT NOT NULL UNIQUE,
  phone TEXT NOT NULL,
  country TEXT NOT NULL,
  product TEXT NOT NULL,
  status TEXT NOT NULL,
  sms_json TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  customer_charge_kobo INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS five_sim_purchase_attempts(
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
  token TEXT NOT NULL UNIQUE, country TEXT NOT NULL, product TEXT NOT NULL,
  charge_kobo INTEGER NOT NULL, status TEXT NOT NULL, provider_order_id TEXT,
  error TEXT, refund_applied INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS smspool_orders(
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id),
  provider_order_id TEXT NOT NULL UNIQUE,
  phone TEXT NOT NULL,
  country TEXT NOT NULL,
  service_id TEXT NOT NULL,
  service_name TEXT NOT NULL,
  pool_id TEXT NOT NULL,
  status TEXT NOT NULL,
  sms_json TEXT NOT NULL DEFAULT '[]',
  customer_charge_kobo INTEGER NOT NULL,
  refund_applied INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS smspool_purchase_attempts(
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id),
  token TEXT NOT NULL UNIQUE,
  country TEXT NOT NULL,
  service_id TEXT NOT NULL,
  pool_id TEXT NOT NULL,
  charge_kobo INTEGER NOT NULL,
  status TEXT NOT NULL,
  provider_order_id TEXT,
  error TEXT,
  refund_applied INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
"""
PROVIDER_VARS = ["FIVE_SIM_API_KEY", "SMSPOOL_API_KEY"]
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def customer_price_kobo(provider_price):
    """Convert 5SIM USD price to NGN kobo with a 30% markup and safe rounding."""
    try:
        price = Decimal(str(provider_price))
        rate = Decimal(os.environ.get("USD_TO_NGN_RATE", "1500"))
        markup = Decimal(os.environ.get("FIVE_SIM_MARKUP_PERCENT", "30"))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError("Invalid price configuration") from None
    if not price.is_finite() or price <= 0 or not rate.is_finite() or rate <= 0 or not markup.is_finite() or markup < 0:
        raise ValueError("Invalid price")
    return int((price * rate * (Decimal(1) + markup / Decimal(100)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def smspool_customer_price_kobo(provider_price):
    """Convert SMSPool's USD price to NGN kobo using its configured markup."""
    try:
        price = Decimal(str(provider_price))
        rate = Decimal(
            os.environ.get("SMSPOOL_USD_TO_NGN_RATE", "").strip()
            or os.environ.get("USD_TO_NGN_RATE", "1500")
        )
        markup = Decimal(os.environ.get("SMSPOOL_MARKUP_PERCENT", "30"))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError("Invalid SMSPool price configuration") from None
    if (
        not price.is_finite()
        or price <= 0
        or not rate.is_finite()
        or rate <= 0
        or not markup.is_finite()
        or markup < 0
    ):
        raise ValueError("Invalid SMSPool price")
    ngn_price = price * rate
    customer_price = ngn_price * (
        Decimal(1) + markup / Decimal(100)
    )
    charge = int(
        (customer_price * 100).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    )
    if charge <= 0 or charge > 2**63 - 1:
        raise ValueError("SMSPool price is outside the supported wallet range")
    return charge


def provider():
    """Report provider readiness without exposing credentials or implying an order exists."""
    configured = [
        name for name, variable in (
            ("5sim", "FIVE_SIM_API_KEY"),
            ("smspool", "SMSPOOL_API_KEY"),
        )
        if os.environ.get(variable, "").strip()
    ]
    missing = [key for key in PROVIDER_VARS if not os.environ.get(key, "").strip()]
    if not configured:
        return {
            "mode": "unconfigured",
            "missing": missing,
            "message": "No number provider is configured. Set FIVE_SIM_API_KEY or SMSPOOL_API_KEY in the hosting environment.",
        }
    mode = "5sim" if "5sim" in configured else "smspool"
    return {
        "mode": mode,
        "missing": missing,
        "message": "Configured number providers report availability and SMS per order.",
    }


def db():
    if "db" not in g:
        g.db = connect_database(
            current_app.config.get("DATABASE_URL"),
            current_app.config["DATABASE"],
        )
    return g.db


def balance(d, uid):
    return d.execute("SELECT COALESCE(SUM(amount_cents),0) FROM ledger WHERE user_id=?", (uid,)).fetchone()[0]


def lock_wallet_user(d, uid):
    """Serialize wallet spending across providers on PostgreSQL."""
    statement = "SELECT id FROM users WHERE id=?"
    if current_app.config.get("DATABASE_URL"):
        statement += " FOR UPDATE"
    user = d.execute(statement, (uid,)).fetchone()
    if user is None:
        raise ValueError("Wallet user does not exist.")


def create_app(config=None):
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
        DATABASE=os.environ.get("DATABASE_PATH", os.path.join(app.instance_path, "numberhub.db")),
        DATABASE_URL=os.environ.get("DATABASE_URL", "").strip(),
        NUMBER_PRICE_CENTS=int(os.environ.get("NUMBER_PRICE_CENTS", "100")),
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")
    if config:
        app.config.update(config)
        # Test configurations specifying DATABASE explicitly continue to use SQLite
        # unless they also explicitly provide DATABASE_URL.
        if "DATABASE" in config and "DATABASE_URL" not in config:
            app.config["DATABASE_URL"] = None

    database_url = app.config.get("DATABASE_URL")
    if not database_url:
        os.makedirs(
            os.path.dirname(os.path.abspath(app.config["DATABASE"])),
            exist_ok=True,
        )

    boot = connect_database(database_url, app.config["DATABASE"])
    try:
        boot.execute("PRAGMA foreign_keys=ON")
        boot.executescript(SCHEMA)

        # Add referral columns to existing databases without removing user data.
        if database_url:
            user_columns = {
                row[0]
                for row in boot.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = current_schema() "
                    "AND table_name = ?",
                    ("users",),
                )
            }
        else:
            user_columns = {
                row[1]
                for row in boot.execute("PRAGMA table_info(users)")
            }

        if "role" not in user_columns:
            boot.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'CUSTOMER'")
        boot.execute("UPDATE users SET role='ADMIN' WHERE lower(email)=?", ("kelvindaniel1022@gmail.com",))

        if "referral_code" not in user_columns:
            boot.execute("ALTER TABLE users ADD COLUMN referral_code TEXT")
        if "referred_by" not in user_columns:
            boot.execute(
                "ALTER TABLE users ADD COLUMN referred_by INTEGER REFERENCES users(id)"
            )

        # Give every existing account a unique referral code.
        existing_codes = {
            row[0]
            for row in boot.execute(
                "SELECT referral_code FROM users WHERE referral_code IS NOT NULL"
            )
        }
        for user_row in boot.execute(
            "SELECT id FROM users WHERE referral_code IS NULL"
        ).fetchall():
            while True:
                code = secrets.token_urlsafe(9)
                if code not in existing_codes:
                    break
            boot.execute(
                "UPDATE users SET referral_code=? WHERE id=?",
                (code, user_row[0]),
            )
            existing_codes.add(code)

        # Enforce uniqueness for referral codes on existing databases.
        boot.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_referral_code "
            "ON users(referral_code)"
        )

        if database_url:
            columns = {
                row[0]
                for row in boot.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = current_schema() "
                    "AND table_name = ?",
                    ("five_sim_orders",),
                )
            }
        else:
            columns = {
                row[1]
                for row in boot.execute(
                    "PRAGMA table_info(five_sim_orders)"
                )
            }
        if "customer_charge_kobo" not in columns:
            boot.execute("ALTER TABLE five_sim_orders ADD COLUMN customer_charge_kobo INTEGER NOT NULL DEFAULT 0")
        ensure_wallet_schema(boot)
        ensure_pending_payment_schema(boot)
        boot.commit()
    finally:
        boot.close()

    def csrf_token():
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(16)
        return session["csrf"]

    app.jinja_env.globals.update(csrf_token=csrf_token, provider=provider)
    app.jinja_env.filters["money"] = lambda c: "%.2f" % (c / 100)

    @app.teardown_appcontext
    def close(_):
        d = g.pop("db", None)
        if d is not None:
            d.close()

    @app.before_request
    def load_user():
        g.user = None
        if session.get("uid"):
            g.user = db().execute("SELECT id,email,role FROM users WHERE id=?", (session["uid"],)).fetchone()
        if request.method == "POST" and request.endpoint != "webhook_sms":
            if not hmac.compare_digest(session.get("csrf", "x"), request.form.get("csrf_token", "")):
                abort(400, "Invalid or missing form token. Reload the page and try again.")

    def login_required(f):
        @wraps(f)
        def w(*a, **k):
            if not g.user:
                return redirect(url_for("login"))
            return f(*a, **k)
        return w

    def admin_required(f):
        @wraps(f)
        def w(*a, **k):
            if not g.user:
                return redirect(url_for("login"))
            if g.user["role"] != "ADMIN":
                abort(403)
            return f(*a, **k)
        return w

    @app.get("/health")
    def health():
        database_backend = (
            "postgresql"
            if app.config.get("DATABASE_URL")
            else "sqlite"
        )
        db().execute("SELECT 1")
        return jsonify(
            status="ok",
            mode=provider()["mode"],
            database=database_backend,
            database_connected=True,
        )

    @app.get("/")
    def index():
        return redirect(url_for("dashboard" if g.user else "login"))

    @app.route("/register", methods=["GET", "POST"])
    def register():
        referral_code = (
            request.form.get("ref", "") if request.method == "POST"
            else request.args.get("ref", "")
        ).strip()

        if request.method == "POST":
            email = request.form.get("email", "").strip().lower()
            pw = request.form.get("password", "")
            if not EMAIL_RE.match(email):
                flash("Enter a valid email address.", "error")
            elif len(pw) < 8:
                flash("Password must be at least 8 characters.", "error")
            else:
                d = db()
                referrer = None
                if referral_code:
                    referrer_row = d.execute(
                        "SELECT id FROM users WHERE referral_code=?",
                        (referral_code,),
                    ).fetchone()
                    if referrer_row:
                        referrer = referrer_row["id"]

                # Generate a unique referral code for the new account.
                while True:
                    new_referral_code = secrets.token_urlsafe(9)
                    collision = d.execute(
                        "SELECT id FROM users WHERE referral_code=?",
                        (new_referral_code,),
                    ).fetchone()
                    if not collision:
                        break

                try:
                    d.execute(
                        """INSERT INTO users
                           (email, password_hash, created_at, referral_code, referred_by)
                           VALUES (?, ?, ?, ?, ?)""",
                        (
                            email,
                            generate_password_hash(pw),
                            now(),
                            new_referral_code,
                            referrer,
                        ),
                    )
                except sqlite3.IntegrityError:
                    flash("That email is already registered.", "error")
                else:
                    flash("Account created. Please log in.", "ok")
                    return redirect(url_for("login"))

        return render_template("register.html", ref=referral_code)

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            email = request.form.get("email", "").strip().lower()
            u = db().execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
            selected_role = request.form.get("account_type", "customer").strip().lower()
            actual_role = u["role"] if u else None
            role_matches = ((selected_role == "admin" and actual_role == "ADMIN") or (selected_role == "customer" and actual_role == "CUSTOMER"))
            if u and check_password_hash(u["password_hash"], request.form.get("password", "")) and role_matches:
                csrf = session.get("csrf")
                session.clear()
                if csrf:
                    session["csrf"] = csrf
                session["uid"] = u["id"]
                return redirect(url_for("admin_dashboard" if actual_role == "ADMIN" else "dashboard"))
            flash("Incorrect email, password, or account type.", "error")
        return render_template("login.html")

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.get("/dashboard")
    @login_required
    def dashboard():
        d = db()
        led = d.execute("SELECT * FROM ledger WHERE user_id=? ORDER BY id DESC LIMIT 20", (g.user["id"],)).fetchall()
        n = d.execute("SELECT COUNT(*) FROM numbers WHERE user_id=?", (g.user["id"],)).fetchone()[0]
        recent_orders = d.execute(
            """SELECT id, product, country, phone, status,
                      customer_charge_kobo, created_at
               FROM five_sim_orders
               WHERE user_id=?
               ORDER BY id DESC
               LIMIT 5""",
            (g.user["id"],),
        ).fetchall()

        referral_row = d.execute(
            "SELECT referral_code FROM users WHERE id=?",
            (g.user["id"],),
        ).fetchone()
        referral_code = referral_row["referral_code"] if referral_row else None

        # Repair an account with a missing code without changing its other data.
        if not referral_code:
            while True:
                referral_code = secrets.token_urlsafe(9)
                collision = d.execute(
                    "SELECT id FROM users WHERE referral_code=?",
                    (referral_code,),
                ).fetchone()
                if not collision:
                    break
            d.execute(
                "UPDATE users SET referral_code=? WHERE id=?",
                (referral_code, g.user["id"]),
            )

        referral_count = d.execute(
            "SELECT COUNT(*) FROM users WHERE referred_by=?",
            (g.user["id"],),
        ).fetchone()[0]

        base_url = (
            os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
            or "https://numberhub-ixo3.onrender.com"
        )
        referral_link = (
            f"{base_url}{url_for('register')}?ref={referral_code}"
        )

        return render_template(
            "dashboard.html",
            bal=balance(d, g.user["id"]),
            ledger=led,
            count=n,
            recent_orders=recent_orders,
            price=app.config["NUMBER_PRICE_CENTS"],
            referral_link=referral_link,
            referral_count=referral_count,
        )

    @app.get("/admin")
    @admin_required
    def admin_dashboard():
        d = db()
        stats = {
            "users": d.execute("SELECT COUNT(*) FROM users").fetchone()[0],
            "admins": d.execute("SELECT COUNT(*) FROM users WHERE role='ADMIN'").fetchone()[0],
            "wallet_total": d.execute("SELECT COALESCE(SUM(amount_cents),0) FROM ledger").fetchone()[0],
            "five_sim_orders": d.execute("SELECT COUNT(*) FROM five_sim_orders").fetchone()[0],
            "smspool_orders": d.execute("SELECT COUNT(*) FROM smspool_orders").fetchone()[0],
        }
        recent_users = d.execute("SELECT id,email,role,created_at FROM users ORDER BY id DESC LIMIT 10").fetchall()
        recent_transactions = d.execute(
            """SELECT l.id,l.amount_cents,l.kind,l.note,l.created_at,u.email
               FROM ledger l JOIN users u ON u.id=l.user_id ORDER BY l.id DESC LIMIT 10"""
        ).fetchall()
        return render_template("admin_dashboard.html", stats=stats,
            recent_users=recent_users, recent_transactions=recent_transactions)

    @app.get("/admin/users")
    @admin_required
    def admin_users():
        d = db()
        search = request.args.get("q", "").strip()
        rows = d.execute(
            """SELECT u.id, u.email, u.role, u.created_at,
                      COALESCE(SUM(l.amount_cents), 0) AS wallet_balance
               FROM users u
               LEFT JOIN ledger l ON l.user_id = u.id
               WHERE lower(u.email) LIKE lower(?)
               GROUP BY u.id, u.email, u.role, u.created_at
               ORDER BY u.id DESC
               LIMIT 100""",
            (f"%{search}%",),
        ).fetchall()
        return render_template("admin_users.html", users=rows, search=search)

    @app.get("/admin/users/<int:user_id>")
    @admin_required
    def admin_user_details(user_id):
        d = db()
        user = d.execute(
            "SELECT id, email, role, created_at FROM users WHERE id=?",
            (user_id,),
        ).fetchone()

        if not user:
            abort(404)

        ledger_rows = d.execute(
            """SELECT id, amount_cents, kind, note, created_at
               FROM ledger WHERE user_id=?
               ORDER BY id DESC LIMIT 100""",
            (user_id,),
        ).fetchall()

        five_sim_rows = d.execute(
            """SELECT id, provider_order_id, phone, country, product,
                      status, customer_charge_kobo, created_at, updated_at
               FROM five_sim_orders WHERE user_id=?
               ORDER BY id DESC LIMIT 100""",
            (user_id,),
        ).fetchall()

        smspool_rows = d.execute(
            """SELECT id, provider_order_id, phone, country, service_name,
                      pool_id, status, customer_charge_kobo, created_at,
                      updated_at
               FROM smspool_orders WHERE user_id=?
               ORDER BY id DESC LIMIT 100""",
            (user_id,),
        ).fetchall()

        return render_template(
            "admin_user_details.html",
            user=user,
            wallet_balance=balance(d, user_id),
            ledger=ledger_rows,
            five_sim_orders=five_sim_rows,
            smspool_orders=smspool_rows,
        )

    @app.get("/wallet")
    @login_required
    def wallet_page():
        d = db()
        uid = g.user["id"]
        rows = d.execute(
            "SELECT * FROM ledger WHERE user_id=? ORDER BY id DESC LIMIT 50",
            (uid,),
        ).fetchall()
        pending = d.execute(
            """SELECT reference, amount_kobo, status, created_at
               FROM wallet_pending_payments
               WHERE user_id=? ORDER BY id DESC LIMIT 10""",
            (uid,),
        ).fetchall()
        return render_template(
            "wallet.html", bal=balance(d, uid), ledger=rows, pending=pending
        )

    @app.post("/wallet/deposit")
    @login_required
    def wallet_deposit():
        from decimal import Decimal, InvalidOperation

        raw = request.form.get("amount", "").strip()
        try:
            value = Decimal(raw)
            if not value.is_finite() or value <= 0 or value * 100 != (value * 100).to_integral_value():
                raise ValueError
            amount_kobo = int(value * 100)
        except (InvalidOperation, ValueError):
            flash("Enter a valid deposit amount with at most two decimal places.", "error")
            return redirect(url_for("wallet_page"))

        minimum = int(os.environ.get("WALLET_MIN_DEPOSIT_KOBO", "10000"))
        maximum = int(os.environ.get("WALLET_MAX_DEPOSIT_KOBO", "50000000"))
        if minimum <= 0 or maximum < minimum or not minimum <= amount_kobo <= maximum:
            flash(
                f"Deposit must be between ₦{minimum / 100:.2f} and ₦{maximum / 100:.2f}.",
                "error",
            )
            return redirect(url_for("wallet_page"))

        from urllib.parse import urlparse

        base_url = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
        try:
            parsed_base_url = urlparse(base_url)
            base_port = parsed_base_url.port
        except ValueError:
            parsed_base_url = None
            base_port = None

        if (
            parsed_base_url is None
            or parsed_base_url.scheme != "https"
            or not parsed_base_url.hostname
            or parsed_base_url.username is not None
            or parsed_base_url.password is not None
            or base_port not in (None, 443)
            or parsed_base_url.path not in ("", "/")
            or parsed_base_url.query
            or parsed_base_url.fragment
            or any(char.isspace() for char in base_url)
        ):
            flash("Secure payment callback is not configured. Please try again later.", "error")
            return redirect(url_for("wallet_page"))

        reference = "nh_" + secrets.token_urlsafe(24).replace("-", "x").replace("_", "y")
        timestamp = now()
        currency = os.environ.get("PAYSTACK_CURRENCY", "NGN").strip().upper()

        try:
            create_pending_payment(
                db(), int(g.user["id"]), reference, amount_kobo, currency, timestamp
            )
            result = initialize_transaction(
                g.user["email"], amount_kobo, reference,
                base_url + url_for("paystack_callback"),
            )
            return redirect(result["authorization_url"])
        except (PaystackError, ValueError, sqlite3.Error):
            current_app.logger.exception("Paystack deposit initialization failed")
            flash("Could not start the payment. Your wallet has not been credited.", "error")
            return redirect(url_for("wallet_page"))

    @app.get("/payments/paystack/callback")
    def paystack_callback():
        reference = request.args.get("reference", "").strip()
        if not re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", reference):
            flash("Invalid payment reference.", "error")
            return redirect(url_for("login"))

        payment = db().execute(
            """SELECT p.user_id, p.amount_kobo, p.currency, p.status, u.email
               FROM wallet_pending_payments p
               JOIN users u ON u.id=p.user_id
               WHERE p.reference=?""",
            (reference,),
        ).fetchone()

        if payment is None:
            flash("Payment reference was not found.", "error")
            return redirect(url_for("login"))

        if payment["status"] == "credited":
            flash("This payment has already been credited.", "ok")
            if session.get("uid") == payment["user_id"]:
                return redirect(url_for("wallet_page"))
            return redirect(url_for("login"))

        try:
            verified = verify_transaction(
                reference,
                expected_amount_kobo=payment["amount_kobo"],
                expected_email=payment["email"],
            )
            if verified.get("currency") != payment["currency"]:
                raise PaystackError("Payment currency does not match the pending deposit.")

            credited = complete_pending_payment(
                db(), reference, payment["amount_kobo"],
                payment["currency"], now(),
            )
            if credited:
                flash("Payment verified and wallet credited successfully.", "ok")
            else:
                flash("Payment was already processed or could not be matched.", "error")
        except (PaystackError, ValueError, sqlite3.Error):
            current_app.logger.exception("Paystack callback verification failed")
            flash("Payment could not be verified. Your wallet has not been credited.", "error")

        if session.get("uid") == payment["user_id"]:
            return redirect(url_for("wallet_page"))
        return redirect(url_for("login"))

    @app.get("/request")
    @login_required
    def request_page():
        return redirect(url_for("five_sim_catalogue"))

    @app.post("/request")
    @login_required
    def request_number():
        return redirect(url_for("five_sim_catalogue"))

    @app.get("/history")
    @login_required
    def history():
        rows = db().execute("SELECT * FROM numbers WHERE user_id=? ORDER BY id DESC", (g.user["id"],)).fetchall()
        return render_template("history.html", rows=rows)

    def inbox_rows(uid):
        legacy_rows = db().execute(
            "SELECT m.id,m.sender,m.body,m.is_demo,m.received_at,n.number FROM messages m "
            "JOIN numbers n ON n.id=m.number_id WHERE n.user_id=? AND m.is_demo=0 ORDER BY m.id DESC LIMIT 100", (uid,)).fetchall()
        rows = [
            {key: row[key] for key in row.keys()}
            for row in legacy_rows
        ]
        smspool_orders = db().execute(
            """SELECT id,phone,service_name,sms_json,updated_at
               FROM smspool_orders WHERE user_id=? ORDER BY id DESC LIMIT 100""",
            (uid,),
        ).fetchall()
        for order in smspool_orders:
            try:
                messages = json.loads(order["sms_json"] or "[]")
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(messages, list):
                continue
            for index, message in enumerate(messages):
                if isinstance(message, dict):
                    body = message.get("full_sms") or message.get("sms") or ""
                else:
                    body = message
                if not isinstance(body, str) or not body.strip():
                    continue
                rows.append({
                    "id": f"smspool-{order['id']}-{index}",
                    "sender": order["service_name"],
                    "body": body,
                    "is_demo": 0,
                    "received_at": order["updated_at"],
                    "number": order["phone"],
                    "provider": "SMSPool",
                })
        return sorted(
            rows, key=lambda row: str(row.get("received_at", "")), reverse=True
        )[:100]

    @app.get("/inbox")
    @login_required
    def inbox():
        return render_template("inbox.html", msgs=inbox_rows(g.user["id"]))

    @app.get("/api/messages")
    @login_required
    def api_messages():
        return jsonify([dict(r) for r in inbox_rows(g.user["id"])])

    @app.get("/provider")
    @login_required
    def provider_page():
        p = provider()
        status = {k: bool(os.environ.get(k, "").strip()) for k in PROVIDER_VARS}  # presence only, never values
        return render_template("provider.html", p=p, status=status)

    @app.get("/catalogue")
    @login_required
    def five_sim_catalogue():
        import five_sim

        countries = {}
        services = {}
        error = ""
        selected_country = request.args.get("country", "nigeria").strip().lower()
        query = request.args.get("q", "").strip().lower()

        try:
            countries = five_sim.get_countries()
            if not isinstance(countries, dict):
                countries = {}
                error = "5SIM returned an unexpected country catalogue."

            if not error and selected_country not in countries:
                selected_country = "nigeria" if "nigeria" in countries else (
                    next(iter(countries), "")
                )

            if not error and selected_country:
                result = five_sim.get_products(selected_country, "any")
                if isinstance(result, dict):
                    services = {
                        name: details for name, details in result.items()
                        if isinstance(details, dict)
                        and (not query or query in str(name).lower())
                    }
                else:
                    error = "5SIM returned an unexpected services catalogue."

        except five_sim.FiveSimError as exc:
            error = str(exc)

        customer_prices = {}
        for name, details in services.items():
            try:
                customer_prices[name] = customer_price_kobo(details.get("Price"))
            except (ValueError, InvalidOperation):
                customer_prices[name] = None
        return render_template(
            "catalogue.html", countries=countries, services=services,
            selected_country=selected_country, query=query, error=error,
            customer_prices=customer_prices, purchase_token=secrets.token_urlsafe(24),
        )


    @app.post("/catalogue/buy")
    @login_required
    def five_sim_buy():
        """Charge the NumberHub wallet before calling 5SIM; never trust client prices."""
        import five_sim
        country = request.form.get("country", "").strip().lower()
        product = request.form.get("product", "").strip()
        token = request.form.get("purchase_token", "").strip()
        if not country or not product or not token or len(token) > 200:
            flash("Purchase form expired or invalid. Reload the catalogue.", "error")
            return redirect(url_for("five_sim_catalogue"))
        d = db(); uid = g.user["id"]
        prior = d.execute("SELECT status FROM five_sim_purchase_attempts WHERE token=? AND user_id=?", (token, uid)).fetchone()
        if prior:
            flash("This purchase submission was already processed. Check your orders and wallet history.", "error")
            return redirect(url_for("five_sim_orders"))
        try:
            products = five_sim.get_products(country, "any")
            details = products.get(product) if isinstance(products, dict) else None
            if not isinstance(details, dict) or str(details.get("Category", "")).lower() != "activation":
                flash("That service is not available for the selected country.", "error")
                return redirect(url_for("five_sim_catalogue") + "?country=" + country)
            try:
                qty = int(details.get("Qty", 0) or 0)
            except (TypeError, ValueError):
                qty = 0
            if qty <= 0:
                flash("5SIM reports no available numbers for that service.", "error")
                return redirect(url_for("five_sim_catalogue") + "?country=" + country)
            charge = customer_price_kobo(details.get("Price"))
            profile = five_sim.get_profile()
            provider_balance = Decimal(str(profile.get("balance", "0")))
            provider_price = Decimal(str(details.get("Price")))
            if not provider_balance.is_finite() or provider_balance < provider_price:
                flash("The 5SIM provider account does not have enough balance to fulfil this order.", "error")
                return redirect(url_for("five_sim_catalogue") + "?country=" + country)
        except (five_sim.FiveSimError, ValueError, InvalidOperation, TypeError, AttributeError) as exc:
            flash("Could not validate this purchase with 5SIM. No wallet funds were taken.", "error")
            return redirect(url_for("five_sim_catalogue") + "?country=" + country)

        # Reserve the customer's funds and idempotency token before the external call.
        try:
            d.execute("BEGIN IMMEDIATE")
            existing = d.execute("SELECT id FROM five_sim_purchase_attempts WHERE token=?", (token,)).fetchone()
            if existing:
                d.execute("ROLLBACK")
                flash("This purchase submission was already processed.", "error")
                return redirect(url_for("five_sim_orders"))
            lock_wallet_user(d, uid)
            current_balance = balance(d, uid)
            if current_balance < charge:
                d.execute("ROLLBACK")
                flash(f"Insufficient wallet balance. This order costs ₦{charge / 100:.2f}.", "error")
                return redirect(url_for("wallet_page"))
            stamp = now()
            d.execute("INSERT INTO five_sim_purchase_attempts(user_id,token,country,product,charge_kobo,status,created_at,updated_at) VALUES(?,?,?,?,?,'pending',?,?)", (uid, token, country, product, charge, stamp, stamp))
            d.execute("INSERT INTO ledger(user_id,amount_cents,kind,note,created_at) VALUES(?,?,?,?,?)", (uid, -charge, "number_purchase", f"5SIM {product} ({country}) purchase", stamp))
            d.execute("COMMIT")
        except sqlite3.IntegrityError:
            try:
                d.rollback()
            except sqlite3.Error:
                pass
            flash("This purchase submission was already processed.", "error")
            return redirect(url_for("five_sim_orders"))
        except Exception:
            try:
                d.rollback()
            except sqlite3.Error:
                pass
            current_app.logger.exception("Could not reserve wallet funds for purchase")
            flash("Could not reserve wallet funds. No provider order was submitted.", "error")
            return redirect(url_for("wallet_page"))

        try:
            result = five_sim.buy_activation(country, "any", product)
            if not isinstance(result, dict) or result.get("id") is None or not result.get("phone"):
                d.execute("UPDATE five_sim_purchase_attempts SET status='uncertain',error=?,updated_at=? WHERE token=?", ("Unclear provider response; manual reconciliation required", now(), token))
                flash("5SIM response is uncertain. Your order is flagged for reconciliation; do not submit it again.", "error")
                return redirect(url_for("five_sim_orders"))
            order_id = str(result["id"]); phone = str(result["phone"])
            d.execute("BEGIN IMMEDIATE")
            d.execute("INSERT INTO five_sim_orders(user_id,provider_order_id,phone,country,product,status,sms_json,created_at,updated_at,customer_charge_kobo) VALUES(?,?,?,?,?,?,?,?,?,?)", (uid, order_id, phone, country, product, str(result.get("status", "PENDING")), json.dumps(result.get("sms", []), ensure_ascii=False), now(), now(), charge))
            d.execute("UPDATE five_sim_purchase_attempts SET status='succeeded',provider_order_id=?,updated_at=? WHERE token=?", (order_id, now(), token))
            d.execute("COMMIT")
            flash(f"Number purchased successfully. Wallet charged ₦{charge / 100:.2f}.", "ok")
            return redirect(url_for("five_sim_orders"))
        except five_sim.FiveSimError as exc:
            # Only explicitly definitive provider rejections are refundable.
            if getattr(exc, "definitive", False):
                d.execute("BEGIN IMMEDIATE")
                attempt = d.execute("SELECT refund_applied FROM five_sim_purchase_attempts WHERE token=?", (token,)).fetchone()
                if attempt and not attempt["refund_applied"]:
                    stamp = now()
                    d.execute("INSERT INTO ledger(user_id,amount_cents,kind,note,created_at) VALUES(?,?,?,?,?)", (uid, charge, "purchase_refund", f"Refund for rejected 5SIM {product} order", stamp))
                    d.execute("UPDATE five_sim_purchase_attempts SET status='failed',error=?,refund_applied=1,updated_at=? WHERE token=?", (str(exc)[:300], stamp, token))
                d.execute("COMMIT")
                flash("5SIM rejected the order. Your wallet has been refunded.", "error")
            else:
                d.execute("UPDATE five_sim_purchase_attempts SET status='uncertain',error=?,updated_at=? WHERE token=?", (str(exc)[:300], now(), token))
                flash("5SIM could not confirm the result. The purchase is marked uncertain; funds are held to prevent a duplicate order.", "error")
            return redirect(url_for("five_sim_orders"))
        except Exception:
            current_app.logger.exception("5SIM purchase outcome needs reconciliation")
            try:
                d.rollback()
            except sqlite3.Error:
                pass
            d.execute("UPDATE five_sim_purchase_attempts SET status='uncertain',error=?,updated_at=? WHERE token=?", ("Unexpected response or local persistence failure; reconcile with 5SIM before refunding", now(), token))
            flash("The purchase outcome is uncertain. Do not retry; contact support to reconcile with 5SIM.", "error")
            return redirect(url_for("five_sim_orders"))

    @app.get("/5sim/orders")
    @login_required
    def five_sim_orders():
        rows = db().execute(
            "SELECT * FROM five_sim_orders WHERE user_id=? ORDER BY id DESC",
            (g.user["id"],),
        ).fetchall()
        return render_template("five_sim_orders.html", rows=rows)

    @app.post("/5sim/orders/<int:order_row_id>/refresh")
    @login_required
    def five_sim_refresh_order(order_row_id):
        """Refresh only an order belonging to the currently logged-in user."""
        import five_sim

        d = db()
        row = d.execute(
            "SELECT * FROM five_sim_orders WHERE id=? AND user_id=?",
            (order_row_id, g.user["id"]),
        ).fetchone()

        if not row:
            abort(404)

        try:
            result = five_sim.check_order(row["provider_order_id"])
            if not isinstance(result, dict):
                flash("5SIM returned an unexpected order status.", "error")
                return redirect(url_for("five_sim_orders"))

            status = str(result.get("status", row["status"]))
            phone = str(result.get("phone") or row["phone"])
            sms_items = result.get("sms", [])
            if not isinstance(sms_items, list):
                sms_items = []
            try:
                old_items = json.loads(row["sms_json"] or "[]")
            except (TypeError, json.JSONDecodeError):
                old_items = []
            if not isinstance(old_items, list):
                old_items = []
            old_keys = {json.dumps(item, sort_keys=True, ensure_ascii=False) for item in old_items}
            new_items = [item for item in sms_items
                         if json.dumps(item, sort_keys=True, ensure_ascii=False) not in old_keys]
            sms_json = json.dumps(sms_items, ensure_ascii=False)

            d.execute(
                """UPDATE five_sim_orders
                   SET status=?, phone=?, sms_json=?, updated_at=?
                   WHERE id=? AND user_id=?""",
                (status, phone, sms_json, now(), order_row_id, g.user["id"]),
            )
            flash("5SIM order status refreshed. Any SMS returned by 5SIM is available in your order.", "ok")

        except five_sim.FiveSimError as exc:
            flash("Could not refresh 5SIM order: " + str(exc), "error")

        return redirect(url_for("five_sim_orders"))

    @app.get("/smspool/catalogue")
    @login_required
    def smspool_catalogue():
        import smspool

        countries = []
        offers = []
        error = ""
        query = request.args.get("q", "").strip().lower()[:80]
        selected_country = request.args.get("country", "1").strip()

        try:
            result = smspool.get_countries()
            if not isinstance(result, list):
                error = "SMSPool returned an unexpected country catalogue."
            else:
                countries = [
                    item for item in result
                    if isinstance(item, dict)
                    and item.get("ID") is not None
                    and item.get("name")
                ]
                country_ids = {str(item["ID"]) for item in countries}
                if selected_country not in country_ids:
                    selected_country = str(countries[0]["ID"]) if countries else ""

            if not error and selected_country:
                pricing = smspool.get_pricing(selected_country)
                if not isinstance(pricing, list):
                    error = "SMSPool returned an unexpected pricing catalogue."
                else:
                    for item in pricing:
                        if not isinstance(item, dict):
                            continue
                        service_id = str(item.get("service", ""))
                        service_name = str(item.get("service_name", "")).strip()
                        pool_id = str(item.get("pool", "0"))
                        if (
                            not service_id.isdigit()
                            or not service_name
                            or not pool_id.isdigit()
                            or (query and query not in service_name.lower())
                        ):
                            continue
                        try:
                            charge = smspool_customer_price_kobo(item.get("price"))
                        except (ValueError, InvalidOperation):
                            continue
                        offers.append({
                            "service_id": service_id,
                            "service_name": service_name,
                            "pool_id": pool_id,
                            "price_usd": str(item["price"]),
                            "charge_kobo": charge,
                        })
                    offers.sort(
                        key=lambda item: (
                            item["service_name"].lower(),
                            Decimal(item["price_usd"]),
                            int(item["pool_id"]),
                        )
                    )
        except smspool.SMSPoolError as exc:
            error = str(exc)

        return render_template(
            "smspool_catalogue.html",
            countries=countries,
            offers=offers,
            selected_country=selected_country,
            query=query,
            error=error,
            purchase_token=secrets.token_urlsafe(24),
            configured=smspool.configured(),
        )

    @app.post("/smspool/catalogue/buy")
    @login_required
    def smspool_buy():
        """Charge the wallet before requesting one idempotent SMSPool order."""
        import smspool

        country = request.form.get("country", "").strip()
        service_id = request.form.get("service_id", "").strip()
        pool_id = request.form.get("pool_id", "").strip()
        token = request.form.get("purchase_token", "").strip()
        expected_charge = request.form.get("expected_charge_kobo", "").strip()
        if (
            not country.isdigit()
            or not service_id.isdigit()
            or not pool_id.isdigit()
            or not token
            or len(token) > 128
            or not expected_charge.isdigit()
        ):
            flash("Purchase form expired or invalid. Reload the SMSPool catalogue.", "error")
            return redirect(url_for("smspool_catalogue"))
        if not smspool.configured():
            flash("SMSPool is not configured. No wallet funds were taken.", "error")
            return redirect(url_for("smspool_catalogue"))

        d = db()
        uid = g.user["id"]
        prior = d.execute(
            "SELECT status FROM smspool_purchase_attempts WHERE token=? AND user_id=?",
            (token, uid),
        ).fetchone()
        if prior:
            flash(
                "This purchase submission was already processed. Check your SMSPool orders and wallet history.",
                "error",
            )
            return redirect(url_for("smspool_orders"))

        try:
            pricing = smspool.get_pricing(country, service_id, pool_id)
            if not isinstance(pricing, list):
                raise ValueError("Unexpected SMSPool pricing response.")
            matching = [
                item for item in pricing
                if isinstance(item, dict)
                and str(item.get("country", country)) == country
                and str(item.get("service", "")) == service_id
                and str(item.get("pool", "0")) == pool_id
            ]
            if not matching:
                flash("That SMSPool offer is no longer available. No wallet funds were taken.", "error")
                return redirect(url_for("smspool_catalogue") + "?country=" + country)
            offer = min(matching, key=lambda item: Decimal(str(item.get("price"))))
            provider_price = Decimal(str(offer.get("price")))
            charge = smspool_customer_price_kobo(provider_price)
            service_name = str(offer.get("service_name") or service_id)[:150]
            country_name = str(offer.get("country_name") or country)[:100]
            if charge != int(expected_charge):
                flash(
                    "SMSPool's live price changed. Review the updated catalogue price before purchasing.",
                    "error",
                )
                return redirect(url_for("smspool_catalogue") + "?country=" + country)
        except smspool.SMSPoolError:
            flash("Could not refresh the SMSPool price. No wallet funds were taken.", "error")
            return redirect(url_for("smspool_catalogue") + "?country=" + country)
        except (ValueError, InvalidOperation, TypeError):
            current_app.logger.exception("SMSPool returned invalid live pricing")
            flash("SMSPool returned invalid pricing. No wallet funds were taken.", "error")
            return redirect(url_for("smspool_catalogue") + "?country=" + country)

        try:
            d.execute("BEGIN IMMEDIATE")
            existing = d.execute(
                "SELECT id FROM smspool_purchase_attempts WHERE token=?",
                (token,),
            ).fetchone()
            if existing:
                d.execute("ROLLBACK")
                flash("This purchase submission was already processed.", "error")
                return redirect(url_for("smspool_orders"))
            lock_wallet_user(d, uid)
            current_balance = balance(d, uid)
            if current_balance < charge:
                d.execute("ROLLBACK")
                flash(
                    f"Insufficient wallet balance. This order costs ₦{charge / 100:.2f}.",
                    "error",
                )
                return redirect(url_for("wallet_page"))
            stamp = now()
            d.execute(
                """INSERT INTO smspool_purchase_attempts
                   (user_id,token,country,service_id,pool_id,charge_kobo,status,
                    created_at,updated_at)
                   VALUES(?,?,?,?,?,?,'pending',?,?)""",
                (uid, token, country, service_id, pool_id, charge, stamp, stamp),
            )
            d.execute(
                """INSERT INTO ledger(user_id,amount_cents,kind,note,created_at)
                   VALUES(?,?,?,?,?)""",
                (
                    uid,
                    -charge,
                    "number_purchase",
                    f"SMSPool {service_name} ({country}) purchase",
                    stamp,
                ),
            )
            d.execute("COMMIT")
        except sqlite3.IntegrityError:
            try:
                d.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            flash("This purchase submission was already processed.", "error")
            return redirect(url_for("smspool_orders"))
        except Exception:
            try:
                d.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            current_app.logger.exception("Could not reserve wallet funds for SMSPool purchase")
            flash("Could not reserve wallet funds. No provider order was submitted.", "error")
            return redirect(url_for("wallet_page"))

        provider_order_id = None
        try:
            result = smspool.buy_sms(
                country, service_id, pool_id, provider_price, token
            )
            if not isinstance(result, dict):
                raise smspool.SMSPoolError("Unexpected SMSPool purchase response.")
            raw_orders = result.get("orders")
            if raw_orders is None and result.get("order_id"):
                raw_orders = [result]
            if not isinstance(raw_orders, list):
                raw_orders = []
            if result.get("success") in (0, "0", False) and not raw_orders:
                raise smspool.SMSPoolError(
                    "SMSPool rejected the order.", definitive=True
                )
            if len(raw_orders) != 1 or not isinstance(raw_orders[0], dict):
                d.execute(
                    """UPDATE smspool_purchase_attempts
                       SET status='uncertain',error=?,updated_at=? WHERE token=?""",
                    (
                        "Unexpected SMSPool order response; manual reconciliation required",
                        now(),
                        token,
                    ),
                )
                flash(
                    "SMSPool returned an unclear order result. Funds are held for reconciliation; do not retry.",
                    "error",
                )
                return redirect(url_for("smspool_orders"))

            order = raw_orders[0]
            provider_order_id = str(order.get("order_id") or "")
            if not provider_order_id or not re.fullmatch(
                r"[A-Za-z0-9_-]{1,128}", provider_order_id
            ):
                d.execute(
                    """UPDATE smspool_purchase_attempts
                       SET status='uncertain',error=?,updated_at=? WHERE token=?""",
                    (
                        "SMSPool did not return a usable order ID; manual reconciliation required",
                        now(),
                        token,
                    ),
                )
                flash(
                    "SMSPool did not confirm an order ID. Funds are held for reconciliation; do not retry.",
                    "error",
                )
                return redirect(url_for("smspool_orders"))

            phone = str(order.get("phonenumber") or order.get("number") or "")
            calling_code = str(order.get("cc") or "")
            if phone and not phone.startswith("+") and calling_code:
                phone = "+" + calling_code + phone
            success = result.get("success") in (1, "1", True)
            order_status = (
                str(order.get("status") or "Pending")
                if success else "Uncertain"
            )
            stamp = now()
            d.execute("BEGIN IMMEDIATE")
            d.execute(
                """INSERT INTO smspool_orders
                   (user_id,provider_order_id,phone,country,service_id,service_name,
                    pool_id,status,sms_json,customer_charge_kobo,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,'[]',?,?,?)""",
                (
                    uid,
                    provider_order_id,
                    phone,
                    country_name,
                    service_id,
                    service_name,
                    pool_id,
                    order_status,
                    charge,
                    stamp,
                    stamp,
                ),
            )
            d.execute(
                """UPDATE smspool_purchase_attempts
                   SET status=?,provider_order_id=?,updated_at=? WHERE token=?""",
                (
                    "succeeded" if success else "uncertain",
                    provider_order_id,
                    stamp,
                    token,
                ),
            )
            d.execute("COMMIT")
            if success:
                flash(
                    f"SMSPool number ordered successfully. Wallet charged ₦{charge / 100:.2f}.",
                    "ok",
                )
            else:
                flash(
                    "SMSPool returned an order with an unclear status. Refresh it before contacting support.",
                    "error",
                )
            return redirect(url_for("smspool_orders"))
        except smspool.SMSPoolError as exc:
            if getattr(exc, "definitive", False):
                try:
                    d.execute("BEGIN IMMEDIATE")
                    attempt = d.execute(
                        "SELECT refund_applied FROM smspool_purchase_attempts WHERE token=?",
                        (token,),
                    ).fetchone()
                    if attempt and not attempt["refund_applied"]:
                        stamp = now()
                        d.execute(
                            """INSERT INTO ledger
                               (user_id,amount_cents,kind,note,created_at)
                               VALUES(?,?,?,?,?)""",
                            (
                                uid,
                                charge,
                                "purchase_refund",
                                f"Refund for rejected SMSPool {service_name} order",
                                stamp,
                            ),
                        )
                        d.execute(
                            """UPDATE smspool_purchase_attempts
                               SET status='failed',error=?,refund_applied=1,updated_at=?
                               WHERE token=?""",
                            (str(exc)[:300], stamp, token),
                        )
                    d.execute("COMMIT")
                    flash("SMSPool rejected the order. Your wallet has been refunded.", "error")
                except Exception:
                    try:
                        d.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    current_app.logger.exception("Could not refund rejected SMSPool purchase")
                    flash(
                        "SMSPool rejected the order, but the wallet refund needs support review.",
                        "error",
                    )
            else:
                d.execute(
                    """UPDATE smspool_purchase_attempts
                       SET status='uncertain',error=?,updated_at=? WHERE token=?""",
                    (str(exc)[:300], now(), token),
                )
                flash(
                    "SMSPool could not confirm the result. Funds are held to prevent a duplicate order.",
                    "error",
                )
            return redirect(url_for("smspool_orders"))
        except Exception:
            current_app.logger.exception("SMSPool purchase outcome needs reconciliation")
            try:
                d.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            d.execute(
                """UPDATE smspool_purchase_attempts
                   SET status='uncertain',provider_order_id=COALESCE(?,provider_order_id),
                       error=?,updated_at=? WHERE token=?""",
                (
                    provider_order_id,
                    "Unexpected response or local persistence failure; reconcile with SMSPool before refunding",
                    now(),
                    token,
                ),
            )
            flash(
                "The SMSPool purchase outcome is uncertain. Do not retry; contact support to reconcile.",
                "error",
            )
            return redirect(url_for("smspool_orders"))

    @app.get("/smspool/orders")
    @login_required
    def smspool_orders():
        d = db()
        rows = d.execute(
            "SELECT * FROM smspool_orders WHERE user_id=? ORDER BY id DESC",
            (g.user["id"],),
        ).fetchall()
        attempts = d.execute(
            """SELECT service_id,pool_id,charge_kobo,status,provider_order_id,
                      error,created_at,updated_at
               FROM smspool_purchase_attempts
               WHERE user_id=? AND status IN ('pending','uncertain')
                 AND NOT EXISTS (
                     SELECT 1 FROM smspool_orders o
                     WHERE o.provider_order_id=smspool_purchase_attempts.provider_order_id
                 )
               ORDER BY id DESC LIMIT 50""",
            (g.user["id"],),
        ).fetchall()
        view_rows = []
        for row in rows:
            item = {key: row[key] for key in row.keys()}
            try:
                messages = json.loads(item["sms_json"] or "[]")
            except (TypeError, json.JSONDecodeError):
                messages = []
            item["sms_messages"] = messages if isinstance(messages, list) else []
            view_rows.append(item)
        return render_template(
            "smspool_orders.html", rows=view_rows, attempts=attempts
        )

    @app.post("/smspool/orders/<int:order_row_id>/refresh")
    @login_required
    def smspool_refresh_order(order_row_id):
        """Refresh status and SMS only for an order owned by the current user."""
        import smspool

        d = db()
        row = d.execute(
            "SELECT * FROM smspool_orders WHERE id=? AND user_id=?",
            (order_row_id, g.user["id"]),
        ).fetchone()
        if not row:
            abort(404)

        try:
            result = smspool.check_sms(row["provider_order_id"])
            if not isinstance(result, dict) or result.get("success") in (0, "0", False):
                flash("SMSPool returned an unexpected order status.", "error")
                return redirect(url_for("smspool_orders"))

            raw_status = result.get("status", row["status"])
            status = {
                "1": "Pending",
                "3": "Received",
                "6": "Refunded",
            }.get(str(raw_status), str(raw_status))
            sms = result.get("full_sms") or result.get("sms")
            if sms is not None and str(sms).strip():
                messages = [{
                    "sms": str(result.get("sms") or ""),
                    "full_sms": str(result.get("full_sms") or result.get("sms")),
                }]
                sms_json = json.dumps(messages, ensure_ascii=False)
            else:
                sms_json = row["sms_json"] or "[]"

            if str(raw_status) == "6":
                d.execute("BEGIN IMMEDIATE")
                current = d.execute(
                    """SELECT customer_charge_kobo,refund_applied
                       FROM smspool_orders WHERE id=? AND user_id=?""",
                    (order_row_id, g.user["id"]),
                ).fetchone()
                credited = False
                if current and not current["refund_applied"]:
                    stamp = now()
                    d.execute(
                        """INSERT INTO ledger
                           (user_id,amount_cents,kind,note,created_at)
                           VALUES(?,?,?,?,?)""",
                        (
                            g.user["id"],
                            current["customer_charge_kobo"],
                            "purchase_refund",
                            f"Refund for SMSPool order {row['provider_order_id']}",
                            stamp,
                        ),
                    )
                    credited = True
                    d.execute(
                        """UPDATE smspool_orders
                           SET status=?,sms_json=?,refund_applied=1,updated_at=?
                           WHERE id=? AND user_id=?""",
                        (status, sms_json, stamp, order_row_id, g.user["id"]),
                    )
                    d.execute(
                        """UPDATE smspool_purchase_attempts
                           SET status='refunded',refund_applied=1,updated_at=?
                           WHERE user_id=? AND provider_order_id=?""",
                        (stamp, g.user["id"], row["provider_order_id"]),
                    )
                elif current:
                    d.execute(
                        """UPDATE smspool_orders
                           SET status=?,sms_json=?,updated_at=?
                           WHERE id=? AND user_id=?""",
                        (status, sms_json, now(), order_row_id, g.user["id"]),
                    )
                d.execute("COMMIT")
                if credited:
                    flash("SMSPool refunded this order. Your wallet has been credited.", "ok")
                else:
                    flash("SMSPool order status refreshed; its refund was already applied.", "ok")
            else:
                d.execute("BEGIN IMMEDIATE")
                current = d.execute(
                    """SELECT status FROM smspool_orders
                       WHERE id=? AND user_id=?""",
                    (order_row_id, g.user["id"]),
                ).fetchone()
                final_statuses = {"Received", "Cancelled", "Refunded"}
                if current:
                    if current["status"] in final_statuses:
                        status = current["status"]
                    d.execute(
                        """UPDATE smspool_orders
                           SET status=?,sms_json=?,updated_at=?
                           WHERE id=? AND user_id=?""",
                        (status, sms_json, now(), order_row_id, g.user["id"]),
                    )
                d.execute("COMMIT")
                flash("SMSPool order status refreshed.", "ok")

        except smspool.SMSPoolError as exc:
            flash("Could not refresh SMSPool order: " + str(exc), "error")
        except Exception:
            try:
                d.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            current_app.logger.exception("Could not save refreshed SMSPool order")
            flash("Could not save the SMSPool order update. Please try again.", "error")
        return redirect(url_for("smspool_orders"))

    @app.post("/smspool/orders/<int:order_row_id>/cancel")
    @login_required
    def smspool_cancel_order(order_row_id):
        """Cancel a pending SMSPool order and refund the wallet once confirmed."""
        import smspool

        d = db()
        row = d.execute(
            """SELECT * FROM smspool_orders
               WHERE id=? AND user_id=?""",
            (order_row_id, g.user["id"]),
        ).fetchone()
        if not row:
            abort(404)
        if row["status"] not in ("Pending", "1") or row["refund_applied"]:
            flash("Only pending SMSPool orders can be cancelled.", "error")
            return redirect(url_for("smspool_orders"))

        try:
            result = smspool.cancel_sms(row["provider_order_id"])
        except smspool.SMSPoolError as exc:
            flash("Could not confirm SMSPool cancellation: " + str(exc), "error")
            return redirect(url_for("smspool_orders"))

        if not isinstance(result, dict) or result.get("success") not in (1, "1", True):
            flash(
                "SMSPool did not confirm cancellation. Your wallet charge remains unchanged.",
                "error",
            )
            return redirect(url_for("smspool_orders"))

        try:
            d.execute("BEGIN IMMEDIATE")
            current = d.execute(
                """SELECT customer_charge_kobo,status,refund_applied
                   FROM smspool_orders WHERE id=? AND user_id=?""",
                (order_row_id, g.user["id"]),
            ).fetchone()
            credited = False
            if (
                current
                and current["status"] not in ("Received", "Cancelled", "Refunded")
                and not current["refund_applied"]
            ):
                stamp = now()
                d.execute(
                    """INSERT INTO ledger
                       (user_id,amount_cents,kind,note,created_at)
                       VALUES(?,?,?,?,?)""",
                    (
                        g.user["id"],
                        current["customer_charge_kobo"],
                        "purchase_refund",
                        f"Refund for cancelled SMSPool order {row['provider_order_id']}",
                        stamp,
                    ),
                )
                d.execute(
                    """UPDATE smspool_orders
                       SET status='Cancelled',refund_applied=1,updated_at=?
                       WHERE id=? AND user_id=?""",
                    (stamp, order_row_id, g.user["id"]),
                )
                d.execute(
                    """UPDATE smspool_purchase_attempts
                       SET status='refunded',refund_applied=1,updated_at=?
                       WHERE user_id=? AND provider_order_id=?""",
                    (stamp, g.user["id"], row["provider_order_id"]),
                )
                credited = True
            d.execute("COMMIT")
            if credited:
                flash("SMSPool cancelled the order. Your wallet has been refunded.", "ok")
            else:
                flash("SMSPool cancellation was confirmed; no additional refund was needed.", "ok")
        except Exception:
            try:
                d.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            current_app.logger.exception("Could not persist SMSPool cancellation")
            flash(
                "SMSPool confirmed cancellation, but the wallet refund needs support review.",
                "error",
            )
        return redirect(url_for("smspool_orders"))

    return app


app = create_app()

if __name__ == "__main__":
    app.run(debug=False, host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
