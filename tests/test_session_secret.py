"""Administrator sign-ins survive a deploy when LEDGERSLAB_SESSION_SECRET is set."""
import pytest

from runtime.hosting import SESSION_COOKIE, SessionAuth, session_secret_from_env

SECRET = "x" * 40


def cookie(auth):
    return f"{SESSION_COOKIE}={auth.issue()}"


def test_a_session_survives_a_restart_with_the_secret_set():
    key = session_secret_from_env({"LEDGERSLAB_SESSION_SECRET": SECRET})
    before = SessionAuth(secret=key)
    after_restart = SessionAuth(secret=session_secret_from_env({"LEDGERSLAB_SESSION_SECRET": SECRET}))
    assert after_restart.valid(cookie(before))


def test_without_the_secret_a_restart_still_signs_everyone_out():
    assert session_secret_from_env({}) is None
    assert session_secret_from_env({"LEDGERSLAB_SESSION_SECRET": "   "}) is None
    assert not SessionAuth(secret=None).valid(cookie(SessionAuth(secret=None)))


def test_changing_the_secret_signs_everyone_out():
    old = SessionAuth(secret=session_secret_from_env({"LEDGERSLAB_SESSION_SECRET": SECRET}))
    new = SessionAuth(secret=session_secret_from_env({"LEDGERSLAB_SESSION_SECRET": "y" * 40}))
    assert not new.valid(cookie(old))


def test_a_short_secret_is_refused():
    with pytest.raises(ValueError, match="at least 32"):
        session_secret_from_env({"LEDGERSLAB_SESSION_SECRET": "short"})


def test_the_raw_secret_is_not_the_signing_key():
    key = session_secret_from_env({"LEDGERSLAB_SESSION_SECRET": SECRET})
    assert key != SECRET.encode() and len(key) == 32


def test_expiry_still_applies():
    now = [1_000_000.0]
    key = session_secret_from_env({"LEDGERSLAB_SESSION_SECRET": SECRET})
    auth = SessionAuth(clock=lambda: now[0], secret=key)
    c = cookie(auth)
    now[0] += 12 * 3600 + 1
    assert not SessionAuth(clock=lambda: now[0], secret=key).valid(c)


def test_changing_the_admin_password_signs_everyone_out():
    """QA on #226 (merged): sessions issued under the old password must not
    outlive it, even though the session secret is unchanged."""
    env = {"LEDGERSLAB_SESSION_SECRET": SECRET, "LEDGERSLAB_ADMIN_TOKEN": "old password 123"}
    before = SessionAuth(secret=session_secret_from_env(env))
    rotated = SessionAuth(secret=session_secret_from_env({**env, "LEDGERSLAB_ADMIN_TOKEN": "new password 456"}))
    same = SessionAuth(secret=session_secret_from_env(dict(env)))
    assert same.valid(cookie(before))
    assert not rotated.valid(cookie(before))


def test_a_crafted_cookie_fails_instead_of_raising():
    auth = SessionAuth(secret=session_secret_from_env({"LEDGERSLAB_SESSION_SECRET": SECRET}))
    for value in ("99999999999.m\u00e1c", ".", "..", "1e9.aa", "\u00e9xpiry.aa"):
        assert auth.valid(f"{SESSION_COOKIE}={value}") is False
