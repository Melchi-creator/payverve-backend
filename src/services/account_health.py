"""Can a customer's BellBank account actually receive money?

An account can exist and still refuse every transfer. BellBank creates the
client first and checks the identity afterwards; when the name, date of birth,
gender or NIN disagree with the BVN record it keeps the account but answers
every name enquiry with "Recipient's KYC verification incomplete". Other banks
run that name enquiry before sending, so the customer simply cannot be paid,
and nothing on our side noticed.

This runs the same name enquiry a paying bank would and reports what it said.
It never changes anything. Results are cached briefly so a dashboard that asks
on every load does not turn into a stream of calls to the bank.
"""
import time
from hmac import compare_digest

CACHE_SECONDS = 15 * 60
BANK_CODE_CACHE_SECONDS = 24 * 60 * 60

OK = 'ok'
KYC_INCOMPLETE = 'kyc_incomplete'
UNAVAILABLE = 'unavailable'
UNKNOWN = 'unknown'

_cache = {}
_bank_code = {'value': None, 'at': 0.0}


def forget(account_number):
    """Drop a cached answer, e.g. after the account was replaced."""
    _cache.pop(str(account_number), None)


def _bellbank_code(helper):
    """BellBank's own code in its bank list, looked up rather than guessed."""
    now = time.time()
    if _bank_code['value'] and now - _bank_code['at'] < BANK_CODE_CACHE_SECONDS:
        return _bank_code['value']

    response = helper.list_bell_ngn_banks()
    if response is None or not compare_digest(
            str(getattr(response, 'status_code', '')), '200'):
        return None

    try:
        banks = response.json().get('data', []) or []
    except ValueError:
        return None

    for bank in banks:
        name = str(bank.get('bankName') or bank.get('name') or '').lower()
        code = bank.get('bankCode') or bank.get('code')
        if 'bellbank' in name.replace(' ', '') and code:
            _bank_code['value'] = str(code)
            _bank_code['at'] = now
            return _bank_code['value']

    return None


def _classify(response):
    if response is None:
        return {'status': UNKNOWN,
                'message': 'could not reach the bank to check'}

    try:
        body = response.json() or {}
    except ValueError:
        body = {}

    message = str(body.get('message') or '').strip()
    data = body.get('data') or {}
    name = data.get('accountName') if isinstance(data, dict) else None

    if compare_digest(str(getattr(response, 'status_code', '')), '200') \
            and name:
        return {'status': OK, 'account_name': name}

    if 'kyc' in message.lower():
        return {'status': KYC_INCOMPLETE, 'message': message}

    return {'status': UNAVAILABLE,
            'message': message or 'the bank could not confirm this account'}


def check_receiving(account_number, use_cache=True):
    """Ask the bank what a payer would be told about this account.

    Returns {'status': ok|kyc_incomplete|unavailable|unknown, ...,
    'checked_at': epoch seconds}. ok carries the account_name the bank shows.
    """
    key = str(account_number)
    now = time.time()

    if use_cache:
        hit = _cache.get(key)
        if hit and now - hit['checked_at'] < CACHE_SECONDS:
            return hit

    # Imported here for the same reason virtual_account does: src.middlewares
    # and src.resources import each other.
    from ..middlewares import BellbankHelper

    try:
        token = BellbankHelper.bellbank_authentication('5')
        code = _bellbank_code(BellbankHelper) if token else None

        if not token or not code:
            result = {'status': UNKNOWN,
                      'message': 'could not reach the bank to check'}
        else:
            digits = ''.join(c for c in key if c.isdigit())
            result = _classify(BellbankHelper.bell_resolve_account_number(
                int(digits), code, token))
    except Exception as e:  # never let a health check break a page
        print(f'[account-health] check failed: {type(e).__name__}: {e}')
        result = {'status': UNKNOWN,
                  'message': 'could not reach the bank to check'}

    result['checked_at'] = int(now)

    # A failed check is not cached, so the next view tries again.
    if result['status'] != UNKNOWN:
        _cache[key] = result

    return result
