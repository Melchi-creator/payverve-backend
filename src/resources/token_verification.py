"""
src/resources/token_verification.py
This module contains the TokenVerificationRepository class, which is used to interact with the TokenVerificationModel
"""
import secrets
from datetime import datetime, timedelta
from hmac import compare_digest

from flask import jsonify, render_template
from flask_restful import Resource
from flask_restful.reqparse import Argument
from psycopg2 import InternalError, OperationalError, ProgrammingError
from sqlalchemy.exc import DBAPIError, DisconnectionError

import config
from ..middlewares import MailtrapHelper
from ..models import AdminModel, UserModel
from ..models.token_verification import TokenVerificationModel
from ..utilities import Cryptographer, hash_identifier, parse_params
from ..value_object import EmailCheck, PasswordValidation


# Password reset codes live apart from email verification codes, which also
# use this table, so one can never be accepted as the other.
RESET_CHANNEL = 'password_reset'
# One row per wrong code, counted to cancel a reset that is being guessed.
RESET_FAILURE_CHANNEL = 'password_reset_failure'
# Wrong codes sent without an email address cannot be tied to an account, so
# they are counted together under this contact.
CODE_ONLY_CONTACT = '*code-only*'
MAX_RESET_ATTEMPTS = 5
MAX_CODE_ONLY_MISSES = 30
CODE_ONLY_WINDOW = 900  # seconds


def _reset_wrong_code():
    return jsonify({
        'code': 400,
        'status_message': 'bad request',
        'message': 'verification code does not match, try again'
    }), 400


def _record_reset_miss(contact):
    # noinspection PyArgumentList
    TokenVerificationModel(
        channel=RESET_FAILURE_CHANNEL,
        channel_contact=contact,
        code_sent='',
        expiration_time=0,
        timestamp=datetime.now(),
        status='failed',
    ).save()


class TokenVerification(Resource):
    """ this class is used to interact with the TokenVerificationModel """

    @staticmethod
    def read():
        """ this method is used to get all the token verifications """

        try:

            token_verifications = TokenVerificationModel.query.order_by(
                TokenVerificationModel.created_at.desc()).all()

            if not token_verifications:
                return jsonify({
                    'code': 404,
                    'status_message': 'not found',
                    'message': 'no token found'
                }), 404

            data = [
                {
                    'id': token_verification.id,
                    'channel': token_verification.channel,
                    'channel_contact': token_verification.channel_contact,
                    # The one-time code is never returned, not even to an
                    # admin: a live OTP plus the contact it was sent to is
                    # enough to take over the account it belongs to.
                    'expiration_time': token_verification.expiration_time,
                    'timestamp': token_verification.timestamp,
                    'status': token_verification.status,
                    'created_at': token_verification.created_at.strftime("%d %b %Y, %I:%M %p"),
                    'updated_at': token_verification.updated_at.strftime("%d %b %Y, %I:%M %p") if token_verification.updated_at else None,
                }
                for token_verification in token_verifications
            ]

            return jsonify({
                'code': 200,
                'status_message': 'successful',
                'data': data
            }), 200

        except (ProgrammingError, DBAPIError, DisconnectionError, InternalError, OperationalError):
            return jsonify({
                "code": 500,
                'status_message': 'database error',
                'message': "this error is a database error",
            }), 500

    @staticmethod
    @parse_params(
        Argument("email_address", location="json", required=True),
    )
    def request_password_reset(email_address):
        """ """

        try:

            EmailCheck(email_address)

            checked_user = None

            checked_customer = UserModel.query.filter_by(
                email_address=email_address).first()

            if checked_customer:
                checked_user = checked_customer

            checked_admin = AdminModel.query.filter_by(
                email_address=email_address).first()

            if checked_admin:
                checked_user = checked_admin

            if not checked_user:
                return jsonify({
                    'code': 404,
                    'status_message': 'not_found',
                    'message': f'{email_address} email address does not have an account'
                }), 404

            if not checked_user.email_verified:
                return jsonify({
                    "code": 403,
                    'status_message': "forbidden",
                    'message': "User is not verified"
                }), 403

            if not checked_user.account_active:
                return jsonify({
                    "code": 403,
                    'status_message': "forbidden",
                    'message': "Your account is not active"
                }), 403

            if checked_user.deleted:
                return jsonify({
                    "code": 403,
                    'status_message': "forbidden",
                    'message': "Your account has been deleted"
                }), 403

            verification_code = str(secrets.randbelow(1000000)).zfill(6)

            # Only the newest code for an account is good: retire the rest,
            # so an older email cannot be used and guesses are not spread
            # across several live codes.
            TokenVerificationModel.query.filter_by(
                channel=RESET_CHANNEL,
                channel_contact=checked_user.email_address,
                status='pending',
            ).update({'status': 'expired'})

            # The code is never printed: in production that put a live reset
            # code in the logs, where anyone with log access could take over
            # any account. Local development reads it from the email (or
            # Mailtrap's sandbox) like everyone else.
            # noinspection PyArgumentList
            new_verification_code = TokenVerificationModel(
                channel=RESET_CHANNEL,
                channel_contact=checked_user.email_address,
                code_sent=Cryptographer.encrypt(verification_code),
                expiration_time=900,
                timestamp=datetime.now(),
                status='pending'
            )

            new_verification_code.save()

            # A keyed hash, not the code: the column is only for finding the
            # account when an older app sends the code without the email.
            checked_user.password_reset_code = hash_identifier(verification_code)
            checked_user.save()

            expiry_time = new_verification_code.timestamp + \
                timedelta(seconds=new_verification_code.expiration_time)
            current_year = datetime.now().year

            endpoint = '/send'
            receipient = [
                {"email": checked_user.email_address,
                 "name": f"{checked_user.first_name} {checked_user.last_name}"},
            ]
            subject = "Password Reset Notification"
            mail_status_message = render_template(
                'customer/password_reset.html',
                first_name=checked_user.first_name,
                last_name=checked_user.last_name,
                user_email_address=checked_user.email_address,
                current_year=current_year,
                expiry_time=expiry_time.strftime("%I:%M %p"),
                verification_code=verification_code
            )

            MailtrapHelper.mailtrap_email_sender(config.mailtrap_payverve_security_name,
                                                 config.mailtrap_payverve_security_email,
                                                 endpoint,
                                                 receipient,
                                                 subject,
                                                 mail_status_message)

            return jsonify({
                'code': 200,
                'status_message': 'success',
                'message': f'password reset code has been sent to {checked_user.email_address}'
            }), 200

        except InternalError:
            return jsonify({
                'code': 500,
                'status_message': 'internal server - internal server error',
                'message': 'could not fetch data'
            }), 500

        except (OperationalError, DisconnectionError):
            return jsonify({
                'code': 500,
                'status_message': 'database error - operation and disconnection error',
                'message': 'could not fetch data'
            }), 500

        except ProgrammingError:
            return jsonify({
                'code': 500,
                'status_message': 'database error - programming error',
                'message': 'could not fetch table'
            }), 500

        except ValueError as e:
            return jsonify({
                'code': 400,
                'status_message': 'bad request - value error',
                'message': str(e)
            }), 400

        except TypeError as e:
            return jsonify({
                'code': 400,
                'status_message': 'bad request - type error',
                'message': str(e)
            }), 400

    @staticmethod
    @parse_params(
        Argument("password", location="json", required=True),
        Argument("verification_code", location="json", required=True),
        Argument("email_address", location="json", required=False),
    )
    def verify_password_reset(password, verification_code, email_address=None):
        """Set a new password from the code emailed by request_password_reset.

        Send email_address with the code. The account is found by its email
        and that reset accepts MAX_RESET_ATTEMPTS wrong codes before it is
        cancelled, so a code cannot be guessed. Without an email (apps built
        before this change) the account is found by the code itself; those
        guesses are capped across the whole service instead, and the path is
        refused outright once PASSWORD_RESET_REQUIRE_EMAIL is true.
        """

        try:
            verification_code = str(verification_code or '').strip()
            email_address = str(email_address or '').strip() or None

            if len(verification_code) != 6 or not verification_code.isdigit():
                return _reset_wrong_code()

            if not password:
                return jsonify({
                    "code": 400,
                    'status_message': "Bad request",
                    'message': "New password is required"
                }), 400

            PasswordValidation(password)

            if email_address:
                checked_user = (
                    UserModel.query.filter_by(email_address=email_address).first()
                    or AdminModel.query.filter_by(email_address=email_address).first())
            elif config.password_reset_require_email:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'email_address is required with the verification code'
                }), 400
            else:
                since = datetime.now() - timedelta(seconds=CODE_ONLY_WINDOW)
                recent_misses = TokenVerificationModel.query.filter(
                    TokenVerificationModel.channel == RESET_FAILURE_CHANNEL,
                    TokenVerificationModel.channel_contact == CODE_ONLY_CONTACT,
                    TokenVerificationModel.timestamp >= since,
                ).count()
                if recent_misses >= MAX_CODE_ONLY_MISSES:
                    return jsonify({
                        'code': 429,
                        'status_message': 'too many requests',
                        'message': 'too many incorrect codes, please try again later'
                    }), 429

                code_hash = hash_identifier(verification_code)
                checked_user = (
                    UserModel.query.filter_by(password_reset_code=code_hash).first()
                    or AdminModel.query.filter_by(password_reset_code=code_hash).first())
                if not checked_user:
                    _record_reset_miss(CODE_ONLY_CONTACT)
                    return _reset_wrong_code()

            if not checked_user or checked_user.deleted \
                    or not checked_user.email_verified \
                    or not checked_user.account_active:
                # One answer for every account that cannot reset, so this
                # endpoint does not reveal which emails are registered.
                return _reset_wrong_code()

            confirmation = TokenVerificationModel.query.filter_by(
                channel=RESET_CHANNEL,
                channel_contact=checked_user.email_address,
                status='pending',
            ).order_by(TokenVerificationModel.created_at.desc()).first()

            if not confirmation:
                return _reset_wrong_code()

            expected_expiry = confirmation.timestamp + \
                timedelta(seconds=confirmation.expiration_time)

            if expected_expiry < datetime.now():
                confirmation.status = 'expired'
                confirmation.save()
                return jsonify({
                    'code': 403,
                    'status_message': 'forbidden',
                    'message': 'this code has expired'
                }), 403

            sent = Cryptographer.decrypt(confirmation.code_sent)

            if not compare_digest(sent, verification_code):
                _record_reset_miss(checked_user.email_address)
                misses = TokenVerificationModel.query.filter(
                    TokenVerificationModel.channel == RESET_FAILURE_CHANNEL,
                    TokenVerificationModel.channel_contact == checked_user.email_address,
                    TokenVerificationModel.timestamp >= confirmation.timestamp,
                ).count()
                if misses >= MAX_RESET_ATTEMPTS:
                    confirmation.status = 'expired'
                    confirmation.save()
                    checked_user.password_reset_code = None
                    checked_user.save()
                    return jsonify({
                        'code': 403,
                        'status_message': 'forbidden',
                        'message': 'too many incorrect codes, this code has expired'
                    }), 403
                return _reset_wrong_code()

            confirmation.status = 'verified'
            confirmation.save()

            checked_user.set_password(password)
            checked_user.password_reset_code = None
            checked_user.save()

            return jsonify({
                'code': 200,
                'status_message': 'success',
                'message': 'password reset successful'
            }), 200

        except InternalError:
            return jsonify({
                'code': 500,
                'status_message': 'internal server - internal server error',
                'message': 'could not fetch data'
            }), 500

        except (OperationalError, DisconnectionError):
            return jsonify({
                'code': 500,
                'status_message': 'database error - operation and disconnection error',
                'message': 'could not fetch data'
            }), 500

        except ProgrammingError:
            return jsonify({
                'code': 500,
                'status_message': 'database error - programming error',
                'message': 'could not fetch table'
            }), 500

        except ValueError as e:
            return jsonify({
                'code': 400,
                'status_message': 'bad request - value error',
                'message': str(e)
            }), 400

        except TypeError as e:
            return jsonify({
                'code': 400,
                'status_message': 'bad request - type error',
                'message': str(e)
            }), 400
