"""A customer can correct their identity until the BVN check passes, and no further.

The KYC step compares name, date of birth and gender with the BVN record and,
on a mismatch, names the fields that disagree. Nothing let the customer fix
them, so a typo at sign-up was a dead end. PUT /users/<id> could change them --
but at any time, including after the BVN was verified, which would leave the
account disagreeing with the BVN record and the client already at the bank.

Correcting and retrying also needs a limit: the mismatch names the wrong
fields, so unlimited tries walk a stranger's date of birth out of a BVN.

Run:  ENV=development PYTHONPATH=. python tests/test_identity_correction.py
"""
import sys
import uuid
from datetime import date, datetime, timedelta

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
import src.resources.kyc as kyc_module  # noqa: E402
from src.middlewares.identity_helper import BvnCheck  # noqa: E402

# The NIN check is a paid lookup; these tests are about other rules,
# so it always passes here and never reaches the network.
kyc_module.verify_nin_identity = \
    lambda *a, **k: BvnCheck(checked=True, ok=True)
from src.models import KYCModel, UserModel, db  # noqa: E402
from src.resources.kyc import BVN_MAX_FAILURES, KYCResource  # noqa: E402
from src.resources.merchant import MerchantDashboardResource  # noqa: E402
from src.resources.user import UserResource  # noqa: E402

app = Flask(__name__)
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
db.init_app(app)

_failures = []


def check(label, got, want):
    ok = got == want
    if not ok:
        _failures.append(label)
    print(f"{'PASS' if ok else 'FAIL'}  {label:<58} got={got!r} want={want!r}")


def make_user(name, bvn_verified=False):
    user = UserModel(first_name='Vincent', last_name='Edward',
                     email_address=f'{name}@example.com', username=name,
                     mobile_number=f'80{abs(hash(name)) % 1000000000:09d}',
                     user_code=name.upper(), gender='male',
                     date_of_birth=date(1990, 1, 1))
    user.set_password('Abcdef1!x')
    db.session.add(user)
    db.session.commit()
    db.session.add(KYCModel(user_id=user.id, tier=1 if bvn_verified else 0,
                            bvn_present=bvn_verified,
                            full_name_present=True,
                            phone_number_present=True))
    db.session.commit()
    return user


def call(user, fn, body, **kwargs):
    with app.test_request_context(json=body):
        request.current_user = {'sub': str(user.id), 'jti': 'x'}
        result = fn(**kwargs)
    response, status = result if isinstance(result, tuple) else (result, 200)
    return status, response.get_json()


def edit(user, body):
    return call(user, UserResource.update, body, id=user.id)


def submit_bvn(user, bvn='22233344455'):
    return call(user, KYCResource.update, {'bvn': bvn}, id=user.id)


def kyc_of(user):
    db.session.expire_all()
    return KYCModel.query.filter_by(user_id=user.id).first()


def fresh(user):
    db.session.expire_all()
    return db.session.get(UserModel, user.id)


def main():
    real_verify = kyc_module.verify_bvn_identity
    verdict = {'result': None}
    calls = {'n': 0}

    def fake_verify(*a, **k):
        calls['n'] += 1
        return verdict['result']

    kyc_module.verify_bvn_identity = fake_verify

    try:
        with app.app_context():
            db.create_all()

            # -- Before the BVN is verified: details can be corrected. ----
            u = make_user('before')
            status, _ = edit(u, {'first_name': ' Ngozi ', 'middle_name': 'Funmi',
                                 'last_name': 'Adeyemi', 'gender': 'Male',
                                 'date_of_birth': '1997-07-21'})
            check('before bvn: correcting identity is accepted', status, 200)
            u = fresh(u)
            check('  names saved, trimmed',
                  (u.first_name, u.middle_name, u.last_name),
                  ('Ngozi', 'Funmi', 'Adeyemi'))
            check('  gender saved lower-case', u.gender, 'male')
            check('  date of birth saved', u.date_of_birth, date(1997, 7, 21))

            status, body = edit(u, {'first_name': '   '})
            check('a blank first name is refused', status, 400)
            status, body = edit(u, {'date_of_birth': '21/07/1997'})
            check('a malformed date is a 400, not a crash', status, 400)
            under = f'{datetime.now().year - 16}-01-01'
            status, body = edit(u, {'date_of_birth': under})
            check('under 18 is refused, as at sign-up', status, 400)
            status, _ = edit(u, {'gender': 'other'})
            check('an unknown gender is refused', status, 400)
            status, _ = edit(u, {'middle_name': ''})
            check('middle name can be cleared', (status, fresh(u).middle_name),
                  (200, None))

            # -- After the BVN is verified: locked. -----------------------
            v = make_user('after', bvn_verified=True)
            status, body = edit(v, {'first_name': 'Someone'})
            check('after bvn: changing the name is refused', status, 403)
            check('  and says to contact support',
                  'contact support' in body['message'], True)
            check('  name unchanged', fresh(v).first_name, 'Vincent')
            status, _ = edit(v, {'date_of_birth': '1980-02-02'})
            check('after bvn: changing date of birth is refused', status, 403)
            status, _ = edit(v, {'first_name': 'Vincent', 'last_name': 'Edward',
                                 'gender': 'MALE', 'date_of_birth': '1990-01-01'})
            check('after bvn: re-sending unchanged details is fine', status, 200)
            status, _ = edit(v, {'username': 'after-renamed'})
            check('after bvn: non-identity fields still editable', status, 200)

            # -- The attempt limit. ---------------------------------------
            w = make_user('guesser')
            verdict['result'] = BvnCheck(checked=True, ok=False,
                                         mismatches=['date_of_birth'])
            lefts = []
            for _ in range(BVN_MAX_FAILURES):
                status, body = submit_bvn(w)
                lefts.append((status, body['data']['attempts_left']))
            check('each failed check counts down',
                  lefts, [(400, n) for n in range(BVN_MAX_FAILURES - 1, -1, -1)])
            check('  the last one says none are left',
                  'no attempts left' in body['message'], True)

            before = calls['n']
            status, body = submit_bvn(w)
            check('past the limit the bvn step is refused', status, 429)
            check('  without calling the provider', calls['n'], before)
            check('  and nothing is stored', kyc_of(w).bvn_present, False)

            kyc = kyc_of(w)
            kyc.bvn_check_failed_at = datetime.now() - timedelta(hours=25)
            db.session.commit()
            status, body = submit_bvn(w)
            check('after 24 hours the customer may try again',
                  (status, body['data']['attempts_left']),
                  (400, BVN_MAX_FAILURES - 1))

            # An unknown BVN counts the same: probing numbers is guessing.
            x = make_user('prober')
            verdict['result'] = BvnCheck(checked=True, ok=False,
                                         reason='not found', not_found=True)
            status, body = submit_bvn(x, '00000000000')
            check('an unknown bvn counts as a failed check',
                  (status, body['data']['attempts_left']),
                  (400, BVN_MAX_FAILURES - 1))

            # An outage is not the customer's failure.
            y = make_user('outage')
            verdict['result'] = BvnCheck(checked=False,
                                         reason='lookup unavailable')
            submit_bvn(y, '44444444444')
            check('a provider outage does not use an attempt',
                  kyc_of(y).bvn_check_failures, 0)

            # A pass clears the count.
            z = make_user('typo')
            verdict['result'] = BvnCheck(checked=True, ok=False,
                                         mismatches=['first_name'])
            submit_bvn(z, '55555555555')
            submit_bvn(z, '55555555555')
            check('two typos are counted', kyc_of(z).bvn_check_failures, 2)
            verdict['result'] = BvnCheck(checked=True, ok=True)
            status, _ = submit_bvn(z, '55555555555')
            check('then a pass is accepted', status, 200)
            check('  and clears the count',
                  (kyc_of(z).bvn_check_failures, kyc_of(z).bvn_check_failed_at),
                  (0, None))
            check('  and locks the identity',
                  edit(fresh(z), {'last_name': 'Changed'})[0], 403)

            # -- What the dashboard is told. ------------------------------
            status, body = call(fresh(w), MerchantDashboardResource.onboarding, {})
            data = body['data']
            check('onboarding includes the identity to show',
                  (data['first_name'], data['date_of_birth'], data['gender']),
                  ('Vincent', '1990-01-01', 'male'))
            check('  whether it is locked', data['identity_locked'], False)
            check('  and the attempts left',
                  data['kyc']['bvn_attempts_left'], BVN_MAX_FAILURES - 1)
            status, body = call(fresh(z), MerchantDashboardResource.onboarding, {})
            check('a verified customer is shown as locked',
                  body['data']['identity_locked'], True)
    finally:
        kyc_module.verify_bvn_identity = real_verify

    print()
    if _failures:
        print(f'{len(_failures)} FAILED: ' + ', '.join(_failures))
        return 1
    print('ALL PASS')
    return 0


if __name__ == '__main__':
    sys.exit(main())
