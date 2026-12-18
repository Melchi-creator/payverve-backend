"""A customer's details must agree with their BVN before KYC accepts them.

Nothing checked these. Registration stored whatever was typed -- the only
validation was that the date of birth implied eighteen or over -- and KYC
handed the result to BellBank, which runs the BVN check itself when it creates
the client. A mismatch therefore appeared as "Recipient's KYC verification
incomplete" on a failed inbound transfer, after the client already existed, and
BellBank cannot correct one: the client has to be deleted and recreated.

One real account reached that state with gender wrong, a date of birth sixteen
years out, and a NIN that was never sent at all.

Run:  ENV=development PYTHONPATH=. python tests/test_bvn_identity_check.py
"""
import sys
from datetime import date

import src.resources  # noqa: F401  (import order: resources before middlewares)
from src.middlewares import identity_helper as ih

LOOKUP = ih.lookup_bvn  # the real one, before tests swap in fakes

_failures = []


def check(label, got, want):
    ok = got == want
    if not ok:
        _failures.append(label)
    print(f"{'PASS' if ok else 'FAIL'}  {label:<52} got={got!r} want={want!r}")


# What the provider holds against the BVN under test.
HELD = {
    'first_name': 'OGONNAYA',
    'last_name': 'AJA',
    'middle_name': 'EDWARD',
    'date_of_birth': date(1984, 4, 4),
    'gender': 'male',
}


def main():
    ih.is_configured = lambda: True
    ih.lookup_bvn = lambda bvn: dict(HELD)

    # The details that actually matched.
    r = ih.verify_bvn_identity('22222222222', first_name='Ogonnaya',
                               last_name='Aja', date_of_birth=date(1984, 4, 4),
                               gender='male')
    check('matching details pass', (r.checked, r.ok), (True, True))

    # The three that were wrong on the real account.
    r = ih.verify_bvn_identity('22222222222', first_name='Ogonnaya',
                               last_name='Aja', date_of_birth=date(2000, 1, 20),
                               gender='female')
    check('the real mismatch is caught', r.ok, False)
    check('  and names both wrong fields',
          sorted(r.mismatches), ['date_of_birth', 'gender'])

    # Formatting differences are not mismatches.
    r = ih.verify_bvn_identity('22222222222', first_name='  ogonnaya ',
                               last_name="A'ja", date_of_birth='1984-04-04',
                               gender='Male')
    check('case, spacing and punctuation are tolerated', r.ok, True)
    check('  as are provider date strings and M/Male',
          r.mismatches, [])

    # A record whose first name carries the middle name too.
    ih.lookup_bvn = lambda bvn: dict(HELD, first_name='OGONNAYA EDWARD')
    r = ih.verify_bvn_identity('22222222222', first_name='Ogonnaya',
                               last_name='Aja', date_of_birth=date(1984, 4, 4),
                               gender='male')
    check('a combined first/middle name still matches', r.ok, True)
    ih.lookup_bvn = lambda bvn: dict(HELD)

    # A wrong surname is caught.
    r = ih.verify_bvn_identity('22222222222', first_name='Ogonnaya',
                               last_name='Okafor', date_of_birth=date(1984, 4, 4),
                               gender='male')
    check('a wrong surname is caught', r.mismatches, ['last_name'])

    # Unavailable is not a pass. `checked` is what the caller must read.
    ih.lookup_bvn = lambda bvn: None
    r = ih.verify_bvn_identity('22222222222', first_name='Ogonnaya',
                               last_name='Aja')
    check('a failed lookup reports checked=False', r.checked, False)
    check('  so KYC does not treat it as verified', (r.checked and r.ok), False)

    ih.is_configured = lambda: False
    r = ih.verify_bvn_identity('22222222222', first_name='Ogonnaya')
    check('unconfigured reports checked=False', r.checked, False)

    # The endpoint must not become a BVN lookup service: a mismatch may say
    # which fields disagree and never what the record holds.
    ih.is_configured = lambda: True
    ih.lookup_bvn = lambda bvn: dict(HELD)
    r = ih.verify_bvn_identity('22222222222', first_name='Wrong',
                               last_name='Person', date_of_birth=date(1999, 9, 9),
                               gender='female')
    leaked = [v for v in ('OGONNAYA', 'AJA', 'EDWARD', '1984', 'male')
              if any(v.lower() in str(m).lower() for m in r.mismatches)]
    check('mismatches name fields only, never held values', leaked, [])
    check('  and all four are reported', len(r.mismatches), 4)

    # A BVN the provider has no record of is a definite "no", not an outage.
    ih.lookup_bvn = lambda bvn: ih.BVN_NOT_FOUND
    r = ih.verify_bvn_identity('12345678901', first_name='Ogonnaya',
                               last_name='Aja')
    check('an unknown BVN is reported as not found', r.not_found, True)
    check('  and as checked, not skipped', r.checked, True)
    check('  and not ok', r.ok, False)

    # How lookup_bvn reads Dojah's HTTP answers.
    import config as _config
    import requests as _requests
    real_get = _requests.get
    real_post = _requests.post
    real_provider = getattr(_config, 'identity_provider', None)
    _config.identity_provider = 'dojah'
    real_lookup = LOOKUP

    class _Resp:
        def __init__(self, status, body):
            self.status_code = status
            self._body = body

        def json(self):
            return self._body

    ih.lookup_bvn = real_lookup
    try:
        _requests.get = lambda *a, **k: _Resp(404, {'error': 'Invalid BVN'})
        check('HTTP 404 "Invalid BVN" means not found',
              ih.lookup_bvn('12345678901') is ih.BVN_NOT_FOUND, True)
        _requests.get = lambda *a, **k: _Resp(500, {'error': 'boom'})
        check('HTTP 500 means no answer, not "not found"',
              ih.lookup_bvn('12345678901'), None)
        r = ih.verify_bvn_identity('12345678901', first_name='Ogonnaya')
        check('  so an outage still skips the check', (r.checked, r.not_found),
              (False, False))

        def _down(*a, **k):
            raise _requests.ConnectionError('unreachable')
        _requests.get = _down
        check('a connection failure means no answer',
              ih.lookup_bvn('12345678901'), None)
    finally:
        _requests.get = real_get

    # How lookup_bvn reads IDCheck's HTTP answers. IDCheck is POST with the
    # key as a Bearer token -- not the `apiKey` header its docs describe.
    _config.identity_provider = 'idcheck'
    seen = {}

    def _post(answer):
        def fake(url, json=None, headers=None, **k):
            seen.update(url=url, json=json, headers=headers)
            return answer
        return fake

    try:
        _config.idcheck_api_key = 'test-key'
        _config.idcheck_base_url = 'https://api.idcheck.ng'
        # Shapes below are copied from real sandbox answers (Dec 2026).
        _requests.post = _post(_Resp(200, {'success': True, 'error': None,
            'data': {'verdict': 'MATCH', 'api_type': 'bvn.advance',
                     'environment': 'sandbox',
                     'data': {'bvn': '22222222222', 'first_name': 'Ogonnaya',
                              'last_name': 'Aja', 'middle_name': 'Edward',
                              'date_of_birth': '1984-04-04',
                              'gender': 'MALE'}}}))
        rec = ih.lookup_bvn('22222222222')
        check('idcheck: record is read from data.data', rec,
              {**HELD, 'first_name': 'Ogonnaya', 'last_name': 'Aja',
               'middle_name': 'Edward'})
        check('  sent to the bvn/advance endpoint', seen['url'],
              'https://api.idcheck.ng/v1/identity/bvn/advance')
        check('  as a json body', seen['json'], {'bvn': '22222222222'})
        check('  with a Bearer key', seen['headers'].get('Authorization'),
              'Bearer test-key')
        check('  and an Idempotency-Key',
              bool(seen['headers'].get('Idempotency-Key')), True)

        _requests.post = _post(_Resp(200, {'success': True, 'error': None,
            'data': {'verdict': 'MISMATCH', 'api_type': 'bvn.advance'}}))
        check('idcheck: verdict MISMATCH with no record means not found',
              ih.lookup_bvn('00000000000') is ih.BVN_NOT_FOUND, True)

        _requests.post = _post(_Resp(404, {'success': False, 'data': None,
            'error': {'code': 'SYS_003', 'name': 'NotFound',
                      'message': 'No handler for POST /v1/x'}}))
        check('idcheck: an unknown ROUTE is not "bvn not found"',
              ih.lookup_bvn('12345678901'), None)

        _requests.post = _post(_Resp(404, {'success': False, 'data': None,
            'error': {'code': 'VER_001', 'name': 'RecordNotFound'}}))
        check('idcheck: a VER_ not-found error means not found',
              ih.lookup_bvn('12345678901') is ih.BVN_NOT_FOUND, True)

        _requests.post = _post(_Resp(401, {'success': False, 'data': None,
            'error': {'code': 'AUTH_001', 'name': 'InvalidApiKey'}}))
        check('idcheck: a bad key means no answer, not "not found"',
              ih.lookup_bvn('12345678901'), None)

        _requests.post = _post(_Resp(200, {'success': True,
            'data': {'verdict': 'MATCH'}}))
        check('idcheck: MATCH without a record means no answer',
              ih.lookup_bvn('12345678901'), None)

        def _down(*a, **k):
            raise _requests.ConnectionError('unreachable')
        _requests.post = _down
        check('idcheck: a connection failure means no answer',
              ih.lookup_bvn('12345678901'), None)

        # -- NIN: same provider, same answers, its own endpoint. ----------
        nin_record = {'verdict': 'MATCH', 'api_type': 'nin.advance',
                      'data': {'nin': '70123456789', 'first_name': 'Ifeoma',
                               'last_name': 'Eze', 'middle_name': '',
                               'date_of_birth': '1981-10-26',
                               'gender': 'MALE'}}
        _requests.post = _post(_Resp(200, {'success': True, 'error': None,
                                           'data': nin_record}))
        rec = ih.lookup_nin('70123456789')
        check('idcheck nin: sent to the nin/advance endpoint', seen['url'],
              'https://api.idcheck.ng/v1/identity/nin/advance')
        check('  as {"nin": ...}', seen['json'], {'nin': '70123456789'})
        check('  record read', (rec['first_name'], rec['date_of_birth']),
              ('Ifeoma', date(1981, 10, 26)))

        _requests.post = _post(_Resp(404, {'success': False, 'data': None,
            'error': {'code': 'VER_001', 'name': 'RecordNotFound'}}))
        check('idcheck nin: live RecordNotFound means not found',
              ih.lookup_nin('12345678901') is ih.NOT_FOUND, True)

        _requests.post = _post(_Resp(200, {'success': True, 'error': None,
            'data': {'verdict': 'MISMATCH', 'api_type': 'nin.advance'}}))
        check('idcheck nin: sandbox MISMATCH with no record is not found',
              ih.lookup_nin('00000000000') is ih.NOT_FOUND, True)

        # Matching details pass with any key.
        _requests.post = _post(_Resp(200, {'success': True, 'error': None,
                                           'data': nin_record}))
        _config.idcheck_api_key = 'sk_live_x'
        ok = ih.verify_nin_identity('70123456789', first_name='Ifeoma',
                                    last_name='Eze',
                                    date_of_birth=date(1981, 10, 26),
                                    gender='male')
        check('verify nin: matching details pass', (ok.checked, ok.ok),
              (True, True))

        # Wrong details: refused with a live key...
        wrong = dict(first_name='Ngozi', last_name='Adeyemi',
                     date_of_birth=date(1997, 7, 21), gender='male')
        live = ih.verify_nin_identity('70123456789', **wrong)
        check('verify nin: live key refuses a mismatch',
              (live.checked, live.ok, live.mismatches),
              (True, False, ['first_name', 'last_name', 'date_of_birth']))

        # ...allowed with a sandbox key, whose records are invented.
        _config.idcheck_api_key = 'sk_test_x'
        sandbox = ih.verify_nin_identity('70123456789', **wrong)
        check('verify nin: sandbox key allows a mismatch',
              (sandbox.checked, sandbox.ok, sandbox.reason),
              (True, True, 'sandbox'))

        # But a NIN with no record is refused even in the sandbox.
        _requests.post = _post(_Resp(200, {'success': True, 'error': None,
            'data': {'verdict': 'MISMATCH', 'api_type': 'nin.advance'}}))
        gone = ih.verify_nin_identity('00000000000', **wrong)
        check('verify nin: sandbox key still refuses an unknown nin',
              (gone.ok, gone.not_found), (False, True))

        # The BVN check is not relaxed by a sandbox key.
        _requests.post = _post(_Resp(200, {'success': True, 'error': None,
            'data': {**nin_record, 'api_type': 'bvn.advance'}}))
        bvn = ih.verify_bvn_identity('22233344455', **wrong)
        check('verify bvn: sandbox key does not relax the bvn check',
              bvn.ok, False)
    finally:
        _requests.post = real_post
        _config.identity_provider = real_provider

    print()
    if _failures:
        print(f'{len(_failures)} FAILED: ' + ', '.join(_failures))
        return 1
    print('ALL PASS')
    return 0


if __name__ == '__main__':
    sys.exit(main())
