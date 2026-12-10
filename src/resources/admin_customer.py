"""
Staff tools for fixing a customer whose identity was entered wrongly.

Until a BVN check runs at signup (Dojah), a customer can type a name, date of
birth, gender or NIN that disagrees with their BVN record. BellBank then
creates their account anyway and marks it KYC-incomplete, so no bank can pay
into it, and BellBank cannot correct a client: it has to be deleted and
created again. Fixing that meant editing the live database by hand.

These endpoints do it properly, for admins only:

  * find a customer and see what is held for them (government identifiers
    only ever as their last four digits);
  * correct their name, date of birth, gender or NIN;
  * ask the bank whether their account can receive money;
  * replace their account number once BellBank has deleted the old client.

Every change needs a reason and is written to admin_audit_logs with the
admin who made it.
"""
import json
import re
import uuid
from datetime import date, datetime

from flask import jsonify, request
from sqlalchemy import func, or_
from sqlalchemy.exc import DataError, DisconnectionError, IntegrityError, \
    OperationalError

from ..auth import caller_id
from ..models import (AdminAuditLogModel, AdminModel, CurrencyModel, KYCModel,
                      MerchantModel, UserModel, VirtualAccountNumberModel,
                      WalletModel, db)
from ..services import account_health
from ..services.registration import RegistrationError
from ..utilities import decrypt_identifier, encrypt_identifier, \
    hash_identifier

_DB_ERRORS = (DataError, DisconnectionError, IntegrityError,
              OperationalError)

MIN_REASON = 10
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z' .-]{0,59}$")
GENDERS = ('male', 'female')


def _error(code, status_message, message, data=None):
    body = {'code': code, 'status_message': status_message,
            'message': message}
    if data is not None:
        body['data'] = data
    return jsonify(body), code


def _last4(token):
    """The last four digits of an encrypted identifier, or None."""
    try:
        value = decrypt_identifier(token) if token else None
    except Exception:
        return None
    if not value:
        return None
    return str(value)[-4:]


def _ngn_account(user_id):
    currency = CurrencyModel.query.filter_by(short_code='ngn').first()
    if not currency:
        return None, None
    account = VirtualAccountNumberModel.query.filter_by(
        user_id=user_id, currency_id=currency.id).first()
    return currency, account


def _account_payload(account):
    if not account:
        return None
    return {
        'account_number': account.account_number,
        'bank_name': account.account_bank_name,
        'status': account.status,
        'is_active': bool(account.is_active),
        'created_at': account.created_at.isoformat()
        if account.created_at else None,
    }


def _summary(user, account=None, merchant=None):
    return {
        'id': str(user.id),
        'first_name': user.first_name,
        'middle_name': user.middle_name,
        'last_name': user.last_name,
        'email_address': user.email_address,
        'mobile_number': user.mobile_number,
        'business_name': merchant.business_name if merchant else None,
        'account_number': account.account_number if account else None,
    }


def _audit(user_id, action, changes, reason):
    db.session.add(AdminAuditLogModel(
        admin_id=uuid.UUID(caller_id()), user_id=user_id, action=action,
        changes=json.dumps(changes, default=str, sort_keys=True),
        reason=reason))


def _reason():
    reason = str((request.get_json(silent=True) or {}).get('reason')
                 or '').strip()
    if len(reason) < MIN_REASON:
        return None
    return reason[:1000]


class AdminCustomerResource:
    """ Admin-only identity and bank-account repair """

    @staticmethod
    def search():
        """GET /admin/customers?q=  by email, phone, username, name or
        account number. At most 20 results."""
        q = str(request.args.get('q') or '').strip()

        if len(q) < 3:
            return _error(400, 'bad request',
                          'type at least 3 characters to search')

        try:
            like = f'%{q.lower()}%'
            # The || operator, which Postgres and SQLite both understand.
            full_name = func.lower(
                UserModel.first_name + ' ' + UserModel.last_name)
            by_account = db.session.query(VirtualAccountNumberModel.user_id) \
                .filter(VirtualAccountNumberModel.account_number == q)

            users = UserModel.query.filter(
                UserModel.deleted.isnot(True),
                or_(func.lower(UserModel.email_address).like(like),
                    func.lower(UserModel.username).like(like),
                    UserModel.mobile_number.like(f'%{q}%'),
                    full_name.like(like),
                    UserModel.id.in_(by_account))
            ).order_by(UserModel.created_at.desc()).limit(20).all()

            results = []
            for user in users:
                _, account = _ngn_account(user.id)
                merchant = MerchantModel.query.filter_by(
                    user_id=user.id, is_active=True).first()
                results.append(_summary(user, account, merchant))

            return jsonify({'code': 200, 'status_message': 'success',
                            'data': results}), 200

        except _DB_ERRORS as e:
            db.session.rollback()
            print(f'[admin] search failed: {type(e).__name__}')
            return _error(500, 'database error', 'could not search customers')

    @staticmethod
    def read_one(id):
        """GET /admin/customers/<id>  everything a staff member needs to
        compare against the customer's BVN record, plus the change history."""
        try:
            user = UserModel.query.filter_by(id=id).first()
            if not user:
                return _error(404, 'not found', 'no customer was found')

            kyc = KYCModel.query.filter_by(user_id=user.id).first()
            _, account = _ngn_account(user.id)
            merchant = MerchantModel.query.filter_by(
                user_id=user.id, is_active=True).first()

            logs = AdminAuditLogModel.query.filter_by(user_id=user.id) \
                .order_by(AdminAuditLogModel.created_at.desc()).limit(50).all()
            admins = {str(a.id): a for a in AdminModel.query.filter(
                AdminModel.id.in_({l.admin_id for l in logs})).all()} \
                if logs else {}

            history = []
            for log in logs:
                admin = admins.get(str(log.admin_id))
                try:
                    changes = json.loads(log.changes or '{}')
                except ValueError:
                    changes = {}
                history.append({
                    'id': str(log.id),
                    'action': log.action,
                    'changes': changes,
                    'reason': log.reason,
                    'created_at': log.created_at.isoformat(),
                    'admin': (f'{admin.first_name} {admin.last_name}'
                              if admin else 'unknown admin'),
                })

            data = _summary(user, account, merchant)
            data.update({
                'gender': user.gender,
                'date_of_birth': user.date_of_birth.isoformat()
                if user.date_of_birth else None,
                'email_verified': bool(user.email_verified),
                'account_active': bool(user.account_active),
                'created_at': user.created_at.isoformat()
                if user.created_at else None,
                'kyc': {
                    'bvn_last4': _last4(kyc.bvn) if kyc else None,
                    'nin_last4': _last4(kyc.nin) if kyc else None,
                    'address': kyc.address if kyc else None,
                    'tier': kyc.tier if kyc else 0,
                },
                'bank_account': _account_payload(account),
                'history': history,
            })

            return jsonify({'code': 200, 'status_message': 'success',
                            'data': data}), 200

        except _DB_ERRORS:
            db.session.rollback()
            return _error(500, 'database error', 'could not load customer')

    @staticmethod
    def update_identity(id):
        """PUT /admin/customers/<id>/identity

        Body: any of first_name, middle_name, last_name, date_of_birth
        (YYYY-MM-DD), gender, nin; and reason (required). Only the fields sent
        are changed. This does not touch the bank: once BellBank has deleted
        the old client, recreate the account to send the corrected details.
        """
        body = request.get_json(silent=True) or {}
        reason = _reason()
        if not reason:
            return _error(400, 'bad request',
                          f'give a reason of at least {MIN_REASON} characters')

        try:
            user = UserModel.query.filter_by(id=id).first()
            if not user:
                return _error(404, 'not found', 'no customer was found')

            kyc = KYCModel.query.filter_by(user_id=user.id).first()
            changes = {}

            for field in ('first_name', 'last_name', 'middle_name'):
                if field not in body:
                    continue
                value = str(body.get(field) or '').strip()
                value = re.sub(r'\s+', ' ', value)
                if field == 'middle_name' and not value:
                    value = None
                elif not NAME_RE.match(value):
                    return _error(400, 'bad request',
                                  f'{field.replace("_", " ")} must be '
                                  'letters only (and spaces, hyphens or '
                                  'apostrophes)')
                if (getattr(user, field) or None) != value:
                    changes[field] = {'from': getattr(user, field),
                                      'to': value}
                    setattr(user, field, value)

            if 'date_of_birth' in body:
                try:
                    dob = datetime.strptime(
                        str(body.get('date_of_birth')), '%Y-%m-%d').date()
                except ValueError:
                    return _error(400, 'bad request',
                                  'date of birth must be YYYY-MM-DD')
                today = date.today()
                age = today.year - dob.year - (
                    (today.month, today.day) < (dob.month, dob.day))
                if age < 18 or age > 120:
                    return _error(400, 'bad request',
                                  'date of birth must make the customer '
                                  '18 or over')
                current = user.date_of_birth
                if hasattr(current, 'date'):
                    current = current.date() if isinstance(
                        current, datetime) else current
                if current != dob:
                    changes['date_of_birth'] = {
                        'from': current.isoformat() if current else None,
                        'to': dob.isoformat()}
                    user.date_of_birth = dob

            if 'gender' in body:
                gender = str(body.get('gender') or '').strip().lower()
                if gender not in GENDERS:
                    return _error(400, 'bad request',
                                  'gender must be male or female')
                if str(user.gender or '').lower() != gender:
                    changes['gender'] = {'from': user.gender, 'to': gender}
                    user.gender = gender

            if 'nin' in body:
                nin = ''.join(str(body.get('nin') or '').split())
                if not re.fullmatch(r'\d{11}', nin):
                    return _error(400, 'bad request',
                                  'nin must be 11 digits')
                if not kyc:
                    return _error(409, 'conflict',
                                  'this customer has not started kyc')
                nin_hash = hash_identifier(nin)
                if kyc.nin_hash != nin_hash:
                    taken = KYCModel.query.filter(
                        KYCModel.nin_hash == nin_hash,
                        KYCModel.user_id != user.id).first()
                    if taken:
                        return _error(409, 'conflict',
                                      'that nin belongs to another account')
                    kyc.nin = encrypt_identifier(nin)
                    kyc.nin_hash = nin_hash
                    kyc.nin_present = True
                    # Never the value: only that it changed, and its tail.
                    changes['nin'] = {'changed': True,
                                      'to_last4': nin[-4:]}
                    db.session.add(kyc)

            if not changes:
                return _error(400, 'bad request',
                              'nothing to change: every value sent matches '
                              'what is already held')

            db.session.add(user)
            _audit(user.id, 'identity.update', changes, reason)
            db.session.commit()

            return jsonify({'code': 200, 'status_message': 'success',
                            'message': 'identity updated',
                            'data': {'changed': sorted(changes)}}), 200

        except _DB_ERRORS:
            db.session.rollback()
            return _error(500, 'database error', 'could not update identity')

    @staticmethod
    def check_account(id):
        """POST /admin/customers/<id>/bank-account/check

        Runs the name enquiry a paying bank would, without the cache."""
        user = UserModel.query.filter_by(id=id).first()
        if not user:
            return _error(404, 'not found', 'no customer was found')

        _, account = _ngn_account(user.id)
        if not account:
            return _error(404, 'not found',
                          'this customer has no account number yet')

        result = account_health.check_receiving(account.account_number,
                                                use_cache=False)
        return jsonify({'code': 200, 'status_message': 'success',
                        'data': result}), 200

    @staticmethod
    def recreate_account(id):
        """POST /admin/customers/<id>/bank-account/recreate

        Body: confirm_account_number (must equal the current one) and reason.

        Replaces the customer's account number with a new one created from
        their current details. Only works once BellBank has deleted the old
        client: if BellBank still has it, it hands back the same account and
        nothing is changed.
        """
        body = request.get_json(silent=True) or {}
        reason = _reason()
        if not reason:
            return _error(400, 'bad request',
                          f'give a reason of at least {MIN_REASON} characters')

        try:
            user = UserModel.query.filter_by(id=id).first()
            if not user:
                return _error(404, 'not found', 'no customer was found')

            kyc = KYCModel.query.filter_by(user_id=user.id).first()
            if not kyc or not kyc.bvn or not kyc.address:
                return _error(409, 'conflict',
                              'this customer has not finished kyc')

            currency, old = _ngn_account(user.id)
            if not currency:
                return _error(500, 'server error',
                              'ngn currency is not configured')
            if not old:
                return _error(404, 'not found',
                              'this customer has no account number to '
                              'replace')

            confirm = ''.join(c for c in str(
                body.get('confirm_account_number') or '') if c.isdigit())
            if confirm != old.account_number:
                return _error(400, 'bad request',
                              'type the current account number to confirm')

            wallet = WalletModel.query.filter_by(
                user_id=user.id, currency_id=currency.id).first()
            if not wallet:
                return _error(404, 'not found', 'no ngn wallet to provision')

            retired = _account_payload(old)
            retired.update({'reference': old.reference,
                            'virtual_account_id': old.virtual_account_id})

            # Removed in this transaction only: if anything below fails the
            # rollback puts it back exactly as it was.
            db.session.delete(old)
            db.session.flush()

            from ..services.virtual_account import \
                provision_ngn_virtual_account

            try:
                provision_ngn_virtual_account(
                    user, wallet, decrypt_identifier(kyc.bvn), kyc.address,
                    currency.id, nin=decrypt_identifier(kyc.nin))
                db.session.flush()
            except RegistrationError as e:
                db.session.rollback()
                return _error(e.code if isinstance(e.code, int) else 502,
                              'bad gateway',
                              f'the bank refused: {e.message}. Nothing was '
                              'changed.')

            new = VirtualAccountNumberModel.query.filter_by(
                user_id=user.id, currency_id=currency.id).first()

            if not new or new.account_number == retired['account_number']:
                db.session.rollback()
                return _error(409, 'conflict',
                              'BellBank still has the old client and gave '
                              'back the same account. Ask BellBank to delete '
                              'the client first. Nothing was changed.')

            _audit(user.id, 'bank_account.recreate', {
                'account_number': {'from': retired['account_number'],
                                   'to': new.account_number},
                'retired': retired,
            }, reason)
            db.session.commit()

            account_health.forget(retired['account_number'])
            account_health.forget(new.account_number)

            return jsonify({'code': 200, 'status_message': 'success',
                            'message': 'account number replaced',
                            'data': _account_payload(new)}), 200

        except _DB_ERRORS:
            db.session.rollback()
            return _error(500, 'database error',
                          'could not replace the account; nothing was changed')
