"""Staff repair of a customer whose identity was entered wrongly.

Covers: customers cannot reach the endpoints; search; the detail view never
shows a full BVN or NIN; identity corrections are validated and audited; the
bank-account check classifies BellBank's answers; and recreating an account
replaces the number only when BellBank issues a new one, leaving everything as
it was when it does not.

BellBank is faked: nothing here calls the bank.

Run:  ENV=development PYTHONPATH=. python tests/test_admin_identity_repair.py
"""
import json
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

import src.resources  # noqa: F401,E402  (load order: resources before middlewares)
from src.auth import admin_required  # noqa: E402
from src.middlewares import BellbankHelper  # noqa: E402
from src.models import (AdminAuditLogModel, AdminModel,  # noqa: E402
                        AdminRoleModel, CurrencyModel, KYCModel, UserModel,
                        VirtualAccountNumberModel, WalletModel, db)
from src.resources import AdminCustomerResource as R  # noqa: E402
from src.resources.merchant import MerchantDashboardResource  # noqa: E402
from src.services import account_health  # noqa: E402
from src.utilities import (Cryptographer, encrypt_identifier,  # noqa: E402
                           hash_identifier)

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
app = Flask(__name__, template_folder=os.path.join(_ROOT, 'templates'))
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
db.init_app(app)

_failures = []
REASON = 'Name and DOB did not match BVN, confirmed by customer'


def check(label, got, want):
    ok = got == want
    if not ok:
        _failures.append(label)
    print(f"{'PASS' if ok else 'FAIL'}  {label:<62} got={got!r} want={want!r}")


class FakeResponse:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


class FakeBank:
    """What BellBank would answer. Tests change these between calls."""
    next_account = '1000999001'
    create_status = 200
    existing_client = None
    enquiry = (200, {'data': {'accountName': 'ADA OBI'}})
    created = []

    @classmethod
    def install(cls):
        BellbankHelper.bellbank_authentication = staticmethod(lambda m: 'tok')
        BellbankHelper.list_bell_ngn_banks = staticmethod(
            lambda: FakeResponse(200, {'data': [
                {'bankName': 'Access Bank', 'bankCode': '000014'},
                {'bankName': 'BELLBANK Microfinance Bank',
                 'bankCode': '090999'}]}))
        BellbankHelper.bell_resolve_account_number = staticmethod(
            lambda acct, code, tok: FakeResponse(*cls.enquiry))

        def create(**kw):
            cls.created.append(kw)
            if cls.create_status != 200:
                return FakeResponse(cls.create_status,
                                    {'message': 'client already exists'})
            return FakeResponse(200, {'data': {
                'accountNumber': cls.next_account,
                'externalReference': f'ref-{cls.next_account}',
                'id': f'id-{cls.next_account}',
                'bankName': 'BlocMFB'}})

        BellbankHelper.bellbank_virtual_account = staticmethod(create)
        BellbankHelper.find_individual_client = staticmethod(
            lambda tok, bvn, email, **kw: cls.existing_client)


def as_caller(subject, handler, method='GET', json_body=None, args=None,
              **kwargs):
    with app.test_request_context(method=method, json=json_body,
                                  query_string=args or {}):
        request.current_user = {'sub': str(subject)}
        result = handler(**kwargs)
    response, status = result if isinstance(result, tuple) else (
        result, result.status_code)
    return status, response.get_json()


def setup():
    role = AdminRoleModel(role='support')
    db.session.add(role)
    db.session.commit()
    admin = AdminModel(first_name='Sam', last_name='Staff',
                       email_address='sam@payverve.test',
                       mobile_number='8000000001', gender='male',
                       date_of_birth=date(1985, 1, 1), admin_role_id=role.id,
                       email_verified=True, account_active=True)
    admin.set_password('Staffpass1!')
    ngn = CurrencyModel(name='Naira', short_code='ngn', country='Nigeria')
    db.session.add_all([admin, ngn])
    db.session.commit()

    user = UserModel(first_name='Ada', last_name='Obi',
                     email_address='ada@kebistores.com', username='adaobi',
                     mobile_number='8061234567', user_code='S123',
                     gender='male', date_of_birth=date(1990, 5, 4),
                     customer_code='c_ada', email_verified=True,
                     account_active=True)
    user.set_password('Oldpass1!')
    other = UserModel(first_name='Bola', last_name='Ade',
                      email_address='bola@example.com', username='bola',
                      mobile_number='8069999999', user_code='S124',
                      gender='female', date_of_birth=date(1992, 2, 2),
                      customer_code='c_bola', email_verified=True,
                      account_active=True)
    other.set_password('Oldpass1!')
    db.session.add_all([user, other])
    db.session.commit()

    db.session.add_all([
        KYCModel(user_id=user.id, bvn=encrypt_identifier('22233344455'),
                 bvn_hash=hash_identifier('22233344455'),
                 nin=encrypt_identifier('11122233344'),
                 nin_hash=hash_identifier('11122233344'),
                 address='12 Allen Avenue, Ikeja, Lagos', bvn_present=True,
                 nin_present=True, address_present=True),
        KYCModel(user_id=other.id, nin=encrypt_identifier('99988877766'),
                 nin_hash=hash_identifier('99988877766'), nin_present=True),
        WalletModel(user_id=user.id, currency_id=ngn.id,
                    fund=Cryptographer.encrypt('0.00'),
                    currency_ticker='ngn', is_active=True),
        VirtualAccountNumberModel(
            virtual_account_id='id-1000170930', account_number='1000170930',
            reference='ref-1000170930',
            account_bank_name='bellbank microfinance bank',
            account_type='static', status='active', customer_code='c_ada',
            currency_ticker='NGN', is_active=True, user_id=user.id,
            currency_id=ngn.id),
    ])
    db.session.commit()
    return admin, user, other


def main():
    FakeBank.install()

    with app.app_context():
        db.create_all()
        admin, user, other = setup()
        A, U = admin.id, user.id

        # --- only admins ------------------------------------------------------
        status, _ = as_caller(U, admin_required(R.search), args={'q': 'ada'})
        check('a customer gets 404 from staff search', status, 404)
        status, _ = as_caller(
            U, admin_required(R.update_identity), method='PUT',
            json_body={'first_name': 'X', 'reason': REASON}, id=U)
        check('a customer gets 404 from identity update', status, 404)
        check('  and nothing changed', UserModel.query.get(U).first_name,
              'Ada')

        # --- search -----------------------------------------------------------
        status, body = as_caller(A, admin_required(R.search),
                                 args={'q': 'kebistores'})
        check('search by email finds the customer',
              [c['email_address'] for c in body['data']],
              ['ada@kebistores.com'])
        status, body = as_caller(A, R.search, args={'q': '1000170930'})
        check('search by account number finds them',
              [c['id'] for c in body['data']], [str(U)])
        status, body = as_caller(A, R.search, args={'q': 'ada obi'})
        check('search by full name finds them', len(body['data']), 1)
        status, _ = as_caller(A, R.search, args={'q': 'ad'})
        check('a 2-character search is refused', status, 400)

        # --- detail never shows full identifiers -------------------------------
        status, body = as_caller(A, R.read_one, id=U)
        data = body['data']
        check('detail shows BVN last 4 only', data['kyc']['bvn_last4'],
              '4455')
        check('detail shows NIN last 4 only', data['kyc']['nin_last4'],
              '3344')
        check('  no full BVN anywhere in the response',
              '22233344455' in json.dumps(body), False)
        check('  no full NIN anywhere in the response',
              '11122233344' in json.dumps(body), False)
        check('detail shows the account number',
              data['bank_account']['account_number'], '1000170930')

        # --- identity update ----------------------------------------------------
        status, body = as_caller(A, R.update_identity, method='PUT',
                                 json_body={'gender': 'female'}, id=U)
        check('an update without a reason is refused', status, 400)
        status, body = as_caller(A, R.update_identity, method='PUT',
                                 json_body={'date_of_birth': '05/04/1990',
                                            'reason': REASON}, id=U)
        check('a badly formatted date is refused', status, 400)
        status, body = as_caller(A, R.update_identity, method='PUT',
                                 json_body={'date_of_birth': '2015-01-01',
                                            'reason': REASON}, id=U)
        check('an under-18 date is refused', status, 400)
        status, body = as_caller(A, R.update_identity, method='PUT',
                                 json_body={'first_name': 'Ad4',
                                            'reason': REASON}, id=U)
        check('a name with a digit is refused', status, 400)
        status, body = as_caller(A, R.update_identity, method='PUT',
                                 json_body={'nin': '99988877766',
                                            'reason': REASON}, id=U)
        check("another customer's NIN is refused", status, 409)
        status, body = as_caller(A, R.update_identity, method='PUT',
                                 json_body={'gender': 'male',
                                            'reason': REASON}, id=U)
        check('sending only unchanged values is refused', status, 400)
        check('  and logged nothing', AdminAuditLogModel.query.count(), 0)

        status, body = as_caller(A, R.update_identity, method='PUT',
                                 json_body={'first_name': ' Adaeze ',
                                            'middle_name': 'Chioma',
                                            'date_of_birth': '1990-04-05',
                                            'gender': 'female',
                                            'nin': '12345678901',
                                            'reason': REASON}, id=U)
        check('a valid correction is saved', status, 200)
        check('  changed fields are reported', body['data']['changed'],
              ['date_of_birth', 'first_name', 'gender', 'middle_name', 'nin'])
        u = UserModel.query.get(U)
        check('  first name is trimmed and saved', u.first_name, 'Adaeze')
        check('  date of birth saved', u.date_of_birth.isoformat()[:10],
              '1990-04-05')
        check('  gender saved', u.gender, 'female')
        kyc = KYCModel.query.filter_by(user_id=U).first()
        check('  new NIN stored as its hash',
              kyc.nin_hash, hash_identifier('12345678901'))
        log = AdminAuditLogModel.query.one()
        check('  one audit entry, by this admin',
              (log.action, str(log.admin_id)),
              ('identity.update', str(A)))
        check('  the audit entry never holds the full NIN',
              '12345678901' in log.changes, False)
        check('  the audit entry records the old date of birth',
              json.loads(log.changes)['date_of_birth']['from'], '1990-05-04')

        # --- bank account check ----------------------------------------------
        FakeBank.enquiry = (400, {'message': "Recipient's KYC verification "
                                             "incomplete"})
        status, body = as_caller(A, R.check_account, method='POST', id=U)
        check('KYC-incomplete is recognised', body['data']['status'],
              'kyc_incomplete')
        FakeBank.enquiry = (200, {'data': {'accountName': 'ADAEZE OBI'}})
        status, body = as_caller(A, R.check_account, method='POST', id=U)
        check('a working account reports ok', body['data']['status'], 'ok')
        check('  with the name the bank shows', body['data']['account_name'],
              'ADAEZE OBI')
        FakeBank.enquiry = (404, {'message': 'account not found'})
        status, body = as_caller(A, R.check_account, method='POST', id=U)
        check('another refusal reports unavailable', body['data']['status'],
              'unavailable')

        # --- recreate ---------------------------------------------------------
        status, body = as_caller(A, R.recreate_account, method='POST',
                                 json_body={'confirm_account_number':
                                            '1000170931', 'reason': REASON},
                                 id=U)
        check('a wrong confirmation number is refused', status, 400)

        # BellBank has not deleted the client yet: create fails and the
        # lookup hands back the old account.
        FakeBank.create_status = 409
        FakeBank.existing_client = {'accountNumber': '1000170930',
                                    'externalReference': 'ref-1000170930',
                                    'id': 'id-1000170930'}
        status, body = as_caller(A, R.recreate_account, method='POST',
                                 json_body={'confirm_account_number':
                                            '1000170930', 'reason': REASON},
                                 id=U)
        check('same account back from BellBank is refused', status, 409)
        check('  the old account is still there',
              VirtualAccountNumberModel.query.filter_by(user_id=U)
              .one().account_number, '1000170930')
        check('  and nothing was logged',
              AdminAuditLogModel.query.filter_by(
                  action='bank_account.recreate').count(), 0)

        # BellBank refuses outright.
        FakeBank.existing_client = None
        status, body = as_caller(A, R.recreate_account, method='POST',
                                 json_body={'confirm_account_number':
                                            '1000170930', 'reason': REASON},
                                 id=U)
        check('a bank refusal is reported', status, 409)
        check('  the old account is still there',
              VirtualAccountNumberModel.query.filter_by(user_id=U).count(), 1)

        # BellBank deleted the old client: a new account is issued.
        FakeBank.create_status = 200
        FakeBank.created.clear()
        status, body = as_caller(A, R.recreate_account, method='POST',
                                 json_body={'confirm_account_number':
                                            '1000170930', 'reason': REASON},
                                 id=U)
        check('recreate succeeds once BellBank issues a new number', status,
              200)
        check('  returns the new number', body['data']['account_number'],
              '1000999001')
        sent = FakeBank.created[-1]
        check('  the corrected details were sent to the bank',
              (sent['first_name'], sent['middle_name'], sent['gender'],
               str(sent['date_of_birth'])[:10], sent['nin']),
              ('Adaeze', 'Chioma', 'female', '1990-04-05', '12345678901'))
        rows = VirtualAccountNumberModel.query.filter_by(user_id=U).all()
        check('  exactly one account number remains',
              [r.account_number for r in rows], ['1000999001'])
        log = AdminAuditLogModel.query.filter_by(
            action='bank_account.recreate').one()
        changes = json.loads(log.changes)
        check('  the old number is kept in the audit log',
              changes['account_number'],
              {'from': '1000170930', 'to': '1000999001'})

        # --- the owner's own check -------------------------------------------
        account_health._cache.clear()
        FakeBank.enquiry = (400, {'message': "Recipient's KYC verification "
                                             "incomplete"})
        status, body = as_caller(U, MerchantDashboardResource.receiving)
        check("owner sees their account can't receive",
              body['data']['status'], 'kyc_incomplete')
        FakeBank.enquiry = (200, {'data': {'accountName': 'ADAEZE OBI'}})
        status, body = as_caller(U, MerchantDashboardResource.receiving)
        check('  the answer is cached for a while', body['data']['status'],
              'kyc_incomplete')
        status, body = as_caller(other.id,
                                 MerchantDashboardResource.receiving)
        check('an owner with no account gets no_account',
              body['data']['status'], 'no_account')

    if _failures:
        print(f'\n{len(_failures)} FAILURES: {_failures}')
        return 1
    print('\nALL PASS')
    return 0


if __name__ == '__main__':
    sys.exit(main())
