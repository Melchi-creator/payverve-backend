"""PINs that start with 0, and clients that send PINs as numbers.

The PIN endpoints read their PIN arguments with type=int, so "0123" became 123
and was refused as 3 digits. They now use pin_digits, which keeps a string as
written and reads a number exactly as before.

Run:  ENV=development PYTHONPATH=. python tests/test_pin_leading_zero.py
"""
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

from flask import Flask, request  # noqa: E402
from werkzeug.exceptions import HTTPException  # noqa: E402

import src.resources  # noqa: F401,E402  (load order: resources before middlewares)
from src.models import UserModel, db  # noqa: E402
from src.resources.user import UserResource  # noqa: E402
from src.services.checkout import _check_owner_pin  # noqa: E402
from src.utilities import pin_digits  # noqa: E402

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
app = Flask(__name__, template_folder=os.path.join(_ROOT, 'templates'))
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
db.init_app(app)

_failures = []


def check(label, got, want):
    ok = got == want
    if not ok:
        _failures.append(label)
    print(f"{'PASS' if ok else 'FAIL'}  {label:<60} got={got!r} want={want!r}")


def make_user(tag):
    user = UserModel(first_name=tag.title(), last_name='Owner',
                     email_address=f'{tag}@example.com', username=tag,
                     mobile_number=f'8060000{abs(hash(tag)) % 1000:03d}',
                     user_code=f'S{abs(hash(tag)) % 999:03d}', gender='male',
                     date_of_birth=date(1990, 1, 1), customer_code=f'c_{tag}',
                     email_verified=True, account_active=True)
    user.set_password('Oldpass1!')
    db.session.add(user)
    db.session.commit()
    return user


def call(user, handler, **json):
    with app.test_request_context(method='POST', json=json):
        request.current_user = {'sub': str(user.id)}
        try:
            result = handler(id=user.id)
        except HTTPException as e:  # reqparse refuses a bad argument this way
            return e.code
    response, status = result if isinstance(result, tuple) else (result, result.status_code)
    return status


def pin_ok(user, pin):
    try:
        _check_owner_pin(user, pin)
        return True
    except Exception:
        return False


def main():
    # --- the parser on its own ----------------------------------------------
    check('"0123" keeps its leading zero', pin_digits('0123'), '0123')
    check('a number reads as before', pin_digits(1234), '1234')
    check('spaces around a string are trimmed', pin_digits(' 0123 '), '0123')
    for bad in ('12a4', '', '١٢٣٤', True, 12.5, None):
        try:
            pin_digits(bad)
            got = 'accepted'
        except ValueError:
            got = 'refused'
        check(f'{ascii(bad)} is refused', got, 'refused')

    with app.app_context():
        db.create_all()
        zero = make_user('zero')
        legacy = make_user('legacy')

        # --- transaction pin with a leading zero ----------------------------
        check('create transaction pin "0123"',
              call(zero, UserResource.user_create_transaction_pin, transaction_pin='0123'), 200)
        check('  confirm "0123"',
              call(zero, UserResource.confirm_transaction_pin, transaction_pin='0123'), 200)
        check('  confirm 123 (a number) is wrong',
              call(zero, UserResource.confirm_transaction_pin, transaction_pin=123) != 200, True)
        check('  confirm "123" is wrong',
              call(zero, UserResource.confirm_transaction_pin, transaction_pin='123') != 200, True)
        check('  merchant actions accept "0123"', pin_ok(zero, '0123'), True)
        check('  and refuse "1234"', pin_ok(zero, '1234'), False)

        check('change "0123" to "0456"',
              call(zero, UserResource.user_change_transaction_pin,
                   old_transaction_pin='0123', transaction_pin='0456'), 200)
        check('  the new pin works', pin_ok(zero, '0456'), True)
        check('  the old pin does not', pin_ok(zero, '0123'), False)
        check('a 4-character pin with a letter is refused',
              call(zero, UserResource.confirm_transaction_pin, transaction_pin='04a6'), 400)

        # --- clients that send numbers (today's mobile app) -----------------
        check('create transaction pin 5678 (a number)',
              call(legacy, UserResource.user_create_transaction_pin, transaction_pin=5678), 200)
        check('  confirm 5678 (a number)',
              call(legacy, UserResource.confirm_transaction_pin, transaction_pin=5678), 200)
        check('  confirm "5678" (a string)',
              call(legacy, UserResource.confirm_transaction_pin, transaction_pin='5678'), 200)
        check('  change 5678 to 4321 with numbers',
              call(legacy, UserResource.user_change_transaction_pin,
                   old_transaction_pin=5678, transaction_pin=4321), 200)
        check('  the new pin works as a string', pin_ok(legacy, '4321'), True)

        # --- 6-digit app pin -------------------------------------------------
        check('create auth pin "012345"',
              call(zero, UserResource.user_create_auth_pin, auth_pin='012345'), 200)
        check('  confirm "012345"',
              call(zero, UserResource.confirm_auth_pin, auth_pin='012345'), 200)
        check('  confirm 12345 (a number) is wrong',
              call(zero, UserResource.confirm_auth_pin, auth_pin=12345) != 200, True)
        check('change auth pin "012345" to "098765"',
              call(zero, UserResource.user_change_auth_pin,
                   old_auth_pin='012345', auth_pin='098765'), 200)
        check('  confirm "098765"',
              call(zero, UserResource.confirm_auth_pin, auth_pin='098765'), 200)
        check('create auth pin 654321 (a number)',
              call(legacy, UserResource.user_create_auth_pin, auth_pin=654321), 200)
        check('  confirm 654321 (a number)',
              call(legacy, UserResource.confirm_auth_pin, auth_pin=654321), 200)

    if _failures:
        print(f'\n{len(_failures)} FAILURES: {_failures}')
        return 1
    print('\nALL PASS')
    return 0


if __name__ == '__main__':
    sys.exit(main())
