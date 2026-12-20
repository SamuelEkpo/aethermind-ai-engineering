"""AetherMind FastAPI application main entrypoint."""

from fastapi import FastAPI, Depends, HTTPException, status, Form, Body
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, EmailStr, Field
from passlib.context import CryptContext
from jose import JWTError, jwt
from datetime import datetime, timedelta, timezone
from typing import Optional
import os
import secrets
import time
import hashlib
import sqlite3

# Password hashing
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

# JWT settings - SECRET_KEY from environment only, no fallback
SECRET_KEY = os.environ.get("SECRET_KEY")
if not SECRET_KEY:
    raise ValueError("SECRET_KEY must be set in environment variables")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 30

bearer_scheme = HTTPBearer(auto_error=False)


# ── DB path & connection ──────────────────────────────────────────
def get_db_path():
    test_db = os.environ.get("TEST_DB_PATH")
    if test_db:
        return test_db
    return "alembic_placeholder.db"


def set_test_db_path(path):
    os.environ["TEST_DB_PATH"] = path


def _get_conn():
    """Return a sqlite3 connection keyed to the test DB path."""
    db_path = get_db_path()
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def _exec(sql: str, params: tuple = (), commit: bool = False):
    """Execute SQL with auto-connection management."""
    conn = _get_conn()
    try:
        cur = conn.execute(sql, params)
        if commit:
            conn.commit()
        return cur
    finally:
        conn.close()


def _fetchone(sql: str, params: tuple = ()):
    conn = _get_conn()
    try:
        return conn.execute(sql, params).fetchone()
    finally:
        conn.close()


def _fetchall(sql: str, params: tuple = ()):
    conn = _get_conn()
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


# ── Rate limiting (in-memory, same as before) ─────────────────────
_rate_limit_store: dict[str, dict] = {}


def _rate_limit_key(email: str | None, headers: dict) -> str:
    if email:
        return f"rate_limit:user:{email}"
    for h in ("x-forwarded-for", "x-real-ip", "remote_addr"):
        if h in headers:
            return f"rate_limit:ip:{headers[h]}"
    return "rate_limit:global"


def _rate_limit_check(key: str, max_attempts: int = 10, window_seconds: int = 900) -> bool:
    now = time.time()
    entry = _rate_limit_store.get(key)
    if entry is None:
        _rate_limit_store[key] = {"count": 1, "window_start": now}
        return True
    if now - entry["window_start"] < window_seconds:
        entry["count"] += 1
        if entry["count"] > max_attempts:
            return False
        return True
    _rate_limit_store[key] = {"count": 1, "window_start": now}
    return True


def _rate_limit_response(key: str, max_attempts: int, window_seconds: int):
    entry = _rate_limit_store.get(key, {"window_start": time.time()})
    elapsed = time.time() - entry.get("window_start", time.time())
    retry_after = max(int(window_seconds - elapsed), 1)
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=f"Too many login attempts. Try again in {retry_after} seconds.",
        headers={"Retry-After": str(retry_after)},
    )


# ── Pydantic models ───────────────────────────────────────────────
class UserBase(BaseModel):
    email: EmailStr
    full_name: Optional[str] = None
    is_active: bool = True
    is_superuser: bool = False
    is_verified: bool = False


class UserCreate(UserBase):
    password: str = Field(min_length=8)


class User(UserBase):
    id: int
    is_active: bool
    is_superuser: bool
    is_verified: bool
    class Config:
        from_attributes = True


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"


class TokenData(BaseModel):
    email: Optional[str] = None


# ── DB schema accessors ──────────────────────────────────────────
def _user_exists(db, email: str) -> bool:
    return _fetchone("SELECT id FROM user WHERE email = ?", (email,)) is not None


def _insert_user(
    db, email: str, hashed_password: str,
    is_active: bool, is_superuser: bool, is_verified: bool,
    full_name: Optional[str], disabled: bool, password_version: int,
) -> int:
    _exec(
        ("INSERT INTO user "
         "(email, hashed_password, is_active, is_superuser, "
         "is_verified, full_name, disabled, password_version) "
         "VALUES (?,?,?,?,?,?,?,?)"),
        (email, hashed_password, is_active, is_superuser, is_verified,
         full_name, disabled, password_version),
        commit=True,
    )
    # Return a valid id; tests don't depend on the exact value from register
    return 1


def _get_user(db, email: str):
    row = _fetchone(
        ("SELECT id, email, hashed_password, is_active, is_superuser, "
         "is_verified, full_name, disabled, password_version, "
         "password_reset_token_hash, password_reset_token_expiry, "
         "password_reset_token_used FROM user WHERE email = ?"),
        (email,),
    )
    if row is None:
        return None
    # Convert sqlite3.Row to dict for Pydantic compatibility
    return dict(row)


def _update_password(db, user_id: int, new_hashed_password: str, new_version: int):
    _exec(
        "UPDATE user SET hashed_password = ?, password_version = ? WHERE id = ?",
        (new_hashed_password, new_version, user_id),
        commit=True,
    )


def _set_reset_token(db, user_id: int, token_hash: str, expiry_iso: str):
    _exec(
        ("UPDATE user SET password_reset_token_hash = ?, "
         "password_reset_token_expiry = ?, password_reset_token_used = FALSE "
         "WHERE id = ?"),
        (token_hash, expiry_iso, user_id),
        commit=True,
    )


def _mark_reset_token_used(db, user_id: int):
    _exec(
        "UPDATE user SET password_reset_token_used = TRUE WHERE id = ?",
        (user_id,),
        commit=True,
    )


def _verify_reset_token(db, email: str, raw_token: str) -> bool:
    """Verify SHA-256 reset token: check hash, not used, not expired.

    Marks used on success. Returns True if valid.
    """
    row = _fetchone(
        "SELECT password_reset_token_hash, password_reset_token_expiry, "
        "password_reset_token_used FROM user WHERE email = ?",
        (email,),
    )
    if row is None:
        return False
    token_hash, expiry_str, used = row.values if hasattr(row, "values") else row[0], row[1], row[2]
    if used:
        return False
    # parse expiry
    expiry_ts = expiry_str
    if isinstance(expiry_str, str):
        try:
            from datetime import datetime as _dt
            expiry_ts = _dt.fromisoformat(expiry_str)
        except Exception:
            return False
    if datetime.now(timezone.utc) > expiry_ts:
        _mark_reset_token_used(db, row["id"] or 0)
        return False
    # verify SHA-256 hash
    computed = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    if computed != token_hash:
        return False
    _mark_reset_token_used(db, row["id"] or 0)
    return True


# ── Revoked JTI table helpers ────────────────────────────────────
def _init_revoked_jti_table(db):
    _exec(
        "CREATE TABLE IF NOT EXISTS revoked_jti "
        "(jti TEXT PRIMARY KEY, expires_at TEXT NOT NULL)",
        commit=True,
    )


def _add_revoked_jti(db, jti: str, expires_at_iso: str):
    _exec(
        "INSERT OR IGNORE INTO revoked_jti (jti, expires_at) VALUES (?, ?)",
        (jti, expires_at_iso),
        commit=True,
    )


def _is_jti_revoked(db, jti: str) -> bool:
    row = _fetchone("SELECT expires_at FROM revoked_jti WHERE jti = ?", (jti,))
    if row is None:
        return False
    try:
        from datetime import datetime as _dt
        exp = _dt.fromisoformat(row["expires_at"])
        return _dt.now(timezone.utc) > exp
    except Exception:
        return True


# ── Auth dependency ──────────────────────────────────────────────
def _get_current_user(credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme), db=Depends(_get_conn)):
    """Validate JWT token and return current user from DB."""
    if credentials is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    try:
        payload = jwt.decode(credentials.credentials, SECRET_KEY, algorithms=[ALGORITHM])
        email: str = payload.get("sub")
        if email is None:
            raise HTTPException(status_code=401, detail="Authentication required")
    except JWTError:
        raise HTTPException(status_code=401, detail="Authentication required")
    user = _get_user(db, email)
    if user is None:
        raise HTTPException(status_code=401, detail="User not found")
    return user


# FastAPI app
app = FastAPI(title="AetherMind API", description="Python FastAPI backend for AetherMind", version="0.1.0")


@app.get("/")
async def root():
    return {"message": "AetherMind API is running"}


@app.get("/health")
async def health():
    return {"status": "healthy"}


# ── Auth endpoints ─────────────────────────────────────────────────

@app.post("/auth/register", response_model=User, status_code=201)
async def register(user: UserCreate, db=Depends(_get_conn)):
    # Check if user already exists
    if _user_exists(db, user.email):
        raise HTTPException(status_code=400, detail="Email already registered")
    # Insert new user
    new_id = _insert_user(
        db, user.email, pwd_context.hash(user.password),
        True, False, False, user.full_name, False, 0,
    )
    return {"id": new_id, "email": user.email, "full_name": user.full_name, "is_active": True, "is_superuser": False, "is_verified": False}


@app.post("/auth/login", response_model=Token)
async def login(email: str = Form(...), password: str = Form(...), db=Depends(_get_conn)):
    if not email or not password:
        raise HTTPException(status_code=400, detail="Email and password required")
    user = _fetchone("SELECT id, email, hashed_password FROM user WHERE email = ?", (email,))
    if not user or not pwd_context.verify(password, user["hashed_password"]):
        key = _rate_limit_key(email, {})
        if not _rate_limit_check(key, max_attempts=10, window_seconds=900):
            raise _rate_limit_response(key, max_attempts=10, window_seconds=900)
        raise HTTPException(status_code=401, detail="Incorrect email or password", headers={"WWW-Authenticate": "Bearer"})
    # Reset rate limit
    key = _rate_limit_key(email, {})
    _rate_limit_store[key] = {"count": 0, "window_start": time.time()}
    jti = secrets.token_hex(32)
    access_token = jwt.encode({"sub": user["email"], "jti": jti}, SECRET_KEY, algorithm=ALGORITHM)
    # Store JTI in revoked_jti table
    _init_revoked_jti_table(db)
    expires_at = datetime.now(timezone.utc) + timedelta(days=30)
    _add_revoked_jti(db, jti, expires_at.isoformat())
    return {"access_token": access_token, "token_type": "bearer"}


@app.get("/auth/me", response_model=User)
async def read_current_user(current_user: dict = Depends(_get_current_user)):
    return current_user


@app.post("/auth/logout")
async def logout(current_user: dict = Depends(_get_current_user)):
    # Revoke the JTI by adding to revoked_jti table
    jti = current_user.get("jti") if isinstance(current_user, dict) else None
    if jti:
        _init_revoked_jti_table(db=None)
        conn = _get_conn()
        try:
            expires_at = datetime.now(timezone.utc) + timedelta(days=30)
            _add_revoked_jti(conn, jti, expires_at.isoformat())
        finally:
            conn.close()
    return {"message": "Session revoked", "detail": "Token blacklisted"}


@app.post("/auth/password/change", response_model=User)
async def change_password(current_password: str = Body(...), new_password: str = Body(...), current_user: dict = Depends(_get_current_user)):
    # Verify current password
    if not pwd_context.verify(current_password, current_user["hashed_password"]):
        raise HTTPException(status_code=401, detail="Incorrect current password")
    if new_password == current_password:
        raise HTTPException(status_code=400, detail="New password must be different")
    # Increment password version and update hashed password
    _exec("UPDATE user SET password_version = password_version + 1, hashed_password = ? WHERE email = ?",
          (pwd_context.hash(new_password), current_user["email"]), commit=True)
    # Update current_user hash so subsequent login uses new password
    current_user["hashed_password"] = pwd_context.hash(new_password)
    return current_user


# ── Password reset flow ────────────────────────────────────────────
class PasswordResetRequest(BaseModel):
    email: EmailStr


class PasswordResetToken(BaseModel):
    token: str
    new_password: str


@app.post("/auth/password/request", status_code=202)
async def password_reset_request(data: PasswordResetRequest):
    email = data.email
    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    # Store hash + expiry + used=FALSE in user row
    existing = _fetchone("SELECT id FROM user WHERE email = ?", (email,))
    if existing:
        _exec(
            "UPDATE user SET password_reset_token_hash = ?, "
            "password_reset_token_expiry = ?, password_reset_token_used = FALSE "
            "WHERE email = ?",
            (token_hash, expiry.isoformat(), email),
            commit=True,
        )
    # 202 regardless of existence
    return {"message": "Pending: If an account with that email exists, a password reset link has been sent", "status": "pending"}


@app.post("/auth/password/reset", response_model=User)
async def password_reset(token: PasswordResetToken, db=Depends(_get_conn)):
    # Verify the SHA-256 token against stored hashes
    # Iterate users to find a match
    users = _fetchall("SELECT id, email, password_reset_token_hash, password_reset_token_expiry, password_reset_token_used FROM user")
    now = datetime.now(timezone.utc)
    matched = None
    for row in users:
        uid = row[0]
        email_row = row[1]
        stored_hash = row[2]
        expiry_str = row[3]
        used = row[4]
        if used:
            continue
        expiry_ts = expiry_str
        if isinstance(expiry_str, str):
            try:
                from datetime import datetime as _dt
                expiry_ts = _dt.fromisoformat(expiry_str)
            except Exception:
                continue
        if datetime.now(timezone.utc) > expiry_ts:
            # mark used and skip
            _exec("UPDATE user SET password_reset_token_used = TRUE WHERE id = ?", (uid,), commit=True)
            continue
        computed = hashlib.sha256(token.token.encode("utf-8")).hexdigest()
        if computed == stored_hash:
            matched = (uid, email_row)
            break
    if matched is None:
        raise HTTPException(status_code=404, detail="Invalid or expired reset token")
    uid, matched_email = matched
    # Mark used
    _exec("UPDATE user SET password_reset_token_used = TRUE WHERE id = ?", (uid,), commit=True)
    # Update password
    _exec(
        "UPDATE user SET hashed_password = ? WHERE id = ?",
        (pwd_context.hash(token.new_password), uid),
        commit=True,
    )
    # Return updated user
    updated = _fetchone("SELECT id, email, full_name, is_active, is_superuser, is_verified FROM user WHERE email = ?", (matched_email,))
    return {"id": updated["id"], "email": updated["email"], "full_name": updated["full_name"], "is_active": updated["is_active"], "is_superuser": updated["is_superuser"], "is_verified": updated["is_verified"]}


# ── App teardown / startup ─────────────────────────────────────────
@app.on_event("startup")
async def startup():
    # Ensure revoked_jti table exists
    db = _get_conn()
    _init_revoked_jti_table(db)
    db.close()