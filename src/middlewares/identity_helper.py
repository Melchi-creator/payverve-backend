"""Check a customer's claimed identity against the BVN record before it is used.

Nothing verified these fields. Registration stored whatever was typed -- the
only check was that the date of birth implied eighteen or over -- and KYC passed
the result straight to BellBank, which creates the client and runs the BVN
check itself. A mismatch therefore surfaced as "Recipient's KYC verification
incomplete" on a failed inbound transfer, long after the client existed, and
BellBank offers no way to correct one: the client has to be deleted and
recreated. One real account reached that state with three wrong fields at once
(gender, date of birth, and a NIN that was never sent at all).

Catching it at the KYC step costs one lookup and turns an unrecoverable
provisioning failure into a form error the customer can act on.

WHAT THIS DELIBERATELY DOES NOT DO
----------------------------------
It never returns the values held against the BVN, only which of the submitted
fields disagree. Echoing them back would turn KYC into a lookup service: submit
any BVN, read the owner's name and date of birth out of the error message.

CONFIGURATION
-------------
IDENTITY_PROVIDER picks who answers the lookup: 'idcheck' (the default) or
'dojah'. Both adapters stay in the code so switching back is a config change.

  idcheck  IDCHECK_API_KEY, optionally IDCHECK_BASE_URL
  dojah    DOJAH_APP_ID and DOJAH_SECRET_KEY, optionally DOJAH_BASE_URL

With the chosen provider's keys unset, lookups are skipped and KYC behaves
exactly as it did before -- the pre-existing behaviour, not a new hole -- and
every skip is logged. Configure it before onboarding real customers: until then
any customer can self-report an identity that does not match their BVN and end
up with an account nobody can pay.

IDCheck: use the API reference inside the dashboard
(https://idcheck.ng/docs/api-reference), not docs.idcheck.ng, whose host,
auth header and paths are all wrong. What the server actually does, checked
against the sandbox in Dec 2026:
  POST https://api.idcheck.ng/v1/identity/bvn/advance  {"bvn": "..."}
  Authorization: Bearer sk_test_... (sandbox) / sk_live_... (live)
  Idempotency-Key: required on every POST
  known BVN    200, data.verdict "MATCH", record in data.data (snake_case)
  unknown BVN  200, data.verdict "MISMATCH", no data.data
  bad format   400, error.code VAL_002
The NIN endpoint, POST /v1/identity/nin/advance {"nin": "..."}, answers the
same way. The live service reports an unknown NIN as 404 VER_001
RecordNotFound; the sandbox as 200 MISMATCH with no record.

THE NIN IN THE SANDBOX
----------------------
The sandbox invents a person per number, and a different one for the BVN and
the NIN: no test customer can match both. So with a sandbox key (sk_test_) a
NIN whose details disagree is logged and allowed, while a NIN with no record is
still refused. A live key always enforces the full check -- the relaxation
follows the key, so it cannot be left switched on in production by mistake.
"""
import re
import uuid
from datetime import date, datetime

import requests

import config

# (connect, read). An identity provider is in the middle of a customer-facing
# form, so it must not be able to hang the request.
IDENTITY_TIMEOUT = (10, 20)

_DATE_FORMATS = ('%Y-%m-%d', '%d-%m-%Y', '%Y/%m/%d', '%d/%m/%Y',
                 '%d-%b-%Y', '%d %B %Y', '%Y-%m-%dT%H:%M:%S',
                 '%Y-%m-%dT%H:%M:%S.%fZ')


class BvnCheck:
    """The outcome of a BVN lookup.

    `checked` says whether a provider actually answered. False means no
    verification happened -- not configured or unreachable -- and the caller
    must decide what to do, rather than reading `ok` as a pass.

    `not_found` means the provider answered and holds no record for that BVN:
    a mistyped or invented number. That is a definite answer, not an outage,
    so it is checked=True and ok=False.
    """

    def __init__(self, checked, ok=True, mismatches=None, reason=None,
                 not_found=False):
        self.checked = checked
        self.ok = ok
        self.mismatches = mismatches or []
        self.reason = reason
        self.not_found = not_found

    def __repr__(self):
        return (f'BvnCheck(checked={self.checked}, ok={self.ok}, '
                f'mismatches={self.mismatches}, not_found={self.not_found})')


# lookup_bvn's answer when the provider says the BVN does not exist, as
# distinct from None (no answer at all).
BVN_NOT_FOUND = object()
# The same answer for any identifier; the name above predates the NIN.
NOT_FOUND = BVN_NOT_FOUND


def _provider():
    """Which identity provider is selected: 'idcheck' or 'dojah'."""
    return (getattr(config, 'identity_provider', '') or 'idcheck').strip().lower()


def _setting(name):
    return (getattr(config, name, '') or '').strip()


def is_configured():
    """Whether the selected identity provider is available to call."""
    if _provider() == 'dojah':
        return bool(_setting('dojah_app_id') and _setting('dojah_secret_key'))

    if _provider() == 'idcheck':
        return bool(_setting('idcheck_api_key'))

    return False


_CONFIG_HINT = {
    'idcheck': 'IDCHECK_API_KEY',
    'dojah': 'DOJAH_APP_ID / DOJAH_SECRET_KEY',
}


def _normalise_name(value):
    """Casefold and strip anything that is not a letter.

    Names come back from the provider punctuated and spaced differently from
    how they were typed -- "O'Brien" against "OBrien", double spaces, hyphens.
    """
    return re.sub(r'[^a-z]', '', str(value or '').lower())


def _parse_date(value):
    """A date from whatever shape the provider returned, or None."""
    if value in (None, ''):
        return None

    if isinstance(value, datetime):
        return value.date()

    if isinstance(value, date):
        return value

    text = str(value).strip()

    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue

    return None


def _first_present(record, *names):
    """The first of `names` present in the record, camelCase or snake_case."""
    for name in names:
        for key in (name, name.lower(),
                    re.sub(r'_([a-z])', lambda m: m.group(1).upper(), name)):
            if key in record and record[key] not in (None, ''):
                return record[key]
    return None


def lookup_bvn(bvn):
    """The identity the selected provider holds against this BVN.

    Returns a dict with first_name, last_name, middle_name, date_of_birth and
    gender, normalised; BVN_NOT_FOUND when the provider says no such BVN
    exists; or None when there was no usable answer. Never raises: a provider
    outage must not take the KYC endpoint down with it.
    """
    return _lookup('bvn', bvn)


def lookup_nin(nin):
    """The identity the selected provider holds against this NIN.

    Same answers as lookup_bvn: a normalised dict, NOT_FOUND, or None.
    """
    return _lookup('nin', nin)


def _lookup(kind, number):
    if not is_configured():
        return None

    if _provider() == 'dojah':
        return _lookup_dojah(kind, number)

    return _lookup_idcheck(kind, number)


_FIRST_NAME_KEYS = ('first_name', 'firstName', 'firstname')


def _identity_from(entity):
    """The fields compared at KYC, normalised, from a provider's record."""
    return {
        'first_name': _first_present(entity, *_FIRST_NAME_KEYS),
        'last_name': _first_present(entity, 'last_name', 'lastName',
                                    'surname', 'lastname'),
        'middle_name': _first_present(entity, 'middle_name', 'middleName',
                                      'middlename'),
        'date_of_birth': _parse_date(
            _first_present(entity, 'date_of_birth', 'dateOfBirth', 'dob',
                           'birthday', 'birthdate')),
        'gender': str(_first_present(entity, 'gender') or '').strip().lower(),
    }


# Dojah's lookup per identifier. The NIN path follows Dojah's documentation
# and has not been tried against their API: Payverve never had Dojah keys.
_DOJAH_PATHS = {'bvn': '/api/v1/kyc/bvn/full', 'nin': '/api/v1/kyc/nin'}


def _lookup_dojah(kind, number):

    try:
        base = (getattr(config, 'dojah_base_url', '')
                or 'https://api.dojah.io').rstrip('/')
        url = f'{base}{_DOJAH_PATHS[kind]}'

        response = requests.get(
            url,
            params={kind: str(number).strip()},
            headers={
                'AppId': config.dojah_app_id,
                'Authorization': config.dojah_secret_key,
                'accept': 'application/json',
            },
            timeout=IDENTITY_TIMEOUT)

        # Dojah answers 404 {"error": "Invalid BVN"} for a number it holds no
        # record of. That is an answer about the BVN, not an outage.
        if response.status_code == 404:
            print(f'[identity] {kind} lookup: provider has no record of that {kind}')
            return BVN_NOT_FOUND

        if response.status_code != 200:
            # Deliberately does not log the number.
            print(f'[identity] {kind} lookup returned HTTP '
                  f'{response.status_code}')
            return None

        body = response.json() or {}
        entity = body.get('entity') or body.get('data') or body

        if not isinstance(entity, dict) or not entity:
            print(f'[identity] {kind} lookup returned no entity')
            return None

        return _identity_from(entity)

    except Exception as e:
        print(f'[identity] {kind} lookup failed: {type(e).__name__}: {e}')
        return None


# Verdicts IDCheck gives when it holds no record for the number. With only a
# BVN sent there is nothing for it to mismatch against except existence.
_IDCHECK_NO_RECORD = {'MISMATCH', 'NOT_FOUND', 'NO_MATCH', 'NO_RECORD'}


def _lookup_idcheck(kind, number):
    try:
        base = (_setting('idcheck_base_url')
                or 'https://api.idcheck.ng').rstrip('/')

        response = requests.post(
            f'{base}/v1/identity/{kind}/advance',
            json={kind: str(number).strip()},
            headers={
                'Authorization': f'Bearer {config.idcheck_api_key.strip()}',
                # Required on every POST. A fresh one per call: a retry of
                # the KYC form is a new lookup, not a replay.
                'Idempotency-Key': str(uuid.uuid4()),
                'accept': 'application/json',
            },
            timeout=IDENTITY_TIMEOUT)

        try:
            body = response.json() or {}
        except ValueError:
            body = {}

        if not isinstance(body, dict):
            body = {}

        error = body.get('error') if isinstance(body.get('error'), dict) else {}
        code = str(error.get('code') or '')
        name = str(error.get('name') or '')

        # A VER_ error named not-found is about the number. Deliberately narrow:
        # IDCheck also answers SYS_003 "NotFound" for an unknown *route*, and
        # reading that as "no such BVN" would tell every customer their real
        # number is wrong.
        if code.startswith('VER_') and 'notfound' in name.lower():
            print(f'[identity] {kind} lookup: provider has no record of that {kind}')
            return BVN_NOT_FOUND

        if response.status_code != 200 or body.get('success') is not True:
            # Deliberately does not log the number.
            print(f'[identity] {kind} lookup returned HTTP '
                  f'{response.status_code} {code} {name}'.rstrip())
            return None

        result = body.get('data') if isinstance(body.get('data'), dict) else {}
        verdict = str(result.get('verdict') or '').upper()
        record = result.get('data')

        if verdict in _IDCHECK_NO_RECORD and not record:
            print(f'[identity] {kind} lookup: provider has no record of that {kind}')
            return BVN_NOT_FOUND

        if verdict != 'MATCH' or not isinstance(record, dict) or not record:
            print(f'[identity] {kind} lookup returned verdict {verdict or "none"} '
                  f'without a usable record')
            return None

        return _identity_from(record)

    except Exception as e:
        print(f'[identity] {kind} lookup failed: {type(e).__name__}: {e}')
        return None


def verify_bvn_identity(bvn, first_name=None, last_name=None,
                        date_of_birth=None, gender=None):
    """Compare submitted details against the BVN record.

    Returns a BvnCheck. mismatches names the submitted fields that disagree and
    nothing else -- see the module docstring on why the real values stay here.
    """
    if not is_configured():
        hint = _CONFIG_HINT.get(_provider(),
                                'IDENTITY_PROVIDER is not idcheck or dojah')
        print(f'[identity] BVN verification is not configured '
              f'({_provider()}: {hint}); identity was NOT checked')
        return BvnCheck(checked=False, reason='not configured')

    return _check_record(lookup_bvn(bvn), first_name, last_name,
                         date_of_birth, gender)


def _sandbox_key():
    return (_provider() == 'idcheck'
            and _setting('idcheck_api_key').startswith('sk_test_'))


def verify_nin_identity(nin, first_name=None, last_name=None,
                        date_of_birth=None, gender=None):
    """Compare submitted details against the NIN record. Returns a BvnCheck.

    See the module docstring on why a sandbox key only enforces existence.
    """
    if not is_configured():
        print(f'[identity] NIN verification is not configured '
              f'({_provider()}); identity was NOT checked')
        return BvnCheck(checked=False, reason='not configured')

    result = _check_record(lookup_nin(nin), first_name, last_name,
                           date_of_birth, gender)

    if result.checked and result.mismatches and _sandbox_key():
        print(f'[identity] sandbox: nin record disagrees on '
              f'{", ".join(result.mismatches)}; allowed because sandbox '
              f'records are invented. A live key refuses this.')
        return BvnCheck(checked=True, ok=True, reason='sandbox')

    return result


def _check_record(record, first_name, last_name, date_of_birth, gender):
    """Turn a lookup answer into a BvnCheck against the submitted details."""
    if record is NOT_FOUND:
        return BvnCheck(checked=True, ok=False, reason='not found',
                        not_found=True)

    if record is None:
        return BvnCheck(checked=False, reason='lookup unavailable')

    mismatches = []

    # Names: the record's first name sometimes carries the middle name too, so
    # compare against the whole of the record's names rather than field to
    # field, and only complain when a submitted name appears nowhere in it.
    record_names = {_normalise_name(record.get(k))
                    for k in ('first_name', 'last_name', 'middle_name')}
    record_names.discard('')

    for label, submitted in (('first_name', first_name),
                             ('last_name', last_name)):
        wanted = _normalise_name(submitted)

        if not wanted:
            continue

        if not any(wanted == held or wanted in held or held in wanted
                   for held in record_names):
            mismatches.append(label)

    held_dob = record.get('date_of_birth')
    given_dob = _parse_date(date_of_birth)

    if held_dob and given_dob and held_dob != given_dob:
        mismatches.append('date_of_birth')

    held_gender = (record.get('gender') or '').strip().lower()
    given_gender = str(gender or '').strip().lower()

    # Compare on the first letter: providers return 'M', 'Male' and 'male'.
    if held_gender and given_gender and held_gender[0] != given_gender[0]:
        mismatches.append('gender')

    return BvnCheck(checked=True, ok=not mismatches, mismatches=mismatches)
