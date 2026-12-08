import hashlib
import os
import psycopg
from fastapi import Request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
import bcrypt

DATABASE_URL = os.getenv("DATABASE_URL")
SESSION_SECRET = os.getenv("SESSION_SECRET") or hashlib.sha256(
    (os.getenv("DATABASE_URL") or "land-watcher-dev-secret").encode("utf-8")
).hexdigest()
ADMIN_EMAIL = (os.getenv("ADMIN_EMAIL") or "").strip().lower()
SESSION_COOKIE_NAME = "lw_session"
SESSION_MAX_AGE = 60 * 60 * 24 * 30  # 30 days

_serializer = URLSafeTimedSerializer(SESSION_SECRET, salt="lw-session-v1")


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    if not password or not password_hash:
        return False
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except ValueError:
        return False


def create_session_token(user_id: int) -> str:
    return _serializer.dumps({"uid": int(user_id)})


def parse_session_token(token: str | None) -> int | None:
    if not token:
        return None
    try:
        data = _serializer.loads(token, max_age=SESSION_MAX_AGE)
        uid = data.get("uid")
        return int(uid) if uid is not None else None
    except (BadSignature, SignatureExpired, ValueError, TypeError):
        return None


def ensure_saas_schema(cur) -> None:
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            id SERIAL PRIMARY KEY,
            email TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            plan TEXT NOT NULL DEFAULT 'free',
            is_admin BOOLEAN NOT NULL DEFAULT FALSE,
            stripe_customer_id TEXT,
            stripe_subscription_id TEXT,
            subscription_status TEXT,
            current_period_end TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS user_saved_parcels (
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            listing_id INTEGER NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
            notes TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (user_id, listing_id)
        );
        CREATE TABLE IF NOT EXISTS stripe_events (
            event_id TEXT PRIMARY KEY,
            event_type TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        ALTER TABLE alert_rules
            ADD COLUMN IF NOT EXISTS user_id INTEGER REFERENCES users(id) ON DELETE CASCADE;
        DO $$
        BEGIN
            IF to_regclass('public.push_subscriptions') IS NOT NULL THEN
                ALTER TABLE push_subscriptions
                    ADD COLUMN IF NOT EXISTS user_id INTEGER REFERENCES users(id) ON DELETE CASCADE;
            END IF;
        END
        $$;
        """
    )


def assign_orphan_records_to_user(cur, user_id: int) -> None:
    cur.execute("UPDATE alert_rules SET user_id = %s WHERE user_id IS NULL;", (user_id,))
    cur.execute(
        """
        DO $$
        BEGIN
            IF to_regclass('public.push_subscriptions') IS NOT NULL THEN
                UPDATE push_subscriptions SET user_id = %s WHERE user_id IS NULL;
            END IF;
        END
        $$;
        """,
        (user_id,),
    )
    cur.execute(
        """
        INSERT INTO user_saved_parcels (user_id, listing_id, notes)
        SELECT %s, id, COALESCE(notes, '')
        FROM listings
        WHERE is_saved = TRUE
        ON CONFLICT (user_id, listing_id) DO NOTHING;
        """,
        (user_id,),
    )


def get_user_by_id(cur, user_id: int) -> dict | None:
    cur.execute(
        """
        SELECT
            id, email, plan, is_admin,
            stripe_customer_id, stripe_subscription_id, subscription_status, current_period_end
        FROM users
        WHERE id = %s;
        """,
        (user_id,),
    )
    row = cur.fetchone()
    if not row:
        return None
    user = {
        "id": row[0],
        "email": row[1],
        "plan": row[2] or "free",
        "is_admin": bool(row[3]),
        "stripe_customer_id": row[4],
        "stripe_subscription_id": row[5],
        "subscription_status": row[6],
        "current_period_end": row[7],
    }
    if ADMIN_EMAIL and user["email"].lower() == ADMIN_EMAIL and (not user["is_admin"] or user["plan"] != "pro"):
        cur.execute(
            "UPDATE users SET is_admin = TRUE, plan = 'pro' WHERE id = %s;",
            (user["id"],),
        )
        user["is_admin"] = True
        user["plan"] = "pro"
    return user


def get_current_user(request: Request, cur=None) -> dict | None:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    uid = parse_session_token(token)
    if uid is None:
        return None
    if cur is not None:
        ensure_saas_schema(cur)
        return get_user_by_id(cur, uid)
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as c:
            ensure_saas_schema(c)
            user = get_user_by_id(c, uid)
        conn.commit()
    return user


def user_is_pro(user: dict | None) -> bool:
    if not user:
        return False
    return bool(user.get("is_admin")) or (user.get("plan") == "pro")
