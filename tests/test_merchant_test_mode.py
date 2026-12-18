"""Merchant test mode: test keys, test charges, simulation, test webhooks.

A test charge must never touch real money: no real transfer settles it, no
wallet pays it, and a live key never sees it. It is settled by simulation,
which tells the shop through its TEST webhook, signed with the test secret.

Run:  ENV=development PYTHONPATH=. python tests/test_merchant_test_mode.py
"""
import os
import sys
import uuid
from datetime import date, datetime, timedelta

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

import src.resources  # noqa: F401,E402  (load order: resources before middlewares)
from src.models import (ChargeModel, CurrencyModel,  # noqa: E402
                        VirtualAccountNumberModel, WalletModel, UserModel, db)
from src.resources.charge import ChargeResource, CheckoutResource  # noqa: E402
from src.resources.merchant import MerchantResource  # noqa: E402
from src.services import checkout  # noqa: E402
from src.utilities import Cryptographer  # noqa: E402


import json  # noqa: E402

from flask import request  # noqa: E402

import src.resources.charge as charge_module  # noqa: E402
from src.auth.merchant_auth import merchant_required  # noqa: E402
from src.models import MerchantModel, WebhookDeliveryModel  # noqa: E402
from src.resources.merchant import (MerchantDashboardResource,  # noqa: E402
                                    MerchantSettingsResource)
from src.services import merchant_webhook  # noqa: E402

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
app = Flask(__name__, template_folder=os.path.join(_ROOT, 'templates'))
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
db.init_app(app)
from src.routes.charge import ChargeBlueprint  # noqa: E402
app.register_blueprint(ChargeBlueprint)

PIN = '123456'
_failures = []
_seq = iter(range(1, 99))

# Webhooks are sent on a thread after the request; here, just record them.
_detached = []
charge_module.run_detached = lambda name, fn, app_, delivery_id: \
    _detached.append(delivery_id)


def check(label, got, want):
    ok = got == want
    if not ok:
        _failures.append(label)
    print(f"{'PASS' if ok else 'FAIL'}  {label:<60} got={got!r} want={want!r}")


def make_user(tag, ngn, balance, with_account=None):
    n = next(_seq)
    user = UserModel(first_name=tag.title(), last_name='Test',
                     email_address=f'{tag}@example.com', username=tag,
                     mobile_number=f'80300000{n:02d}', user_code=f'T{n:03d}',
                     gender='male', date_of_birth=date(1990, 1, 1),
                     customer_code=f'cust_{tag}')
    user.set_password('Abcdef1!x')
    user.set_transaction_pin(PIN)
    db.session.add(user)
    db.session.commit()
    db.session.add(WalletModel(user_id=user.id, currency_id=ngn.id,
                               fund=Cryptographer.encrypt(str(balance)),
                               currency_ticker='ngn', is_active=True))
    db.session.commit()
    if with_account:
        db.session.add(VirtualAccountNumberModel(
            virtual_account_id=f'va-{n}', account_number=with_account,
            reference=f'ref-{n}', account_bank_name='bellbank microfinance bank',
            account_type='static', status='active', customer_code=f'cust_{tag}',
            currency_ticker='NGN', is_active=True, user_id=user.id,
            currency_id=ngn.id))
        db.session.commit()
    return user


def as_owner(user, handler, query=None, **body):
    with app.test_request_context(method='POST', json=body,
                                  query_string=query or {}):
        request.current_user = {'sub': str(user.id)}
        response, status = handler()
        return status, response.get_json()


def with_key(key, handler, body=None, **kwargs):
    with app.test_request_context(method='POST', json=body or {},
                                  headers={'Authorization': f'Bearer {key}'}):
        result = merchant_required(handler)(**kwargs)
        response, status = result
        return status, response.get_json()


def balance(user):
    db.session.expire_all()
    w = WalletModel.query.filter_by(user_id=user.id).first()
    return float(Cryptographer.decrypt(w.fund))


def main():
    with app.app_context():
        db.create_all()
        ngn = CurrencyModel(name='naira', short_code='ngn', country='nigeria')
        db.session.add(ngn)
        db.session.commit()

        owner = make_user('testowner', ngn, 0.00, with_account='1000888222')
        buyer = make_user('testbuyer', ngn, 5000.00)

        # -- A new shop gets live and test keys --------------------------
        with app.test_request_context(json={'business_name': 'Kebi Stores'}):
            request.current_user = {'sub': str(owner.id)}
            r, status = MerchantResource.create()
        data = r.get_json()['data']
        live_sk, test = data['secret_key'], data['test']
        check('shop created', status, 201)
        check('  live keys say live', (data['public_key'][:8], live_sk[:8]),
              ('pk_live_', 'sk_live_'))
        check('  test keys say test',
              (test['public_key'][:8], test['secret_key'][:8]),
              ('pk_test_', 'sk_test_'))
        check('  with a test webhook secret', bool(test['webhook_secret']),
              True)
        test_sk = test['secret_key']

        # -- Keys resolve to their mode ----------------------------------
        mode_of = lambda key: with_key(  # noqa: E731
            key, lambda merchant=None, livemode=None: (
                app.response_class(json.dumps({'live': livemode}),
                                   mimetype='application/json'), 200))
        check('the live key is live', mode_of(live_sk)[1]['live'], True)
        check('the test key is test', mode_of(test_sk)[1]['live'], False)
        check('an unknown test key is refused',
              mode_of('sk_test_nope')[0], 401)

        # -- Test and live charges are kept apart ------------------------
        def create(key, ref, amount='2500.00'):
            return with_key(key, ChargeResource.create,
                            {'reference': ref, 'amount': amount,
                             'callback_url': 'https://shop.example/done'})

        status, tc = create(test_sk, 'ORDER-1')
        check('a test key creates a test charge',
              (status, tc['data']['livemode']), (201, False))
        status, lc = create(live_sk, 'ORDER-1')
        check('the same reference with the live key is a separate charge',
              (status, lc['data']['livemode'],
               lc['data']['charge_code'] != tc['data']['charge_code']),
              (201, True, True))
        test_code, live_code = tc['data']['charge_code'], \
            lc['data']['charge_code']

        status, v = with_key(test_sk, ChargeResource.verify,
                             reference='ORDER-1')
        check('a test key verifies only the test charge',
              v['data']['charge_code'], test_code)
        status, v = with_key(live_sk, ChargeResource.verify,
                             reference='ORDER-1')
        check('a live key verifies only the live charge',
              v['data']['charge_code'], live_code)
        create(test_sk, 'ORDER-ONLY-TEST')
        status, _ = with_key(live_sk, ChargeResource.verify,
                             reference='ORDER-ONLY-TEST')
        check('a live key cannot see a test-only charge', status, 404)

        # -- The test checkout offers no real money ----------------------
        with app.test_request_context():
            r, _ = CheckoutResource.read(charge_code=test_code)
        view = r.get_json()['data']
        check('test checkout shows no account number',
              (view['bank_transfer']['available'],
               view['bank_transfer']['account_number']), (False, None))
        check('  offers no wallet payment', view['wallet']['available'],
              False)
        check('  offers simulation', view['simulate']['available'], True)

        with app.test_request_context():
            page = CheckoutResource.page(charge_code=test_code)
        html = page.get_data(as_text=True)
        check('test checkout page says TEST MODE', 'TEST MODE' in html, True)
        check('  without the real account number', '1000888222' in html,
              False)
        check('  with the simulate buttons',
              ('data-simulate="success"' in html,
               f'data-simulate-url="/checkout/{test_code}/simulate"' in html),
              (True, True))

        with app.test_request_context():
            page = CheckoutResource.page(charge_code=live_code)
        html = page.get_data(as_text=True)
        check('the live checkout page has no test banner or buttons',
              ('TEST MODE' in html, 'data-simulate' in html), (False, False))

        # -- Real money never settles a test charge ----------------------
        with app.test_request_context(json={'transaction_pin': PIN}):
            request.current_user = {'sub': str(buyer.id)}
            r, status = CheckoutResource.pay_with_wallet(
                charge_code=test_code)
        check('a wallet cannot pay a test charge', status, 400)
        check('  and no money moved', (balance(buyer), balance(owner)),
              (5000.0, 0.0))

        create(test_sk, 'ORDER-T-ONLY', '777.00')
        owner_wallet = WalletModel.query.filter_by(user_id=owner.id).first()
        matched = checkout.match_inbound_payment(owner_wallet, 777.00,
                                                 'SESSION-T1')
        check('a real transfer never settles a test charge', matched, None)
        matched = checkout.match_inbound_payment(owner_wallet, 2500.00,
                                                 'SESSION-L1')
        check('  but still settles the matching live charge',
              matched.charge_code if matched else None, live_code)
        db.session.commit()

        # -- Simulating from the shop's server ---------------------------
        status, body = with_key(live_sk, ChargeResource.simulate,
                                {'outcome': 'success'}, reference='ORDER-1')
        check('a live key cannot simulate', status, 403)

        # Point the test webhook somewhere; the live one stays unset.
        status, _ = as_owner(owner, MerchantSettingsResource.update_webhook_url,
                             transaction_pin=PIN, mode='test',
                             webhook_url='https://dev.shop.example/hook')
        check('owner sets a test webhook url', status, 200)

        status, body = with_key(test_sk, ChargeResource.simulate,
                                {'outcome': 'success'}, reference='ORDER-1')
        check('a test key simulates a successful payment',
              (status, body['data']['status'], body['data']['method']),
              (200, 'paid', 'simulated'))
        check('  with a simulated settlement reference',
              body['data']['settlement_reference'].startswith('SIM-'), True)
        check('  and the webhook is queued and sent', len(_detached), 1)

        delivery = WebhookDeliveryModel.query.filter_by(
            id=_detached[0]).first()
        payload = json.loads(delivery.payload)
        check('  to the TEST webhook url', delivery.target_url,
              'https://dev.shop.example/hook')
        check('  marked livemode false', (delivery.livemode,
                                          payload['livemode']), (False, False))

        # Sent signed with the test secret, not the live one.
        sent = {}

        class _Ok:
            status_code = 200

        def fake_post(url, data=None, headers=None, **k):
            sent.update(headers=headers, data=data)
            return _Ok()

        merchant_webhook.requests.post = fake_post
        checkout.webhook_host_is_public = lambda url: True
        merchant_webhook.attempt(delivery.id)
        check('  signed with the test webhook secret',
              sent['headers']['X-Payverve-Signature'],
              merchant_webhook.sign(test['webhook_secret'], sent['data']))

        status, _ = with_key(test_sk, ChargeResource.simulate,
                             {'outcome': 'success'}, reference='ORDER-1')
        check('simulating a paid charge again is refused', status, 409)
        check('  and the buyer and owner wallets never moved',
              (balance(buyer), balance(owner)), (5000.0, 0.0))

        # -- Simulating from the checkout page ---------------------------
        status, fc = create(test_sk, 'ORDER-2', '900.00')
        with app.test_request_context(method='POST',
                                      json={'outcome': 'failure'}):
            r, status = CheckoutResource.simulate(
                charge_code=fc['data']['charge_code'])
        check('the checkout can simulate a failure',
              (status, r.get_json()['data']['status']), (200, 'expired'))

        with app.test_request_context(method='POST',
                                      json={'outcome': 'success'}):
            r, status = CheckoutResource.simulate(charge_code=live_code)
        check('the checkout cannot simulate a live charge', status, 404)

        # -- The dashboard shows one mode at a time ----------------------
        status, d = as_owner(owner, MerchantDashboardResource.charges)
        check('dashboard defaults to live charges',
              ({c['livemode'] for c in d['data']['charges']},
               d['data']['mode']), ({True}, 'live'))
        status, d = as_owner(owner, MerchantDashboardResource.charges,
                             query={'mode': 'test'})
        check('  mode=test shows only test charges',
              ({c['livemode'] for c in d['data']['charges']},
               d['data']['total']), ({False}, 4))
        check('  with test revenue counted apart',
              d['data']['summary']['paid_amount'], '2500.00')
        status, _ = as_owner(owner, MerchantDashboardResource.charges,
                             query={'mode': 'sideways'})
        check('  an unknown mode is refused', status, 400)

        # -- Rotating the test key leaves the live key alone -------------
        status, body = as_owner(owner,
                                MerchantSettingsResource.rotate_secret_key,
                                transaction_pin=PIN, mode='test')
        new_test = body['data']['secret_key']
        check('owner rotates the test key',
              (status, new_test[:8]), (200, 'sk_test_'))
        check('  the old test key stops working', mode_of(test_sk)[0], 401)
        check('  the new one is test', mode_of(new_test)[1]['live'], False)
        check('  the live key still works', mode_of(live_sk)[1]['live'],
              True)

        # -- A shop from before test mode generates its keys -------------
        m = MerchantModel.query.filter_by(user_id=owner.id).first()
        m.test_public_key = m.test_secret_key_hash = None
        m.test_secret_key_preview = m.test_webhook_secret = None
        db.session.commit()
        status, _ = as_owner(owner, MerchantSettingsResource.rotate_secret_key,
                             transaction_pin=PIN, mode='test')
        check('rotating test keys that do not exist is refused', status, 409)
        status, _ = as_owner(owner, MerchantSettingsResource.generate_test_keys,
                             transaction_pin='000000')
        check('generating test keys needs the right pin', status, 400)
        status, body = as_owner(owner,
                                MerchantSettingsResource.generate_test_keys,
                                transaction_pin=PIN)
        check('generating test keys works',
              (status, body['data']['secret_key'][:8]), (200, 'sk_test_'))
        check('  and they work', mode_of(body['data']['secret_key'])[1]['live'],
              False)

        status, profile = as_owner(owner, MerchantResource.read_mine)
        t = profile['data']['test']
        check('profile shows test details but never the secret',
              (t['keys_issued'], 'secret_key' in t,
               t['secret_key_preview'].startswith('...')), (True, False, True))

    print()
    if _failures:
        print(f'{len(_failures)} FAILED: ' + ', '.join(_failures))
        return 1
    print('ALL PASS')
    return 0


if __name__ == '__main__':
    sys.exit(main())
