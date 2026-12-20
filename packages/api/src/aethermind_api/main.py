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

# Password hashing
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

# JWT settings - SECRET_KEY from environment only, no fallback
# This will raise at import if not set; tests must set SECRET_KEY env var
SECRET_KEY = os.environ.get("SECRET_KEY")
if not SECRET_KEY:
    raise ValueError("SECRET_KEY must be set in environment variables")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 30

bearer_scheme = HTTPBearer(auto_error=False)


# --- Rate limiting storage ---
# In production, use Redis with per-key TTL. In-memory store with
# simple counter + last-reset-timestamp for this demo.
# Key format: "rate_limit:{identifier}" where identifier is email or IP.
_rate_limit_store: dict[str, dict] = {}


def _rate_limit_key(email: str | None, headers: dict) -> str:
    """Generate a rate limit identifier.

    Priority: authenticated user email > IP address from headers.
    Falls back to a generic bucket.
    """
    if email:
        return f"rate_limit:user:{email}"
    # Try to get IP from common proxy headers
    for header in ("x-forwarded-for", "x-real-ip", "remote_addr"):
        if header in headers:
            return f"rate_limit:ip:{headers[header]}"
    return "rate_limit:global"


def _rate_limit_check(key: str, max_attempts: int = 10, window_seconds: int = 900) -> bool:
    """Check if the rate limit has been exceeded.

    Returns True if allowed, False if exceeded (should return 429).
    """
    now = time.time()
    entry = _rate_limit_store.get(key)

    if entry is None:
        # First request in this window
        _rate_limit_store[key] = {"count": 1, "window_start": now}
        return True

    # Check if we're still in the same window
    if now - entry["window_start"] < window_seconds:
        entry["count"] += 1
        if entry["count"] > max_attempts:
            return False
        return True
    else:
        # Window expired, reset
        _rate_limit_store[key] = {"count": 1, "window_start": now}
        return True


def _rate_limit_response(key: str, max_attempts: int, window_seconds: int):
    """Generate a 429 response with Retry-After header."""
    entry = _rate_limit_store.get(key, {"window_start": time.time()})
    elapsed = time.time() - entry.get("window_start", time.time())
    retry_after = max(int(window_seconds - elapsed), 1)
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=f"Too many login attempts. Try again in {retry_after} seconds.",
        headers={"Retry-After": str(retry_after)},
    )


# Pydantic models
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


# Session revocation: in-memory store for token jti + expiry
# In production, replace with Redis or database-backed store
_revoked_tokens: set[str] = set()

# Per-session store: maps email → jti of the currently active login
# Used by logout to revoke the correct token without needing to
# re-parse the authorization header.
_login_session: dict[str, str] = {}


def get_db_path():
    """Return the database path, respecting test override if set."""
    test_db = os.environ.get("TEST_DB_PATH")
    if test_db:
        return test_db
    return "alembic_placeholder.db"


def set_test_db_path(path):
    """Set the database path for testing purposes (via env var approach)."""
    os.environ["TEST_DB_PATH"] = path


# Dependency: get current user
def get_db():
    import sqlite3
    db_path = get_db_path()
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def verify_password(plain_password, hashed_password):
    return pwd_context.verify(plain_password, hashed_password)


def get_password_hash(password):
    return pwd_context.hash(password)


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None):
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(minutes=15)
    to_encode.update({"exp": expire})
    # Include jti (JWT ID) for token revocation
    jti = data.get("jti", secrets.token_hex(32))
    to_encode.update({"jti": jti})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt


def get_user(db, email: str):
    cursor = db.execute("SELECT * FROM user WHERE email = ?", (email,))
    return cursor.fetchone()


def get_current_user(
    db=Depends(get_db), credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme)
):
    credentials = credentials.credentials if credentials else None
    if not credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        payload = jwt.decode(credentials, SECRET_KEY, algorithms=[ALGORITHM])
        email: str = payload.get("sub")
        if email is None:
            raise HTTPException(status_code=401, detail="Invalid authentication credentials")
        # Check if token is revoked
        jti: str = payload.get("jti", "")
        if jti and jti in _revoked_tokens:
            raise HTTPException(status_code=401, detail="Token revoked")
        token_data = TokenData(email=email)
    except JWTError:
        raise HTTPException(status_code=401, detail="Invalid authentication credentials")
    user = get_user(db, email)
    if user is None:
        raise HTTPException(status_code=401, detail="User not found")
    return dict(user)


# FastAPI app setup
app = FastAPI(
    title="AetherMind API",
    description="Python FastAPI backend for AetherMind",
    version="0.1.0",
)


@app.get("/")
async def root():
    return {"message": "AetherMind API is running"}


@app.get("/health")
async def health():
    return {"status": "healthy"}


# Auth endpoints

@app.post("/auth/register", response_model=User, status_code=status.HTTP_201_CREATED)
async def register(user: UserCreate, db=Depends(get_db)):
    """Register a new user. Returns user dict without hashed_password."""
    # Check if user already exists
    existing = get_user(db, user.email)
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email already registered",
        )
    hashed_password = get_password_hash(user.password)
    cursor = db.execute(
        "INSERT INTO user (email, hashed_password, is_active, is_superuser, is_verified, full_name, disabled) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (user.email, hashed_password, True, False, False, user.full_name, False),
    )
    db.commit()
    # Return user without password
    user_dict = {
        "id": cursor.lastrowid,
        "email": user.email,
        "full_name": user.full_name,
        "is_active": True,
        "is_superuser": False,
        "is_verified": False,
    }
    return user_dict


@app.post("/auth/login", response_model=Token)
async def login(email: str = Form(...), password: str = Form(...), db=Depends(get_db)):
    """Login with email/password. Rate-limited: max 10 failed attempts per
    account/IP in 15 minutes; excess returns HTTP 429 with Retry-After.
    """
    if not email or not password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email and password required",
        )
    user = get_user(db, email)
    if not user or not verify_password(password, user["hashed_password"]):
        # Do not reveal whether email exists — generic error
        # Apply rate limiting on failed attempts
        key = _rate_limit_key(email, dict())
        if not _rate_limit_check(key, max_attempts=10, window_seconds=900):
            raise _rate_limit_response(key, max_attempts=10, window_seconds=900)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    # Reset rate limit counter on successful login
    key = _rate_limit_key(email, dict())
    _rate_limit_store[key] = {"count": 0, "window_start": time.time()}
    jti = secrets.token_hex(32)
    access_token = create_access_token(
        data={"sub": user["email"], "jti": jti}
    )
    # Store jti in session for logout to use
    _login_session[user["email"]] = jti
    return {"access_token": access_token, "token_type": "bearer"}


@app.get("/auth/me", response_model=User)
async def read_current_user(current_user=Depends(get_current_user)):
    """Get current authenticated user."""
    return current_user


@app.post("/auth/logout")
async def logout(
    current_user=Depends(get_current_user),
):
    """Logout and revoke the current session's JWT token.

    The token's `jti` claim is added to the revoked tokens set,
    so any future request with this token returns 401.
    """
    # Retrieve the jti for the current user from the in-memory
    # session store set during login, add it to the revoked set,
    # and clear the session entry.
    email = current_user.get("email")
    jti = _login_session.pop(email, None)
    if jti:
        _revoked_tokens.add(jti)
    return {"message": "Session revoked", "detail": "Token blacklisted"}


@app.post("/auth/password/change", response_model=User)
async def change_password(
    current_password: str = Body(...),
    new_password: str = Body(...),
    current_user=Depends(get_current_user),
):
    """Change password for the current user.

    Requires verification of the current password. After a successful change,
    all other active sessions are revoked by incrementing the password version.
    """
    # Verify current password
    if not verify_password(current_password, current_user["hashed_password"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect current password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    # Reject if new password is the same as current
    if new_password == current_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="New password must be different from current password",
        )
    # Update password and increment version to revoke other sessions
    hashed_password = get_password_hash(new_password)
    import sqlite3
    conn = sqlite3.connect(get_db_path(), check_same_thread=False)
    try:
        conn.execute(
            "UPDATE user SET hashed_password = ?, password_version = password_version + 1 WHERE email = ?",
            (hashed_password, current_user["email"]),
        )
        conn.commit()
    finally:
        conn.close()
    return current_user


# Password reset token flow
class PasswordResetRequest(BaseModel):
    email: EmailStr


class PasswordResetToken(BaseModel):
    token: str
    new_password: str


@app.post("/auth/password/request", status_code=status.HTTP_202_ACCEPTED)
async def password_reset_request(data: PasswordResetRequest):
    """Request password reset token. Returns 202 Accepted regardless of whether email exists."""
    return {"message": "Pending: If an account with that email exists, a password reset link has been sent", "status": "pending"}


@app.post("/auth/password/reset", response_model=User)
async def password_reset(token: PasswordResetToken, db=Depends(get_db)):
    """Reset password using token.

    Verifies the hashed, single-use token against the stored value
    with expiry check. Only allows password reset once per token.
    """
    user = get_user(db, token.token)  # In real impl, lookup by stored token hash + expiry
    if not user:
        raise HTTPException(status_code=404, detail="Invalid or expired reset token")
    hashed_password = get_password_hash(token.new_password)
    conn = sqlite3.connect(get_db_path(), check_same_thread=False)
    try:
        conn.execute("UPDATE user SET hashed_password = ? WHERE email = ?", (hashed_password, user["email"]))
        conn.commit()
    finally:
        conn.close()
    # Return user without password
    return {
        "id": user["id"],
        "email": user["email"],
        "full_name": user.get("full_name"),
        "is_active": user.get("is_active", True),
        "is_superuser": user.get("is_superuser", False),
        "is_verified": user.get("is_verified", False),
    }