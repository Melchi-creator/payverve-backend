"""
config.py

Holds all variables configuration required for the app to successfully run
Fetch all variables from .env
"""

# import json
# import os

# import boto3
# from botocore.exceptions import ClientError
# from dotenv import load_dotenv

# load_dotenv()


# # --- AWS Secrets Manager integration ---
# def get_secret(secret_name="prod-payverve", region_name="af-south-1"):
#     """Fetch a secret from AWS Secrets Manager and return as dict."""
#     session = boto3.session.Session()
#     client = session.client(
#         service_name="secretsmanager",
#         region_name=region_name,
#     )
#     try:
#         get_secret_value_response = client.get_secret_value(
#             SecretId=secret_name
#         )
#     except ClientError as e:
#         raise e

#     return json.loads(get_secret_value_response["SecretString"])


# # Flag to determine whether to use AWS secrets
# USE_AWS_SECRETS = True if os.getenv('ENV') is None else False
# secrets = get_secret() if USE_AWS_SECRETS else {}


# def get_config(key: str, default=None):
#     """Helper to fetch config from AWS secrets first, then .env."""
#     if USE_AWS_SECRETS and key in secrets:
#         return secrets[key]
#     return os.getenv(key, default)
"""
config.py

Holds all variables configuration required for the app to successfully run
Fetch all variables from .env
"""


import os
from dotenv import load_dotenv

# ENV_FILE picks an extra profile, e.g. .env.sandbox for testing against
# BellBank's sandbox. Its settings override everything -- the flask CLI loads
# .env on its own before this module runs, so without override .env's live
# values would win -- and .env then fills in whatever the profile leaves out.
# Without a profile, .env overrides stale shell variables (as on main).
_env_file = os.getenv('ENV_FILE')

if _env_file:
    if not os.path.exists(_env_file):
        raise RuntimeError(f'ENV_FILE={_env_file} does not exist')
    load_dotenv(_env_file, override=True)
    load_dotenv()
else:
    load_dotenv(override=True)


def get_config(key: str, default=None):
    """Fetch config from environment variables."""
    return os.getenv(key, default)


def _is_dev_value(value):
    """True when an ENV string names a local/development environment.

    Comparisons against exact strings kept taking the wrong branch because .env
    sets ENV=development while the code tested for 'dev'. Everything that
    branches on the environment normalises through here instead.
    """
    return (value or '').strip().lower() in ('dev', 'development', 'local')


env = get_config('ENV')

# Normalised environment flags. Both are False for an unrecognised value, which
# is the safe default -- security middleware stays on and nothing auto-starts.
is_dev = _is_dev_value(env)
is_prod = (env or '').strip().lower() in ('prod', 'production')
secret_key = get_config('SECRET_KEY')
debug = get_config('DEBUG')

app_host = get_config('APP_HOST')
app_port = get_config('APP_PORT')
app_root = get_config('APP_ROOT')
app_path = get_config('APP_PATH')
# Shared secret for endpoints Payverve calls on itself over HTTP.
# POST /referrals credits two wallets and was gated only by a
# 'created_by_payverve' boolean supplied in the request body, which any
# unauthenticated caller could simply assert.
internal_api_secret = get_config('INTERNAL_API_SECRET')
# Authenticates the scheduled job that resends merchant webhooks.
webhook_retry_secret = get_config('WEBHOOK_RETRY_SECRET')
internal_api_secret_header = get_config(
    'INTERNAL_API_SECRET_HEADER', 'X-Payverve-Internal')

database_username = get_config('DB_USERNAME')
database_paswword = get_config('DB_PASSWORD')
database_host = get_config('DB_HOST')
database_port = get_config('DB_PORT')
database_name = get_config('DB_NAME')

# database_uri = f"postgresql://{database_username}:{database_paswword}@{database_host}:{database_port}/{database_name}"
# DATABASE_URL_OVERRIDE is how the maintenance scripts' --prod flag points
# them at production. Without a sandbox profile .env is loaded with
# override=True, which replaced a DATABASE_URL a script had set with .env's
# own (localhost): the script printed the production host and quietly worked
# on the local database. .env never defines this name, so nothing can
# overwrite it.
database_uri = get_config('DATABASE_URL_OVERRIDE') or get_config('DATABASE_URL')

if database_uri and database_uri.startswith('postgres://'):
    database_uri = database_uri.replace('postgres://', 'postgresql://', 1)

database_tracker = False

mobile_app_path = get_config('MOBILE_APP_PATH')

exchange_rate_api_url = get_config('EXCHANGERATE_API_URL')
exchange_rate_api_key = get_config('EXCHANGERATE_API_KEY')

mailtrap_base_url = get_config('MAILTRAP_BASE_URL')
mailtrap_api_key = get_config('MAILTRAP_API_KEY')
mailtrap_payverve_helpdesk_name = get_config('MAILTRAP_PAYVERVE_HELPDESK_NAME')
mailtrap_payverve_helpdesk_email = get_config(
    'MAILTRAP_PAYVERVE_HELPDESK_EMAIL')
mailtrap_payverve_eva_name = get_config('MAILTRAP_PAYVERVE_EVA_NAME')
mailtrap_payverve_eva_email = get_config('MAILTRAP_PAYVERVE_EVA_EMAIL')
mailtrap_payverve_security_name = get_config('MAILTRAP_PAYVERVE_SECURITY_NAME')
mailtrap_payverve_security_email = get_config(
    'MAILTRAP_PAYVERVE_SECURITY_EMAIL')

fernet_key_one = get_config('FERNET_KEY_ONE')
fernet_key_two = get_config('FERNET_KEY_TWO')

algorithm = get_config('ALGORITHM', 'HS256')
access_token_time = int(get_config('ACCESS_TOKEN_TIME', 3600))
access_secret_key = get_config('ACCESS_SECRET_KEY')
refresh_token_time = int(get_config('REFRESH_TOKEN_TIME', 86400))
refresh_secret_key = get_config('REFRESH_SECRET_KEY')

paystack_secret_key = get_config('PAYSTACK_SECRET_KEY')
paystack_public_key = get_config('PAYSTACK_PUBLIC_KEY')
paystack_base_url = get_config('PAYSTACK_BASE_URL')

low_fx_payvevrve_charge: float = float(
    get_config('LOW_FX_PAYVERVE_CHARGE', 0.5))
high_fx_payverve_charge: float = float(
    get_config('HIGH_FX_PAYVERVE_CHARGE', 1.5))

flutterwave_public_key = get_config('FLUTTERWAVE_PUBLIC_KEY')
flutterwave_secret_key = get_config('FLUTTERWAVE_SECRET_KEY')
flutterwave_encryption_key = get_config('FLUTTERWAVE_ENCRYPTION_KEY')
flutterwave_base_url = get_config('FLUTTERWAVE_BASE_URL')
flutterwave_secret_hash = get_config('FLUTTERWAVE_SECRET_HASH')

flutterwave_client_id = get_config('FLUTTERWAVE_CLIENT_ID')
flutterwave_file_encryption = get_config('FLUTTERWAVE_FILE_ENCRYPTION')
flutterwave_auth_url = get_config('FLUTTERWAVE_AUTH_URL')
# Refuse password resets that send only the code. Turn on once every app sends
# email_address with it; until then those requests are rate-limited instead.
password_reset_require_email = get_config(
    'PASSWORD_RESET_REQUIRE_EMAIL', 'false').lower() == 'true'
skip_flw_verification_for_testing = get_config('SKIP_FLW_VERIFICATION_FOR_TESTING', 'false').lower() == 'true'

firebase_service_account_path = "firebase-service-account.json"

bellbank_baseurl = get_config('BELLBANK_BASEURL')
bellbank_consumer_key = get_config('BELLBANK_CONSUMER_KEY')
bellbank_consumer_secret = get_config('BELLBANK_CONSUMER_SECRET')
# Shared secret BellBank signs webhook payloads with. The webhook credits
# customer wallets and rejects every request until this is set.
bellbank_webhook_secret = get_config('BELLBANK_WEBHOOK_SECRET')
bellbank_webhook_signature_header = get_config(
    'BELLBANK_WEBHOOK_SIGNATURE_HEADER', 'X-Signature')
# Comma-separated addresses BellBank sends webhooks from. Their documentation
# describes no webhook signature, and their API security is IP allowlisting, so
# this is the fallback when signature checking is not configured. Ask BellBank
# for the list.
bellbank_webhook_ips = get_config('BELLBANK_WEBHOOK_IPS', '')
# Static-IP proxy that outbound BellBank API calls go through, e.g.
# http://user:password@proxy-host:80. BellBank only accepts calls from
# whitelisted addresses and Render's are shared, so whitelist the proxy's IPs
# instead. Empty sends BellBank calls directly.
bellbank_proxy_url = get_config('BELLBANK_PROXY_URL', '')

# Public address of this API, e.g. https://api.payverve.ng. The checkout link
# handed to shops is built on it. Empty falls back to the address the request
# arrived on, upgraded to https outside development (Render terminates TLS in
# front of us, so the request itself looks like plain http).
public_base_url = (get_config('PUBLIC_BASE_URL', '') or '').rstrip('/')

# Shared with the scheduled GitHub Action that settles pending transfers
# (POST /internal/settle-transfers, header X-Settle-Secret). Its own secret
# rather than INTERNAL_API_SECRET, which can also create referral bonuses:
# if this one leaked, all it allows is asking BellBank about transfers we
# already sent. Empty disables the endpoint.
settle_transfers_secret = get_config('SETTLE_TRANSFERS_SECRET', '')

# Customers pay BellBank's transfer charge, but BellBank only reports the
# exact amount once it accepts the transfer. This much is held with the
# amount when sending, then corrected to the real charge (excess returned,
# shortfall taken). Set it to BellBank's usual charge; 20 is what the sandbox
# charged on N100.
bellbank_transfer_fee = float(get_config('BELLBANK_TRANSFER_FEE', '20') or 0)

# Set in .env.sandbox. Refuses to start unless BellBank calls really go to the
# sandbox, so a test session can never move live money because one line in a
# profile was missing and .env's live base url filled the gap.
bellbank_sandbox = (get_config('BELLBANK_SANDBOX', '') or '').strip().lower() \
    in ('1', 'true', 'yes')

if bellbank_sandbox and 'sandbox' not in (get_config('BELLBANK_BASEURL') or ''):
    raise RuntimeError(
        'BELLBANK_SANDBOX is on but BELLBANK_BASEURL is not a sandbox url; '
        'refusing to start so no live BellBank call can be made')

if bellbank_sandbox:
    print('[config] BELLBANK SANDBOX: BellBank calls go to '
          f"{get_config('BELLBANK_BASEURL')}; database "
          f"{(get_config('DATABASE_URL') or '').rsplit('@', 1)[-1]}")

# Identity provider used to check a customer's name, date of birth and
# gender against their BVN at the KYC step. With these unset the lookup is
# skipped and KYC accepts whatever was typed, which is how one account
# reached BellBank with a wrong gender and a date of birth sixteen years
# out. Set them before onboarding real customers.
# 'idcheck' or 'dojah'; both adapters live in src/middlewares/identity_helper.py.
identity_provider = get_config('IDENTITY_PROVIDER', 'idcheck')
idcheck_api_key = get_config('IDCHECK_API_KEY', '')
idcheck_base_url = get_config('IDCHECK_BASE_URL', 'https://api.idcheck.ng')
dojah_app_id = get_config('DOJAH_APP_ID', '')
dojah_secret_key = get_config('DOJAH_SECRET_KEY', '')
dojah_base_url = get_config('DOJAH_BASE_URL', 'https://api.dojah.io')
