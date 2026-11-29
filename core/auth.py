"""Spec section 2: User Authentication -- account creation, login/logout,
and protecting routes so each user only ever sees their own data."""
from __future__ import annotations

import re
from functools import wraps

from flask import jsonify, redirect, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from models import AppUser, get_session

USERNAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{3,40}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class AuthError(Exception):
    pass


def register_user(username: str, email: str, password: str) -> AppUser:
    username = (username or "").strip()
    email = (email or "").strip().lower()

    if not USERNAME_RE.match(username):
        raise AuthError("Username must be 3-40 characters (letters, numbers, _ . -).")
    if not EMAIL_RE.match(email):
        raise AuthError("Enter a valid email address.")
    if len(password or "") < 8:
        raise AuthError("Password must be at least 8 characters.")

    db = get_session()
    try:
        if db.query(AppUser).filter_by(username=username).first():
            raise AuthError("That username is already taken.")
        if db.query(AppUser).filter_by(email=email).first():
            raise AuthError("An account with that email already exists.")

        user = AppUser(username=username, email=email,
                        password_hash=generate_password_hash(password))
        db.add(user)
        db.commit()
        db.refresh(user)
        return user
    finally:
        db.close()


def authenticate_user(username_or_email: str, password: str) -> AppUser:
    identifier = (username_or_email or "").strip()
    db = get_session()
    try:
        user = (
            db.query(AppUser)
            .filter((AppUser.username == identifier) | (AppUser.email == identifier.lower()))
            .first()
        )
        if not user or not check_password_hash(user.password_hash, password or ""):
            raise AuthError("Incorrect username/email or password.")
        return user
    finally:
        db.close()


def current_user_id() -> int | None:
    return session.get("user_id")


def login_required(view_func):
    @wraps(view_func)
    def wrapped(*args, **kwargs):
        if not current_user_id():
            if _wants_json():
                return jsonify({"ok": False, "error": "Please log in."}), 401
            return redirect(url_for("login_page"))
        return view_func(*args, **kwargs)
    return wrapped


def _wants_json() -> bool:
    from flask import request
    return request.path.startswith("/api/")
