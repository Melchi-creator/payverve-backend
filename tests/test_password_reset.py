"""Password reset: codes stay out of the logs and cannot be guessed.

request_password_reset emails a 6-digit code; verify_password_reset takes it
with the new password. These checks cover the hardening:

- the code is never printed, and the account row holds only a keyed hash;
- with email_address, five wrong codes cancel that reset;
- without it (older apps), wrong codes are capped across the service, and
  PASSWORD_RESET_REQUIRE_EMAIL refuses the code-only path entirely;
- only the newest code works, and a code works only for its own account.

Run:  ENV=development PYTHONPATH=. python tests/test_password_reset.py
"""
import contextlib
import io
import os
import sys
import uuid
from datetime import date

from sqlalchemy import types as _satypes

_orig_bind = _satypes.Uuid.bind_processor


def _tolerant_bind(self, dialect):
    """Postgres accepts UUID strings; SQLite demands objects."""
    proc = _orig_bind(self, dialect)
    if proc is None:
        return None

    def go(value):
        if isinstance(value, str):
            try:
                value = uuid.UUID(value)
            except ValueError:
                pass
        return proc(value)

    return go


_satypes.Uuid.bind_processor = _tolerant_bind

from flask import Flask  # noqa: E402

import config  # noqa: E402
import src.resources  # noqa: F401,E402  (load order: resources before middlewares)
import src.resources.token_verification as tv  # noqa: E402
from src.models import UserModel, db  # noqa: E402
from src.models.token_verification import TokenVerificationModel  # noqa: E402
from src.utilities import hash_identifier  # noqa: E402

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
app = Flask(__name__, template_folder=os.path.join(_ROOT, 'templates'))
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
db.init_app(app)

_failures = []
_sent = []
_next_codes = []


class _Mail:
    """Records emails instead of calling Mailtrap."""

    @staticmethod
    def mailtrap_email_sender(*args):
        _sent.append(args)


tv.MailtrapHelper = _Mail
# Deterministic codes: request_password_reset draws one per call.
tv.secrets.randbelow = lambda n: _next_codes.pop(0)


def check(label, got, want):
    ok = got == want
    if not ok:
        _failures.append(label)
    print(f"{'PASS' if ok else 'FAIL'}  {label:<58} got={got!r} want={want!r}")


def make_user(tag):
    user = UserModel(first_name=tag.title(), last_name='Owner',
                     email_address=f'{tag}@example.com', username=tag,
                     mobile_number=f'8060000{abs(hash(tag)) % 1000:03d}',
                     user_code=f'S{abs(hash(tag)) % 999:03d}', gender='male',
                     date_of_birth=date(1990, 1, 1), customer_code=f'c_{tag}',
                     email_verified=True, account_active=True, deleted=False)
    user.set_password('Oldpass1!')
    db.session.add(user)
    db.session.commit()
    return user


def post(handler, **json):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        with app.test_request_context(method='POST', json=json):
            response, status = handler()
    return status, response.get_json(), out.getvalue()


def request_code(email, code):
    _next_codes.append(int(code))
    return post(tv.TokenVerification.request_password_reset, email_address=email)


def reset(code, password='Newpass1!', email=None):
    body = {'verification_code': code, 'password': password}
    if email is not None:
        body['email_address'] = email
    status, json, _ = post(tv.TokenVerification.verify_password_reset, **body)
    return status, json


def clear_code_only_misses():
    TokenVerificationModel.query.filter_by(
        channel=tv.RESET_FAILURE_CHANNEL,
        channel_contact=tv.CODE_ONLY_CONTACT).delete()
    db.session.commit()


def main():
    with app.app_context():
        db.create_all()
        owner = make_user('owner')
        other = make_user('other')

        # --- requesting a code -------------------------------------------
        status, _, printed = post(tv.TokenVerification.request_password_reset,
                                  email_address='nobody@example.com')
        check('an unknown email gets 404 (the web hides this)', status, 404)

        status, _, printed = request_code(owner.email_address, '123456')
        check('a reset code is sent', status, 200)
        check('  the email was handed to Mailtrap', len(_sent), 1)
        check('  the code is not printed to the logs', '123456' in printed, False)
        db.session.refresh(owner)
        check('  the account holds a hash, not the code',
              owner.password_reset_code, hash_identifier('123456'))

        # --- with email: wrong guesses cancel the reset ------------------
        for i in range(1, tv.MAX_RESET_ATTEMPTS):
            status, body = reset('000000', email=owner.email_address)
        check(f'wrong codes 1-{tv.MAX_RESET_ATTEMPTS - 1} are refused', status, 400)
        status, body = reset('000001', email=owner.email_address)
        check(f'wrong code {tv.MAX_RESET_ATTEMPTS} cancels the reset', status, 403)
        check('  and says so', 'too many' in body['message'], True)
        status, _ = reset('123456', email=owner.email_address)
        check('  the right code no longer works', status, 400)
        status, _ = reset('123456')
        check('  nor without the email', status, 400)
        db.session.refresh(owner)
        check('  the password is unchanged', owner.check_password('Oldpass1!'), True)
        clear_code_only_misses()

        # --- with email: the right code works once -----------------------
        request_code(owner.email_address, '234567')
        status, _ = reset('234567', email=other.email_address)
        check("a code is refused for another account's email", status, 400)
        status, body = reset('234567', email=owner.email_address)
        check('the right code with the email resets the password', status, 200)
        db.session.refresh(owner)
        check('  the new password works', owner.check_password('Newpass1!'), True)
        check('  the stored hash is cleared', owner.password_reset_code, None)
        status, _ = reset('234567', email=owner.email_address)
        check('  the same code cannot be used again', status, 400)

        # --- only the newest code is good --------------------------------
        request_code(owner.email_address, '345678')
        request_code(owner.email_address, '456789')
        status, _ = reset('345678', email=owner.email_address)
        check('an older code stops working when a new one is sent', status, 400)
        status, _ = reset('456789', password='Third1pass!', email=owner.email_address)
        check('  the newest code works', status, 200)

        # --- unknown or unusable accounts look the same ------------------
        status, body = reset('123456', email='nobody@example.com')
        check('an unknown email gets the wrong-code answer', status, 400)
        request_code(other.email_address, '567890')
        other.account_active = False
        db.session.commit()
        status, _ = reset('567890', email=other.email_address)
        check('an inactive account gets the wrong-code answer', status, 400)
        other.account_active = True
        db.session.commit()

        # --- code only (older apps) --------------------------------------
        clear_code_only_misses()
        request_code(owner.email_address, '678901')
        status, _ = reset('678901', password='Fourth1pass!')
        check('code only still works for older apps', status, 200)

        for _ in range(tv.MAX_CODE_ONLY_MISSES):
            reset('999999')
        request_code(owner.email_address, '789012')
        status, body = reset('789012', password='Fifth1pass!')
        check(f'after {tv.MAX_CODE_ONLY_MISSES} code-only misses, code only is paused',
              status, 429)
        status, _ = reset('789012', password='Fifth1pass!', email=owner.email_address)
        check('  sending the email still works meanwhile', status, 200)

        clear_code_only_misses()
        config.password_reset_require_email = True
        request_code(owner.email_address, '890123')
        status, body = reset('890123', password='Sixth1pass!')
        check('PASSWORD_RESET_REQUIRE_EMAIL refuses code only', status, 400)
        check('  and asks for the email', 'email_address' in body['message'], True)
        status, _ = reset('890123', password='Sixth1pass!', email=owner.email_address)
        check('  with the email it works', status, 200)
        config.password_reset_require_email = False

        # --- input checks ------------------------------------------------
        status, _ = reset('12ab56', email=owner.email_address)
        check('a code that is not 6 digits is refused', status, 400)
        request_code(owner.email_address, '901234')
        status, body = reset('901234', password='weak', email=owner.email_address)
        check('a weak password is refused', status, 400)
        status, _ = reset('901234', password='Seventh1pass!', email=owner.email_address)
        check('  and the code still works after that', status, 200)

        email_rows = TokenVerificationModel.query.filter_by(channel='email').count()
        check('reset codes never use the email-verification channel', email_rows, 0)

    if _failures:
        print(f'\n{len(_failures)} FAILURES: {_failures}')
        return 1
    print('\nALL PASS')
    return 0


if __name__ == '__main__':
    sys.exit(main())
