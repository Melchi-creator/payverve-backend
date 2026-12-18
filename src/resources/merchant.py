"""
src/resources/merchant.py

Registering a shop and issuing its keys.
"""
from datetime import datetime

from flask import jsonify, request
from flask_restful import Resource
from sqlalchemy import and_, func, or_
from sqlalchemy.exc import (DataError, DisconnectionError, IntegrityError,
                            InternalError, OperationalError, ProgrammingError,
                            SQLAlchemyError)

from ..models import (ChargeModel, KYCModel, MerchantModel, UserModel,
                      VirtualAccountNumberModel, db)
from ..services import account_health, checkout
from ..services.registration import RegistrationError


class MerchantResource(Resource):
    """ A shop accepting payment through Payverve """

    @staticmethod
    def create():
        """Register the signed-in user's shop and issue its keys."""
        try:
            user_id = request.current_user['sub']
            user = UserModel.query.filter_by(id=user_id).first()

            if not user:
                return jsonify({
                    'code': 404,
                    'status_message': 'not found',
                    'message': 'no user account was found'
                }), 404

            payload = request.get_json(silent=True) or {}
            merchant, secret_key, webhook_secret = checkout.stage_merchant(
                user, payload.get('business_name'),
                webhook_url=payload.get('webhook_url'))
            # Test keys from the start, so a new shop can build its
            # integration before taking a real payment.
            test_public, test_secret, test_webhook_secret = \
                checkout.stage_test_keys(merchant)
            db.session.commit()

            return jsonify({
                'code': 201,
                'status_message': 'created',
                'message': 'merchant profile created',
                'data': {
                    'merchant_id': str(merchant.id),
                    'business_name': merchant.business_name,
                    'public_key': merchant.public_key,
                    # The only time this is ever returned. It is stored as a
                    # keyed hash, so Payverve cannot show it again -- which is
                    # the point, and the merchant must be told so plainly.
                    'secret_key': secret_key,
                    'webhook_url': merchant.webhook_url,
                    # Used to verify the signature on webhooks we send. Like
                    # the secret key, shown once.
                    'webhook_secret': webhook_secret,
                    # Test mode: charges made with these never move money.
                    'test': {
                        'public_key': test_public,
                        'secret_key': test_secret,
                        'webhook_secret': test_webhook_secret,
                    },
                    'notice': 'store the secret keys and webhook secrets '
                              'now; none of them can be shown again'
                }
            }), 201

        except RegistrationError as e:
            db.session.rollback()
            return jsonify(e.as_payload()), e.code

        except IntegrityError:
            db.session.rollback()
            return jsonify({
                'code': 409,
                'status_message': 'conflict - integrity error',
                'message': 'a merchant profile already exists'
            }), 409

        except DataError:
            db.session.rollback()
            return jsonify({
                'code': 400,
                'status_message': 'bad request - data error',
                'message': 'ensure input data are correct'
            }), 400

        except (InternalError, OperationalError, DisconnectionError,
                ProgrammingError, SQLAlchemyError):
            db.session.rollback()
            return jsonify({
                'code': 500,
                'status_message': 'database error',
                'message': 'could not create the merchant profile'
            }), 500

    @staticmethod
    def read_mine():
        """The signed-in user's shop. Never includes the secret key."""
        try:
            user_id = request.current_user['sub']
            merchant = MerchantModel.query.filter_by(
                user_id=user_id, is_active=True).first()

            if not merchant:
                return jsonify({
                    'code': 404,
                    'status_message': 'not found',
                    'message': 'no merchant profile for this account'
                }), 404

            bank_account = checkout.merchant_bank_account(merchant)

            return jsonify({
                'code': 200,
                'status_message': 'success',
                'data': {
                    'merchant_id': str(merchant.id),
                    'business_name': merchant.business_name,
                    'public_key': merchant.public_key,
                    'secret_key_preview': f'...{merchant.secret_key_preview}',
                    'webhook_url': merchant.webhook_url,
                    'webhook_configured': bool(merchant.webhook_url
                                               and merchant.webhook_secret),
                    'test': _test_profile(merchant),
                    'is_active': merchant.is_active,
                    # Null until the owner's KYC produces a BellBank account.
                    # Without it the shop cannot be paid by bank transfer, and
                    # the checkout has to say so rather than show nothing.
                    'settlement_account_number':
                        bank_account.account_number if bank_account else None,
                    'settlement_bank':
                        bank_account.account_bank_name if bank_account else None,
                }
            }), 200

        except (InternalError, OperationalError, DisconnectionError,
                ProgrammingError, SQLAlchemyError):
            return jsonify({
                'code': 500,
                'status_message': 'database error',
                'message': 'could not fetch the merchant profile'
            }), 500


_DB_ERRORS = (InternalError, OperationalError, DisconnectionError,
              ProgrammingError, SQLAlchemyError)


def _test_profile(merchant):
    """The shop's test-mode credentials as the owner may see them."""
    ready = bool(merchant.test_secret_key_hash)
    return {
        'keys_issued': ready,
        'public_key': merchant.test_public_key,
        'secret_key_preview': f'...{merchant.test_secret_key_preview}'
        if ready else None,
        'webhook_url': merchant.test_webhook_url,
        'webhook_configured': bool(merchant.test_webhook_url
                                   and merchant.test_webhook_secret),
    }


def _live_from(source):
    """'live' (the default) or 'test', from a body or the query string."""
    mode = str((source or {}).get('mode') or 'live').strip().lower()

    if mode not in ('live', 'test'):
        raise RegistrationError(400, 'bad request',
                                "mode must be 'live' or 'test'")
    return mode == 'live'


def _owner_and_merchant():
    """The signed-in user and their active shop, or a 404 response."""
    user_id = request.current_user['sub']
    user = UserModel.query.filter_by(id=user_id).first()
    merchant = MerchantModel.query.filter_by(
        user_id=user_id, is_active=True).first() if user else None

    if not merchant:
        return None, None, (jsonify({
            'code': 404,
            'status_message': 'not found',
            'message': 'no merchant profile for this account'
        }), 404)
    return user, merchant, None


def _owner_change(action, success_message, failure_message):
    """Run one pin-protected change to the owner's shop in one transaction.

    `action(merchant, user, payload)` stages the change and returns the
    response data. Every refusal rolls back, so a wrong pin changes nothing.
    """
    try:
        user, merchant, refused = _owner_and_merchant()

        if refused:
            return refused

        payload = request.get_json(silent=True) or {}
        data = action(merchant, user, payload)
        db.session.commit()

        return jsonify({
            'code': 200,
            'status_message': 'success',
            'message': success_message,
            'data': data,
        }), 200

    except RegistrationError as e:
        db.session.rollback()
        return jsonify(e.as_payload()), e.code

    except _DB_ERRORS:
        db.session.rollback()
        return jsonify({
            'code': 500,
            'status_message': 'database error',
            'message': failure_message
        }), 500


class MerchantSettingsResource(Resource):
    """ Keys and webhook settings of the signed-in owner's shop """

    @staticmethod
    def rotate_secret_key():
        """Issue a new secret key; the old one stops working at once."""
        def action(merchant, user, payload):
            live = _live_from(payload)
            secret_key = checkout.rotate_secret_key(
                merchant, user, payload.get('transaction_pin'), live=live)
            return {
                'mode': 'live' if live else 'test',
                'public_key': merchant.public_key if live
                else merchant.test_public_key,
                'secret_key': secret_key,
                'notice': 'the previous secret key no longer works; update '
                          'your server now and store this key, it cannot '
                          'be shown again',
            }

        return _owner_change(action, 'secret key replaced',
                             'could not replace the secret key')

    @staticmethod
    def rotate_webhook_secret():
        """Issue a new webhook signing secret."""
        def action(merchant, user, payload):
            live = _live_from(payload)
            webhook_secret = checkout.rotate_webhook_secret(
                merchant, user, payload.get('transaction_pin'), live=live)
            return {
                'mode': 'live' if live else 'test',
                'webhook_secret': webhook_secret,
                'notice': 'webhooks are now signed with this secret, '
                          'including retries already queued; store it, it '
                          'cannot be shown again',
            }

        return _owner_change(action, 'webhook secret replaced',
                             'could not replace the webhook secret')

    @staticmethod
    def update_webhook_url():
        """Change where payment events are posted, or turn them off (null)."""
        def action(merchant, user, payload):
            if 'webhook_url' not in payload:
                raise RegistrationError(
                    400, 'bad request',
                    'webhook_url is required (null turns webhooks off)')

            live = _live_from(payload)
            issued = checkout.update_webhook_url(
                merchant, user, payload.get('transaction_pin'),
                payload.get('webhook_url'), live=live)
            url = merchant.webhook_url if live else merchant.test_webhook_url
            secret = merchant.webhook_secret if live \
                else merchant.test_webhook_secret
            data = {
                'mode': 'live' if live else 'test',
                'webhook_url': url,
                'webhook_configured': bool(url and secret),
            }

            if issued:
                data['webhook_secret'] = issued
                data['notice'] = 'store the webhook secret now; it cannot '                                  'be shown again'
            return data

        return _owner_change(action, 'webhook url updated',
                             'could not update the webhook url')


    @staticmethod
    def generate_test_keys():
        """Issue test keys and a test webhook secret, replacing any old ones.

        For shops created before test mode, and to start test mode afresh.
        """
        def action(merchant, user, payload):
            public_key, secret_key, webhook_secret = \
                checkout.generate_test_keys(
                    merchant, user, payload.get('transaction_pin'))
            return {
                'mode': 'test',
                'public_key': public_key,
                'secret_key': secret_key,
                'webhook_secret': webhook_secret,
                'notice': 'store the test secret key and test webhook secret '
                          'now; neither can be shown again. Any previous '
                          'test secret key no longer works',
            }

        return _owner_change(action, 'test keys issued',
                             'could not issue test keys')


_CHARGE_STATUSES = ('pending', 'paid', 'expired')
_MAX_PER_PAGE = 100


def _charge_status(charge):
    """What the owner should see. A pending charge past its window is expired
    even before anything has rewritten its row."""
    return 'expired' if charge.is_expired() else charge.status


def _iso(value):
    return value.isoformat() if value else None


def _bvn_attempts_left(kyc):
    """Failed BVN checks the customer may still make before waiting."""
    from .kyc import BVN_MAX_FAILURES, _bvn_failures_in_window

    if not kyc:
        return BVN_MAX_FAILURES
    return max(BVN_MAX_FAILURES
               - _bvn_failures_in_window(kyc, datetime.now()), 0)


class MerchantDashboardResource(Resource):
    """ What the signed-in owner sees in the business dashboard """

    @staticmethod
    def onboarding():
        """Every step between a new account and a shop that can be paid.

        Answers for an owner with no shop yet too: the dashboard needs to know
        which step to show next, and "no shop" is one of the steps.
        """
        try:
            user_id = request.current_user['sub']
            user = UserModel.query.filter_by(id=user_id).first()

            if not user:
                return jsonify({
                    'code': 404,
                    'status_message': 'not found',
                    'message': 'no user account was found'
                }), 404

            kyc = KYCModel.query.filter_by(user_id=user.id).first()
            merchant = MerchantModel.query.filter_by(
                user_id=user.id, is_active=True).first()
            account = VirtualAccountNumberModel.query.filter_by(
                user_id=user.id, is_active=True).first()

            kyc_data = {
                'tier': kyc.tier if kyc else 0,
                'bvn_present': bool(kyc and kyc.bvn_present),
                'nin_present': bool(kyc and kyc.nin_present),
                'address_present': bool(kyc and kyc.address_present),
                'bvn_attempts_left': _bvn_attempts_left(kyc),
            }
            kyc_complete = (kyc_data['bvn_present'] and kyc_data['nin_present']
                            and kyc_data['address_present'])

            return jsonify({
                'code': 200,
                'status_message': 'success',
                'data': {
                    'user_id': str(user.id),
                    'first_name': user.first_name,
                    'last_name': user.last_name,
                    # The rest of the identity the BVN check compares, so
                    # the KYC step can show it and let it be corrected.
                    'middle_name': user.middle_name,
                    'date_of_birth': _iso(user.date_of_birth),
                    'gender': user.gender,
                    # Once the BVN is verified these can only be changed by
                    # staff; PUT /users/<id> refuses them.
                    'identity_locked': kyc_data['bvn_present'],
                    'email_address': user.email_address,
                    'email_verified': bool(user.email_verified),
                    # Whether one is set, never anything about the pin itself.
                    'transaction_pin_set': bool(user.transaction_pin),
                    'kyc': kyc_data,
                    'kyc_complete': bool(kyc_complete),
                    'settlement_account_ready': account is not None,
                    'merchant_created': merchant is not None,
                    'business_name': merchant.business_name if merchant
                    else None,
                    'ready_to_accept_payments': bool(
                        merchant and account and user.transaction_pin),
                }
            }), 200

        except _DB_ERRORS:
            return jsonify({
                'code': 500,
                'status_message': 'database error',
                'message': 'could not fetch onboarding status'
            }), 500

    @staticmethod
    def receiving():
        """Whether other banks can pay into the owner's account number.

        Runs the name enquiry a paying bank would (cached for a while), so
        an owner whose account BellBank marked KYC-incomplete hears it from
        the dashboard instead of from a customer whose transfer failed.
        Only ever the signed-in owner's own account.
        """
        try:
            user_id = request.current_user['sub']
            account = VirtualAccountNumberModel.query.filter_by(
                user_id=user_id, is_active=True).first()

            if not account:
                return jsonify({
                    'code': 200, 'status_message': 'success',
                    'data': {'status': 'no_account'}}), 200

            result = account_health.check_receiving(account.account_number)
            data = {'status': result['status'],
                    'account_number': account.account_number,
                    'bank_name': account.account_bank_name,
                    'checked_at': result.get('checked_at')}

            return jsonify({'code': 200, 'status_message': 'success',
                            'data': data}), 200

        except _DB_ERRORS:
            return jsonify({
                'code': 500,
                'status_message': 'database error',
                'message': 'could not check your account'
            }), 500

    @staticmethod
    def charges():
        """The owner's charges, newest first, one page at a time.

        Query: status (pending|paid|expired), page (from 1), per_page (<=100).
        Only ever the signed-in owner's shop: there is no merchant id to pass.
        """
        try:
            user, merchant, refused = _owner_and_merchant()

            if refused:
                return refused

            try:
                livemode = _live_from(request.args)
            except RegistrationError as e:
                return jsonify(e.as_payload()), e.code

            status = (request.args.get('status') or '').strip().lower()
            if status and status not in _CHARGE_STATUSES:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'status must be pending, paid or expired'
                }), 400

            try:
                page = max(1, int(request.args.get('page', 1)))
                per_page = min(_MAX_PER_PAGE,
                               max(1, int(request.args.get('per_page', 20))))
            except ValueError:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'page and per_page must be whole numbers'
                }), 400

            now = datetime.now()
            # One mode at a time: test orders never mix with real revenue.
            query = ChargeModel.query.filter_by(merchant_id=merchant.id,
                                                livemode=livemode)

            # Expiry is decided by the clock, not only by the stored status,
            # so the filter has to ask the same question _charge_status does.
            if status == 'paid':
                query = query.filter(ChargeModel.status == 'paid')
            elif status == 'pending':
                query = query.filter(ChargeModel.status == 'pending',
                                     ChargeModel.expires_at > now)
            elif status == 'expired':
                query = query.filter(or_(
                    ChargeModel.status == 'expired',
                    and_(ChargeModel.status == 'pending',
                         ChargeModel.expires_at <= now)))

            total = query.count()
            rows = (query.order_by(ChargeModel.created_at.desc())
                    .offset((page - 1) * per_page).limit(per_page).all())

            paid = ChargeModel.query.filter_by(
                merchant_id=merchant.id, livemode=livemode, status='paid')
            paid_total = paid.with_entities(
                func.coalesce(func.sum(ChargeModel.amount), 0)).scalar()

            return jsonify({
                'code': 200,
                'status_message': 'success',
                'data': {
                    'charges': [{
                        'reference': c.reference,
                        'amount': str(c.amount),
                        'currency': c.currency_ticker,
                        'status': _charge_status(c),
                        'method': c.method,
                        'created_at': _iso(c.created_at),
                        'paid_at': _iso(c.paid_at),
                        'expires_at': _iso(c.expires_at),
                        'livemode': bool(c.livemode),
                    } for c in rows],
                    'mode': 'live' if livemode else 'test',
                    'page': page,
                    'per_page': per_page,
                    'total': total,
                    'summary': {
                        'paid_count': paid.count(),
                        'paid_amount': str(paid_total),
                    },
                }
            }), 200

        except _DB_ERRORS:
            return jsonify({
                'code': 500,
                'status_message': 'database error',
                'message': 'could not fetch charges'
            }), 500
