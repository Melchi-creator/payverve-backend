"""Give existing wallets a real BellBank virtual account.

Wallets created before provisioning was wired up have no row in
virtual_account_numbers, so nothing routes to them: the collection webhook
resolves a deposit by looking the virtual account up in that table. Those
customers cannot receive money.

Two populations need this:

  * wallets that never had an account at all, and
  * wallets whose owner completed KYC while other_wallet() was assigning
    own_wallet.account_number -- a column migration 2129b3c36f79 had already
    dropped. BellBank issued a real account for them and Payverve recorded
    nothing. Re-provisioning repairs those: BellBank keys the request on the
    customer's own details, so it returns the same account it issued before.

Accounts issued by another provider are reported, not touched. Flutterwave
sandbox ones show up as 'Mock Bank'; deposits to them do not arrive through the
BellBank webhook, but replacing one moves where a customer's money lands, so
that is a decision for a person rather than this script.

DRY RUN BY DEFAULT. Nothing is written and the bank is never called until
--apply is passed.

    # see what would happen
    python scripts/backfill_virtual_accounts.py

    # one user first
    python scripts/backfill_virtual_accounts.py --email someone@example.com --apply

    # then the rest, gently
    python scripts/backfill_virtual_accounts.py --apply --delay 1 --limit 50

Each wallet is committed on its own, so the run is resumable: re-running skips
whatever already succeeded.
"""
import argparse
import io
import os
import re
import sys
import time

# Run as scripts/backfill_virtual_accounts.py and sys.path[0] is scripts/, not
# the repo root, so `import server` fails. Put the root on the path first.
sys.path.insert(
    0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _select_production_database():
    """Point this process at the non-local DATABASE_URL in .env.

    .env defines DATABASE_URL more than once and dotenv keeps the last, which
    is localhost, so the production entry is shadowed. Reading it here keeps
    the password out of the command line, out of shell history and out of the
    process list. load_dotenv() does not override variables already set, so
    putting it in the environment before importing config wins.
    """
    env_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), '.env')

    if not os.path.exists(env_path):
        raise SystemExit('no .env to read a production DATABASE_URL from')

    contents = io.open(env_path, encoding='utf-8').read()
    candidates = [u.strip().strip('"').strip("'")
                  for u in re.findall(r'^DATABASE_URL=(.+)$', contents, re.M)]
    remote = [u for u in candidates if 'localhost' not in u and '127.0.0.1' not in u]

    if not remote:
        raise SystemExit('no non-local DATABASE_URL found in .env')

    # Not DATABASE_URL: config loads .env with override=True, which would
    # replace it with .env's localhost entry.
    os.environ['DATABASE_URL_OVERRIDE'] = remote[0]
    return re.sub(r'://[^@]*@', '://***@', remote[0])


# --prod has to be handled before config and server are imported, because both
# read the database url at import time.
_PROD = '--prod' in sys.argv

if _PROD:
    sys.argv.remove('--prod')
    print(f'database: {_select_production_database()}')

import server  # noqa: E402  builds the Flask app and binds the database
from src.models import (CurrencyModel, KYCModel, UserModel,  # noqa: E402
                        VirtualAccountNumberModel, WalletModel, db)
from src.services import registration, virtual_account  # noqa: E402
from src.utilities import decrypt_identifier  # noqa: E402


def existing_account(wallet):
    """The virtual account on record for this wallet, whoever issued it."""
    return VirtualAccountNumberModel.query.filter_by(
        user_id=wallet.user_id, currency_id=wallet.currency_id).first()


def is_bellbank(virtual_account):
    """Whether an account on record was issued by BellBank.

    Accounts from other providers are already in this table -- Flutterwave
    sandbox ones show up as 'Mock Bank' -- and deposits to them do not arrive
    through the BellBank webhook. They are reported separately rather than
    counted as done, because replacing one moves where a customer's money
    lands and is not a decision this script should make quietly.
    """
    name = (virtual_account.account_bank_name or '').lower()

    # 'bloc' as well as 'bell': BellBank names the same account two ways.
    # Creating one returns bankName 'BlocMFB' (Bloc is the core banking
    # provider behind BellBank MFB) while listing clients returns
    # 'BellBank MFB'. Matching only on 'bell' classified every account we
    # had actually provisioned as another provider's, so this script
    # skipped the very rows it exists to manage.
    return 'bell' in name or 'bloc' in name


def kyc_details(user_id):
    """The bvn, nin and address BellBank needs, or (None, None, None).

    bvn and nin are decrypted: the columns hold ciphertext since migration
    c7a4e1b93d60, and this used to hand that ciphertext to BellBank as the
    BVN. The NIN is required because BellBank issues an account without one
    that can never receive a transfer (see services/virtual_account).
    """
    kyc = KYCModel.query.filter_by(user_id=user_id).first()

    if not kyc or not kyc.bvn or not kyc.nin or not kyc.address:
        return None, None, None

    return (decrypt_identifier(kyc.bvn), decrypt_identifier(kyc.nin),
            kyc.address)


def kyc_gap(user_id):
    """What is stopping this user being provisioned, for the report."""
    kyc = KYCModel.query.filter_by(user_id=user_id).first()

    if not kyc:
        return 'no kyc record at all'

    missing = [name for name, value in (('bvn', kyc.bvn),
                                        ('nin', kyc.nin),
                                        ('address', kyc.address))
               if not value]

    return f"missing {' and '.join(missing)} (kyc tier {kyc.tier})"


def main():
    parser = argparse.ArgumentParser(
        description='Provision real BellBank virtual accounts for existing '
                    'wallets. Dry run unless --apply is given.')
    parser.add_argument('--apply', action='store_true',
                        help='actually call the bank and write the results')
    parser.add_argument('--limit', type=int,
                        help='stop after this many wallets')
    parser.add_argument('--email',
                        help='only this user, by email address')
    parser.add_argument('--delay', type=float, default=0.0,
                        help='seconds to wait between bank calls')
    parser.add_argument('--prod', action='store_true',
                        help='use the non-local DATABASE_URL from .env, which '
                             'is otherwise shadowed by the localhost entry')
    args = parser.parse_args()

    with server.server.app_context():
        ngn = CurrencyModel.query.filter_by(short_code='ngn').first()

        if not ngn:
            print('no ngn currency configured; nothing to do')
            return 1

        query = WalletModel.query.filter_by(currency_id=ngn.id)

        if args.email:
            user = UserModel.query.filter_by(
                email_address=args.email).first()

            if not user:
                print(f'no user with email {args.email}')
                return 1

            query = query.filter_by(user_id=user.id)

        wallets = query.order_by(WalletModel.created_at).all()

        print('DRY RUN -- nothing will be written' if not args.apply
              else 'APPLYING')
        print(f'ngn wallets found: {len(wallets)}\n')

        tally = {'already on bellbank': 0, 'on another provider': 0,
                 'provisioned': 0, 'waiting on kyc': 0, 'failed': 0}
        touched = 0

        for wallet in wallets:
            if args.limit is not None and touched >= args.limit:
                print(f'\nstopping at --limit {args.limit}')
                break

            user = UserModel.query.filter_by(id=wallet.user_id).first()

            if not user:
                print(f'  SKIP    wallet {wallet.id}: no user')
                tally['failed'] += 1
                continue

            who = user.email_address
            on_record = existing_account(wallet)

            if on_record and is_bellbank(on_record):
                tally['already on bellbank'] += 1
                continue

            if on_record:
                tally['on another provider'] += 1
                print(f'  OTHER   {who}: {on_record.account_number} with '
                      f'{on_record.account_bank_name} (status '
                      f'{on_record.status}) -- deposits to it do not arrive '
                      f'through the BellBank webhook')
                continue

            bvn, nin, address = kyc_details(wallet.user_id)

            if not bvn or not nin or not address:
                tally['waiting on kyc'] += 1
                print(f'  WAIT    {who}: {kyc_gap(wallet.user_id)}')
                continue

            touched += 1

            if not args.apply:
                print(f'  WOULD PROVISION {who}')
                continue

            try:
                virtual_account.provision_ngn_virtual_account(
                    user, wallet, bvn, address, ngn.id, nin=nin)
                db.session.commit()

                issued = existing_account(wallet)
                tally['provisioned'] += 1
                print(f'  OK      {who}: account number '
                      f'{issued.account_number if issued else "?"}')
            except registration.RegistrationError as e:
                db.session.rollback()
                tally['failed'] += 1
                print(f'  FAILED  {who}: {e.code} {e.message}')
            except Exception as e:
                db.session.rollback()
                tally['failed'] += 1
                print(f'  ERROR   {who}: {type(e).__name__}: {e}')

            if args.delay:
                time.sleep(args.delay)

        print('\n--- summary ---')
        for label, count in tally.items():
            print(f'  {label:<18} {count}')

        if not args.apply:
            print('\ndry run only. re-run with --apply to make these changes.')

    return 0


if __name__ == '__main__':
    sys.exit(main())
