"""A BVN that passes its identity check is kept even if the NIN or address fails.

The KYC form sends BVN, NIN and address together, and they were saved together
at the end. A NIN refused as already used, or rejected as malformed, returned
before that save -- throwing away a BVN that had just passed a paid identity
lookup, so the customer's retry paid for the same lookup again.

The NIN is checked against its record too, sharing the BVN's attempt limit,
and a NIN already on file is refused before any paid lookup is made.

And no path may create the bank account without a NIN: BellBank accepts one,
but the account can never receive a transfer and cannot be repaired.

Run:  ENV=development PYTHONPATH=. python tests/test_kyc_partial_save.py
"""
import sys
import uuid
from datetime import date

from sqlalchemy import types as _satypes

_orig_bind_processor = _satypes.Uuid.bind_processor


def _tolerant_bind_processor(self, dialect):
    proc = _orig_bind_processor(self, dialect)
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


_satypes.Uuid.bind_processor = _tolerant_bind_processor

from flask import Flask, request  # noqa: E402

import src.resources  # noqa: F401,E402  (resources before middlewares)
import src.middlewares as middlewares  # noqa: E402
import src.resources.kyc as kyc_module  # noqa: E402
from src.middlewares.identity_helper import BvnCheck  # noqa: E402
from src.models import (CurrencyModel, KYCModel, UserModel,  # noqa: E402
                        VirtualAccountNumberModel, db)
from src.resources.kyc import KYCResource  # noqa: E402
from src.services import registration, virtual_account  # noqa: E402
from src.utilities import (decrypt_identifier, encrypt_identifier,  # noqa: E402
                           hash_identifier)

app = Flask(__name__)
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
db.init_app(app)

BVN = '22233344455'
TAKEN_NIN = '12345678901'
FREE_NIN = '70123456789'
ADDRESS = '12 Broad Street, Ikeja, Lagos'

_failures = []


def check(label, got, want):
    ok = got == want
    if not ok:
        _failures.append(label)
    print(f"{'PASS' if ok else 'FAIL'}  {label:<58} got={got!r} want={want!r}")


def make_user(name, **kyc):
    user = UserModel(first_name='Ngozi', last_name='Adeyemi',
                     email_address=f'{name}@example.com', username=name,
                     mobile_number=f'80{abs(hash(name)) % 1000000000:09d}',
                     user_code=name.upper(), gender='male',
                     date_of_birth=date(1997, 7, 21))
    user.set_password('Abcdef1!x')
    db.session.add(user)
    db.session.commit()
    db.session.add(KYCModel(user_id=user.id, tier=0, full_name_present=True,
                            phone_number_present=True, **kyc))
    db.session.commit()
    return user


def submit(user, body):
    full = {'bvn': None, 'nin': None, 'address': None}
    full.update(body)
    with app.test_request_context(json=body):
        request.current_user = {'sub': str(user.id), 'jti': 'x'}
        result = KYCResource.update(id=user.id, **full)
    response, status = result if isinstance(result, tuple) else (result, 200)
    return status, response.get_json()


def kyc_of(user):
    db.session.expire_all()
    return KYCModel.query.filter_by(user_id=user.id).first()


def main():
    real_verify = kyc_module.verify_bvn_identity
    real_verify_nin = kyc_module.verify_nin_identity
    real_ensure = virtual_account.ensure_ngn_virtual_account
    lookups = {'n': 0}
    provisioned = []

    def passing_verify(*a, **k):
        lookups['n'] += 1
        return BvnCheck(checked=True, ok=True)

    def fake_ensure(user_id):
        provisioned.append(str(user_id))
        return None

    nin_answer = {'result': BvnCheck(checked=True, ok=True)}
    nin_lookups = {'n': 0}

    def nin_verify(*a, **k):
        nin_lookups['n'] += 1
        return nin_answer['result']

    kyc_module.verify_bvn_identity = passing_verify
    kyc_module.verify_nin_identity = nin_verify
    virtual_account.ensure_ngn_virtual_account = fake_ensure

    try:
        with app.app_context():
            db.create_all()

            # Somebody already holds TAKEN_NIN.
            make_user('holder', nin=encrypt_identifier(TAKEN_NIN),
                      nin_hash=hash_identifier(TAKEN_NIN), nin_present=True)

            # -- A refused NIN no longer throws the verified BVN away. ----
            u = make_user('customer')
            status, body = submit(u, {'bvn': BVN, 'nin': TAKEN_NIN,
                                      'address': ADDRESS})
            k = kyc_of(u)
            check('a NIN already in use is refused', status, 409)
            check('  but the BVN that passed is saved',
                  (k.bvn_present, decrypt_identifier(k.bvn), k.tier),
                  (True, BVN, 1))
            check('  the NIN and address are not',
                  (k.nin_present, k.address_present), (False, False))
            check('  and no bank account is attempted', provisioned, [])
            check('  after exactly one identity lookup', lookups['n'], 1)
            check('  and no NIN lookup for a NIN already on file',
                  nin_lookups['n'], 0)

            # The client then sends only what is still missing.
            status, body = submit(u, {'nin': FREE_NIN, 'address': ADDRESS})
            k = kyc_of(u)
            check('the retry with another NIN succeeds', status, 200)
            check('  without a second paid lookup', lookups['n'], 1)
            check('  NIN and address saved, tier 3',
                  (k.nin_present, k.address_present, k.tier), (True, True, 3))
            check('  and the bank account is attempted',
                  provisioned, [str(u.id)])

            check('  the new NIN was checked once', nin_lookups['n'], 1)

            # -- The NIN is checked against its record. -------------------
            n = make_user('nincheck')
            nin_answer['result'] = BvnCheck(checked=True, ok=False,
                                            reason='not found',
                                            not_found=True)
            status, body = submit(n, {'bvn': '55566677788',
                                      'nin': '80123456789',
                                      'address': ADDRESS})
            k = kyc_of(n)
            check('a NIN with no record is refused',
                  (status, body['data']['mismatched_fields']), (400, ['nin']))
            check("  saying it couldn't be found",
                  "couldn't find that nin" in body['message'], True)
            check('  BVN kept, NIN not saved', (k.bvn_present, k.nin_present),
                  (True, False))
            check('  and the failure counts', body['data']['attempts_left'], 4)

            nin_answer['result'] = BvnCheck(checked=True, ok=False,
                                            mismatches=['date_of_birth'])
            status, body = submit(n, {'nin': '80123456780',
                                      'address': ADDRESS})
            check('a NIN whose record disagrees is refused',
                  (status, body['data']['mismatched_fields']),
                  (400, ['date_of_birth']))
            check('  naming the nin record',
                  'does not match your nin record' in body['message'], True)
            check('  and counts against the same limit',
                  body['data']['attempts_left'], 3)

            # Out of attempts: refused before another paid lookup.
            k = kyc_of(n)
            k.bvn_check_failures = 5
            k.save()
            before = nin_lookups['n']
            status, body = submit(n, {'nin': '80123456781',
                                      'address': ADDRESS})
            check('out of attempts: 429', status, 429)
            check('  without another lookup', nin_lookups['n'], before)

            k = kyc_of(n)
            k.bvn_check_failures = 0
            k.save()
            nin_answer['result'] = BvnCheck(checked=True, ok=True)
            status, body = submit(n, {'nin': '80123456782',
                                      'address': ADDRESS})
            check('a NIN that matches is accepted', status, 200)

            # -- A malformed NIN keeps the BVN too. -----------------------
            v = make_user('typo')
            status, body = submit(v, {'bvn': '33344455566', 'nin': '123',
                                      'address': ADDRESS})
            check('a malformed NIN is refused', status, 400)
            check('  but the BVN that passed is saved',
                  kyc_of(v).bvn_present, True)

            # -- No bank account without a NIN, on any path. --------------
            virtual_account.ensure_ngn_virtual_account = real_ensure
            ngn = CurrencyModel(name='naira', short_code='ngn',
                                country='nigeria')
            db.session.add(ngn)
            db.session.commit()

            # An older record: BVN and address, but no NIN.
            w = make_user('legacy', bvn=encrypt_identifier('44455566677'),
                          bvn_hash=hash_identifier('44455566677'),
                          bvn_present=True, address=ADDRESS,
                          address_present=True)
            registration.stage_ngn_wallet(w.id, ngn.id)
            db.session.commit()

            def _no_bank(*a, **k):
                raise AssertionError('BellBank called without a NIN')

            middlewares.BellbankHelper.bellbank_authentication = \
                staticmethod(_no_bank)
            middlewares.BellbankHelper.bellbank_virtual_account = \
                staticmethod(_no_bank)
            try:
                virtual_account.ensure_ngn_virtual_account(w.id)
                check('a record without a NIN is not provisioned',
                      'provisioned', 'RegistrationError')
            except registration.RegistrationError as e:
                check('a record without a NIN is not provisioned',
                      (e.code, 'nin' in e.message), (400, True))
            check('  and no account row was written',
                  VirtualAccountNumberModel.query.filter_by(
                      user_id=w.id).count(), 0)
    finally:
        kyc_module.verify_bvn_identity = real_verify
        kyc_module.verify_nin_identity = real_verify_nin
        virtual_account.ensure_ngn_virtual_account = real_ensure

    print()
    if _failures:
        print(f'{len(_failures)} FAILED: ' + ', '.join(_failures))
        return 1
    print('ALL PASS')
    return 0


if __name__ == '__main__':
    sys.exit(main())
