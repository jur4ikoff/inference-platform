import json
import os
import re
import secrets
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from behave import given, then, when

from prepare_test_database import ADMIN_LOGIN


API = os.environ.get("AUTH_E2E_API", "http://nginx/api/v1")
MAILBOX = os.environ.get("AUTH_E2E_MAILBOX", "http://mailpit:8025")


def request(method, path, body=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode() if body is not None else None
    try:
        with urlopen(Request(API + path, data=data, headers=headers, method=method), timeout=10) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
    except HTTPError as error:
        with error:
            return error.code, {}


def expect(result, expected):
    status, body = result
    assert status == expected, f"Expected HTTP {expected}, got HTTP {status}"
    return body


def login(login_name, password):
    return request("POST", "/auth/login", {"login": login_name, "password": password})


def remove_user(profile):
    admin = expect(login(ADMIN_LOGIN, os.environ["TEST_ADMIN_PASSWORD"]), 200)
    expect(request("DELETE", profile, token=admin["access_token"]), 204)


def read_code(context):
    query = urlencode({"query": f'to:"{context.email}"'})
    deadline = time.monotonic() + 5
    fresh = []
    while not fresh and time.monotonic() < deadline:
        with urlopen(f"{MAILBOX}/api/v1/search?{query}", timeout=5) as response:
            messages = json.load(response)["messages"] or []
        fresh = [message["ID"] for message in messages if message["ID"] not in context.messages]
        if not fresh:
            time.sleep(0.1)
    assert len(fresh) == 1, f"Expected one new verification email, found {len(fresh)}"
    context.messages.add(fresh[0])
    with urlopen(f"{MAILBOX}/view/{fresh[0]}.txt", timeout=5) as response:
        match = re.search(r"Verification code: ([0-9]{8})\b", response.read().decode())
    assert match, "Verification email did not contain an eight-digit code"
    return match.group(1)


@given("a registered technical user with a generated password")
def register_user(context):
    context.login = "auth-" + secrets.token_hex(8)
    context.email = f"{context.login}@example.test"
    context.password = secrets.token_urlsafe(24)
    context.messages = set()
    user = expect(request("POST", "/auth/register", {
        "login": context.login, "email": context.email, "password": context.password,
        "firstname": "Technical", "lastname": "User",
    }), 201)
    context.profile = f"/users/{user['id']}"
    context.add_cleanup(remove_user, context.profile)


@given("the user has confirmed email two-factor authentication")
def enable_mfa(context):
    token = expect(login(context.login, context.password), 200)["access_token"]
    enrollment = expect(request("POST", "/auth/mfa/email", token=token), 202)
    expect(request("POST", "/auth/mfa/email/confirm", {
        "challenge_id": enrollment["challenge_id"], "code": read_code(context),
    }, token=token), 204)
    expect(request("GET", context.profile, token=token), 401)


@when("the user signs in with their current password")
def sign_in(context):
    context.result = login(context.login, context.password)


@then("they receive a JWT that grants access to their profile")
def check_profile(context):
    body = expect(context.result, 200)
    assert body.get("token_type") == "Bearer" and body.get("expires_at") and body.get("access_token")
    context.token = body["access_token"]
    profile = expect(request("GET", context.profile, token=context.token), 200)
    assert profile["email"] == context.email


@when("the user changes their password from their authenticated session")
def change_password(context):
    context.old_password, context.password = context.password, secrets.token_urlsafe(24)
    expect(request("POST", "/auth/change-password", {"password": context.password}, token=context.token), 204)


@then("the earlier JWT is rejected")
def old_token_rejected(context):
    expect(request("GET", context.profile, token=context.token), 401)


@then("the old password is rejected")
def old_password_rejected(context):
    expect(login(context.login, context.old_password), 401)


@then("the API returns a challenge without a JWT")
def check_challenge(context):
    body = expect(context.result, 202)
    assert set(body) == {"challenge_id"} and body["challenge_id"]


@then("the challenge cannot authorize a profile request")
def challenge_not_a_token(context):
    expect(request("GET", context.profile, token=context.result[1]["challenge_id"]), 401)


def prepare_code(context):
    context.challenge = expect(context.result, 202)["challenge_id"]
    context.code = read_code(context)


def verify_code(context, code):
    return request("POST", "/auth/login/verify", {"challenge_id": context.challenge, "code": code})


@when("the user submits a wrong email code")
@when("the user submits a wrong email code {attempts:d} times")
def wrong_code(context, attempts=1):
    prepare_code(context)
    incorrect = f"{(int(context.code) + 1) % 100_000_000:08d}"
    for _ in range(attempts):
        context.verification = verify_code(context, incorrect)
        expect(context.verification, 401)


@then("the API rejects the code")
def rejected_code(context):
    expect(context.verification, 401)


@when("the user submits the code delivered to their mailbox")
def right_code(context):
    context.result = verify_code(context, context.code)


@then("the same code cannot be used again")
@then("the API rejects the correct email code too")
def replay_code(context):
    expect(verify_code(context, context.code), 401)


@when("the user submits a wrong password {attempts:d} times")
def wrong_password(context, attempts):
    incorrect = secrets.token_urlsafe(24)
    for _ in range(attempts):
        expect(login(context.login, incorrect), 401)


@then("even the correct password is rejected")
def locked_out(context):
    expect(login(context.login, context.password), 401)


@when("the temporary lock expires")
def wait_for_unlock(context):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        context.result = login(context.login, context.password)
        if context.result[0] == 200:
            return
        expect(context.result, 401)
        time.sleep(0.5)
    assert False, "The user did not regain access after the configured lock duration"
