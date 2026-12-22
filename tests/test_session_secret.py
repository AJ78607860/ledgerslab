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


def test_rotating_the_digest_variable_signs_everyone_out_too():
    """QA on #235: hosts may supply the password as LEDGERSLAB_ADMIN_TOKEN_SHA256;
    rotating that must end sessions as well."""
    import hashlib
    d1, d2 = (hashlib.sha256(t.encode()).hexdigest() for t in ("old password 123", "new password 456"))
    env = {"LEDGERSLAB_SESSION_SECRET": SECRET, "LEDGERSLAB_ADMIN_TOKEN_SHA256": d1}
    before = SessionAuth(secret=session_secret_from_env(env))
    assert SessionAuth(secret=session_secret_from_env(dict(env))).valid(cookie(before))
    assert not SessionAuth(secret=session_secret_from_env(
        {**env, "LEDGERSLAB_ADMIN_TOKEN_SHA256": d2})).valid(cookie(before))
    # The same password as plain token or as digest gives the same key (with any
    # case or spacing), so switching how it is supplied keeps sessions.
    plain = session_secret_from_env({"LEDGERSLAB_SESSION_SECRET": SECRET,
                                     "LEDGERSLAB_ADMIN_TOKEN": "old password 123"})
    assert plain == session_secret_from_env(env)
    assert plain == session_secret_from_env({**env, "LEDGERSLAB_ADMIN_TOKEN_SHA256": f" {d1.upper()} "})
