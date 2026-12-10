"""The business dashboard: onboarding steps and the owner's charge list.

The web dashboard decides which setup step to show from /merchants/me/onboarding
and lists payments from /merchants/me/charges. Both act only on the signed-in
owner's own shop.

Run:  ENV=development PYTHONPATH=. python tests/test_merchant_dashboard.py
"""
import os
import sys
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal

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

import src.resources  # noqa: F401,E402  (load order: resources before middlewares)
from src.utilities import Cryptographer  # noqa: E402
from src.models import (ChargeModel, CurrencyModel, KYCModel,  # noqa: E402
                        MerchantModel, UserModel,
                        VirtualAccountNumberModel, WalletModel, db)
from src.resources.merchant import (MerchantDashboardResource,  # noqa: E402
                                    MerchantResource)

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
app = Flask(__name__, template_folder=os.path.join(_ROOT, 'templates'))
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
db.init_app(app)

PIN = '123456'
_failures = []


def check(label, got, want):
    ok = got == want
    if not ok:
        _failures.append(label)
    print(f"{'PASS' if ok else 'FAIL'}  {label:<56} got={got!r} want={want!r}")


def make_user(tag, ngn, pin=PIN):
    user = UserModel(first_name=tag.title(), last_name='Owner',
                     email_address=f'{tag}@example.com', username=tag,
                     mobile_number=f'8060000{abs(hash(tag)) % 1000:03d}',
                     user_code=f'S{abs(hash(tag)) % 999:03d}', gender='male',
                     date_of_birth=date(1990, 1, 1), customer_code=f'c_{tag}')
    user.set_password('Abcdef1!x')
    if pin:
        user.set_transaction_pin(pin)
    db.session.add(user)
    db.session.commit()
    db.session.add(WalletModel(user_id=user.id, currency_id=ngn.id,
                               fund=Cryptographer.encrypt('0.00'),
                               currency_ticker='ngn', is_active=True))
    db.session.commit()
    return user



def as_owner(user, handler, method='POST', query=None, **json):
    kwargs = {'method': method, 'query_string': query or {}}
    if method != 'GET':
        kwargs['json'] = json
    with app.test_request_context(**kwargs):
        request.current_user = {'sub': str(user.id)}
        response, status = handler()
        return status, response.get_json()


def get(user, handler, **query):
    return as_owner(user, handler, method='GET', query=query)


def add_charge(merchant, ref, amount, status='pending', minutes_left=30):
    now = datetime.now()
    charge = ChargeModel(
        reference=ref, charge_code=f'code_{ref}', amount=Decimal(amount),
        currency_ticker='ngn', status=status,
        expires_at=now + timedelta(minutes=minutes_left),
        paid_at=now if status == 'paid' else None,
        method='transfer' if status == 'paid' else None,
        merchant_id=merchant.id)
    db.session.add(charge)
    db.session.commit()
    return charge


def main():
    with app.app_context():
        db.create_all()
        ngn = CurrencyModel(name='naira', short_code='ngn', country='nigeria')
        db.session.add(ngn)
        db.session.commit()

        owner = make_user('owner', ngn, pin=None)
        db.session.add(KYCModel(user_id=owner.id, full_name_present=True,
                                phone_number_present=True))
        db.session.commit()
        other = make_user('other', ngn)

        # --- onboarding ------------------------------------------------
        status, body = get(owner, MerchantDashboardResource.onboarding)
        data = body['data']
        check('a brand-new owner can read onboarding', status, 200)
        check('  no pin yet', data['transaction_pin_set'], False)
        check('  kyc not complete', data['kyc_complete'], False)
        check('  no shop yet', data['merchant_created'], False)
        check('  not ready to be paid', data['ready_to_accept_payments'],
              False)
        check('  the pin hash is never in the response',
              any('pin' in k and k != 'transaction_pin_set' for k in data),
              False)

        owner.set_transaction_pin('1234')
        kyc = KYCModel.query.filter_by(user_id=owner.id).one()
        kyc.bvn_present = kyc.nin_present = kyc.address_present = True
        db.session.add(VirtualAccountNumberModel(
            virtual_account_id='va1', account_number='0123456789',
            reference='r1', account_bank_name='BellBank',
            customer_code='c_owner', user_id=owner.id, currency_id=ngn.id))
        db.session.commit()
        status, body = as_owner(owner, MerchantResource.create,
                                business_name='Kebi Stores')
        check('shop registered', status, 201)

        status, body = get(owner, MerchantDashboardResource.onboarding)
        data = body['data']
        check('pin is now reported set', data['transaction_pin_set'], True)
        check('kyc reported complete', data['kyc_complete'], True)
        check('shop reported with its name',
              (data['merchant_created'], data['business_name']),
              (True, 'Kebi Stores'))
        check('ready to accept payments', data['ready_to_accept_payments'],
              True)

        # --- charges ---------------------------------------------------
        status, body = get(other, MerchantDashboardResource.charges)
        check('someone without a shop gets 404', status, 404)

        merchant = MerchantModel.query.filter_by(user_id=owner.id).one()
        add_charge(merchant, 'ord-1', '1500.00', status='paid')
        add_charge(merchant, 'ord-2', '2500.50', status='paid')
        add_charge(merchant, 'ord-3', '700.00')
        add_charge(merchant, 'ord-4', '900.00', minutes_left=-5)

        # A charge on another shop must never appear in this owner's list.
        status, body = as_owner(other, MerchantResource.create,
                                business_name='Other Shop')
        other_shop = MerchantModel.query.filter_by(user_id=other.id).one()
        add_charge(other_shop, 'theirs', '99999.00', status='paid')

        status, body = get(owner, MerchantDashboardResource.charges)
        data = body['data']
        refs = sorted(c['reference'] for c in data['charges'])
        check('owner lists only their own charges', refs,
              ['ord-1', 'ord-2', 'ord-3', 'ord-4'])
        check('  total counts them', data['total'], 4)
        check('  paid summary sums only paid charges',
              (data['summary']['paid_count'],
               Decimal(data['summary']['paid_amount'])),
              (2, Decimal('4000.50')))
        by_ref = {c['reference']: c for c in data['charges']}
        check('  a pending charge past its window shows expired',
              by_ref['ord-4']['status'], 'expired')

        for wanted, expect in (('paid', ['ord-1', 'ord-2']),
                               ('pending', ['ord-3']),
                               ('expired', ['ord-4'])):
            status, body = get(owner, MerchantDashboardResource.charges,
                               status=wanted)
            check(f'filter status={wanted}',
                  sorted(c['reference'] for c in body['data']['charges']),
                  expect)

        status, body = get(owner, MerchantDashboardResource.charges,
                           status='refunded')
        check('an unknown status is refused', status, 400)

        status, body = get(owner, MerchantDashboardResource.charges,
                           page='2', per_page='3')
        check('paging returns the remainder',
              (len(body['data']['charges']), body['data']['page']), (1, 2))

        status, body = get(owner, MerchantDashboardResource.charges,
                           per_page='5000')
        check('per_page is capped', body['data']['per_page'], 100)

        status, body = get(owner, MerchantDashboardResource.charges,
                           page='abc')
        check('a non-number page is refused', status, 400)

    if _failures:
        print(f'\n{len(_failures)} FAILURES: {_failures}')
        return 1
    print('\nALL PASS')
    return 0


if __name__ == '__main__':
    sys.exit(main())
