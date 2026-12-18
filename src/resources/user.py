"""
src/resources/user.py
This module defines the UserResource class, which provides CRUD operations for user accounts.
It includes methods for creating, reading, updating, and deleting user accounts,
as well as handling errors related to database operations.
"""
import secrets
import string
from datetime import datetime, timedelta
from secrets import compare_digest
from typing import Dict

import requests
from flask import jsonify, render_template, request
from flask_restful import Resource
from flask_restful.reqparse import Argument
from sqlalchemy.exc import DBAPIError, DataError, \
    DisconnectionError, \
    IntegrityError, InternalError, \
    OperationalError, \
    ProgrammingError, SQLAlchemyError

import config
from .notification import NotificationResource
from ..dto import UserDTOCreate
from ..auth import (caller_id, caller_is_admin, forbidden, not_found,
                    owns)
from ..middlewares import MailtrapHelper
from ..models import CurrencyModel, KYCModel, UserModel, WalletModel, db
from ..services import registration, virtual_account
from ..models.token_verification import TokenVerificationModel
from ..utilities import Cryptographer, parse_params, pin_digits, run_detached
from ..value_object import EmailCheck, MinimumBalance, MobileNumberCheck, PasswordValidation, UsernameCheck


def _bad_request(message):
    return jsonify({
        'code': 400,
        'status_message': 'bad request',
        'message': message
    }), 400


def _bvn_verified(user):
    kyc = KYCModel.query.filter_by(user_id=user.id).first()
    return bool(kyc and kyc.bvn_present)


def _identity_changes(user, fields):
    """The identity fields this request would actually change, validated.

    Returns {attribute: new value} -- only values that differ from what is
    stored, so a form that re-sends unchanged details is not refused by the
    lock after BVN verification -- or a 400 response tuple.
    """
    changes = {}

    for name in ('first_name', 'last_name', 'middle_name'):
        value = fields.get(name)

        if value is None:
            continue

        value = str(value).strip()

        # Middle name is optional and may be cleared; the others may not.
        if not value and name != 'middle_name':
            return _bad_request(f"{name.replace('_', ' ')} cannot be empty")

        value = value or None

        if value != (getattr(user, name) or None):
            changes[name] = value

    gender = fields.get('gender')

    if gender is not None:
        gender = str(gender).strip().lower()

        if gender not in ('male', 'female'):
            return _bad_request("gender must be either 'male' or 'female'")

        if gender != str(user.gender or '').strip().lower():
            changes['gender'] = gender

    dob = fields.get('date_of_birth')

    if dob is not None:
        try:
            dob = datetime.strptime(str(dob).strip(), '%Y-%m-%d').date()
        except ValueError:
            return _bad_request('date of birth must be in the format '
                                'YYYY-MM-DD')

        # The same rule registration applies.
        if datetime.now().year - dob.year < 18:
            return _bad_request('you must be 18 years and above')

        held = user.date_of_birth
        held = held.date() if isinstance(held, datetime) else held

        if dob != held:
            changes['date_of_birth'] = dob

    return changes


class UserResource(Resource):
    """ This class is concerned with User Resources """

    @staticmethod
    def create():
        """ Creates users account """

        try:

            if not request.is_json:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'request must be in json format'
                }), 400

            user_payload: Dict = request.get_json()

            if not user_payload:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'no data provided in the request body'
                }), 400

            user_data: UserDTOCreate = UserDTOCreate(**user_payload)

            EmailCheck(user_data.email_address)
            PasswordValidation(user_data.password)
            MobileNumberCheck(user_data.mobile_number)
            UsernameCheck(user_data.username)

            user_model = UserModel.query

            if user_model.filter_by(email_address=user_data.email_address).first():
                return jsonify({
                    'code': 409,
                    'status_message': 'conflict',
                    'message': 'email address already has an account'
                }), 409

            if user_model.filter_by(mobile_number=user_data.mobile_number).first():
                return jsonify({
                    'code': 409,
                    'status_message': 'conflict',
                    'message': 'mobile number already has an account'
                }), 409

            if user_model.filter_by(username=user_data.username.lower()).first():
                return jsonify({
                    'code': 409,
                    'status_message': 'conflict',
                    'message': 'username already exists'
                }), 409

            # Generate user_code (referral/identity code)
            alphabet = string.ascii_letters + string.digits
            user_code = ''.join(secrets.choice(alphabet) for _ in range(11))

            first_name = user_data.first_name.strip().title()
            last_name = user_data.last_name.strip().title()

            if len(user_data.mobile_number) > 10:
                user_data.mobile_number = user_data.mobile_number[-10:]

            # Signup talks to no payment provider at all.
            #
            # This used to authenticate with Flutterwave and create a customer
            # there purely to borrow its id as customer_code. Flutterwave does
            # not issue virtual accounts -- which is the whole reason accounts
            # are issued by BellBank -- and BellBank cannot issue one until a
            # bvn and address have been verified, which happens at KYC, not
            # here. So the provider call bought nothing at signup while giving
            # every registration four unbounded HTTP calls to stall on: one
            # slow upstream and the client gave up after 60s with no response.
            #
            # customer_code is now ours, generated like user_code above. It
            # identifies the customer in our own records and on the virtual
            # account row, and owes nothing to any provider.
            #
            # The Flutterwave implementation is deliberately kept intact in
            # middlewares/flutterwave_helper.py, dormant but ready, in case a
            # use is found for it. Nothing in the signup or account path calls
            # it any more.
            customer_code = ''.join(secrets.choice(alphabet) for _ in range(16))

            gender_check = ["male", "female"]
            if user_data.gender.lower() not in gender_check:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': "gender must be either 'male' or 'female'"
                }), 400

            # Parsed into a real date rather than handed to the column as a
            # string: date_of_birth is a DATE, and relying on the driver to
            # coerce it is a portability trap.
            parsed_date_of_birth = datetime.strptime(
                user_data.date_of_birth, "%Y-%m-%d").date()
            if datetime.now().year - parsed_date_of_birth.year < 18:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'you must be 18 years and above'
                }), 400

            # noinspection PyArgumentList
            new_user = UserModel(
                first_name=first_name,
                last_name=last_name,
                email_address=user_data.email_address,
                username=user_data.username.lower(),
                mobile_number=user_data.mobile_number,
                user_code=user_code,
                customer_code=customer_code,
                gender=user_data.gender.lower(),
                date_of_birth=parsed_date_of_birth
            )

            new_user.set_password(user_data.password)

            # One transaction for the whole signup. flush() assigns the user id
            # the wallet, referral and kyc rows need without committing, so any
            # failure below rolls the lot back. This replaced three HTTP calls
            # the app made to its own /ngn-wallets, /referrals and /kycs
            # endpoints, each of which committed on its own and left the earlier
            # steps stranded when a later one failed -- unpicked by compensating
            # deletes and a referral claw-back that debited the referrer even on
            # paths where nothing had been credited.
            db.session.add(new_user)
            db.session.flush()

            currency_id = registration.ngn_currency_id()
            wallet = registration.stage_ngn_wallet(new_user.id, currency_id)

            # BellBank issues an account against a verified identity, so a real
            # number can only be handed out at signup when the client sends a
            # bvn and address. Without them the wallet exists but stays
            # unprovisioned until KYC supplies them -- it is never given a
            # placeholder, because deposits are matched on that column.
            # A nin is required as well, not just a bvn: BellBank holds a
            # client created without one at accountTier null and refuses
            # inbound transfers to it at name enquiry, and there is no
            # endpoint to add it afterwards. Provisioning early without a
            # nin therefore burns the account permanently -- better to wait
            # for KYC, which collects it.
            if user_data.bvn and user_data.address and user_data.nin:
                virtual_account.provision_ngn_virtual_account(
                    new_user, wallet, user_data.bvn, user_data.address,
                    currency_id, nin=user_data.nin)

            if user_data.referral_code:
                referrer = UserModel.query.filter_by(
                    user_code=user_data.referral_code).first()

                if not referrer:
                    raise registration.RegistrationError(
                        404, 'not found',
                        'there is no user with that referral code')

                registration.stage_referral(referrer, new_user, currency_id)

            registration.stage_kyc(
                new_user.id,
                f"{new_user.first_name} {new_user.last_name}",
                new_user.mobile_number,
            )

            db.session.commit()

            # Everything below is a side effect of an account that already
            # exists. A template or Mailtrap failure here used to fall through
            # to the generic handlers and return 500 for a registration that
            # had in fact succeeded -- and the caller could not retry, because
            # the email address was taken. The user can request a new code from
            # the resend endpoint, so log and carry on.
            #
            # The two sends also used to run inline. Each is bounded at
            # MAILTRAP_TIMEOUT = (10, 20), so a slow upstream could hold the
            # response for up to 60s: exactly the mobile client's receive
            # timeout, which reported "Something went wrong" for a signup that
            # had worked. The verification row is still written here, because
            # the code must exist before the caller is told to go and enter it,
            # and both templates are rendered here, because that needs the app
            # context. Only the network calls are handed off.
            try:
                verification_code = str(secrets.randbelow(1000000)).zfill(6)
                # Local-dev convenience only. Must stay behind is_dev: in
                # production this puts a live verification code in the logs, where
                # anyone with log access can use it.
                if config.is_dev:
                    print(f"[DEV] Verification code for "
                          f"{new_user.email_address}: {verification_code}")

                # noinspection PyArgumentList
                new_verification_code = TokenVerificationModel(
                    channel='email',
                    channel_contact=new_user.email_address,
                    code_sent=Cryptographer.encrypt(verification_code),
                    expiration_time=900,
                    timestamp=datetime.now(),
                    status='pending'
                )

                new_verification_code.save()

                expiry_time = new_verification_code.timestamp +                     timedelta(seconds=new_verification_code.expiration_time)
                current_year = datetime.now().year

                full_name = f"{new_user.first_name} {new_user.last_name}"
                recipient = [{"email": new_user.email_address,
                              "name": full_name}]

                verification_html = render_template(
                    'customer/email_verification.html',
                    first_name=new_user.first_name,
                    last_name=new_user.last_name,
                    verification_code=verification_code,
                    user_email_address=new_user.email_address,
                    current_year=current_year,
                    expiry_time=expiry_time.strftime("%I:%M %p"),
                )
                welcome_html = render_template(
                    'customer/email_welcome.html',
                    first_name=new_user.first_name,
                    last_name=new_user.last_name,
                    user_email_address=new_user.email_address,
                    current_year=current_year,
                )

                run_detached(
                    'signup-verification-email',
                    MailtrapHelper.mailtrap_email_sender,
                    config.mailtrap_payverve_security_name,
                    config.mailtrap_payverve_security_email,
                    '/send',
                    recipient,
                    f"{new_user.first_name} Confirm your Account",
                    verification_html,
                )
                run_detached(
                    'signup-welcome-email',
                    MailtrapHelper.mailtrap_email_sender,
                    config.mailtrap_payverve_eva_name,
                    config.mailtrap_payverve_eva_email,
                    '/send',
                    recipient,
                    f"Welcome to Payverve, {new_user.first_name} – Your Borderless Journey Starts Here 🌱",
                    welcome_html,
                )
            except Exception as e:
                db.session.rollback()
                print(f'[registration] account {new_user.email_address} was '
                      f'created but the verification email failed: {e}')

            return jsonify({
                'code': 201,
                'status_message': 'created',
                'message': 'account was successfully created'
            }), 201

        except registration.RegistrationError as e:
            # A signup step refused. Nothing was committed, so the rollback
            # leaves no half-registered user behind and no money moved.
            db.session.rollback()
            return jsonify(e.as_payload()), e.code

        except ValueError as e:
            db.session.rollback()
            return jsonify({'code': 400, 'status_message': 'bad request - value error', 'message': str(e)}), 400

        except TypeError as e:
            db.session.rollback()
            return jsonify({'code': 400, 'status_message': 'bad request - type error', 'message': str(e)}), 400

        except IntegrityError:
            db.session.rollback()
            return jsonify({
                'code': 409,
                'status_message': 'conflict - integrity error',
                'message': 'account already exists, phone number or email has been used'
            }), 409

        except DataError:
            db.session.rollback()
            return jsonify({'code': 400, 'status_message': 'bad request - data error', 'message': 'ensure input data are correct'}), 400

        except InternalError:
            db.session.rollback()
            return jsonify({'code': 500, 'status_message': 'internal server error', 'message': 'could not fetch data'}), 500

        except (OperationalError, DisconnectionError, SQLAlchemyError):
            db.session.rollback()
            return jsonify({'code': 500, 'status_message': 'database error', 'message': 'could not fetch data'}), 500

        except ProgrammingError:
            db.session.rollback()
            return jsonify({'code': 500, 'status_message': 'database error - programming error', 'message': 'could not fetch table'}), 500

    @staticmethod
    def read_all():
        """ Retrieve all users account """

        users = UserModel.query.all()

        # Was an unscoped dump of every row to any signed-in customer.
        # Filtered on the result rather than in the query so the existing
        # ordering and shape are untouched; these tables are small.
        if not caller_is_admin():
            _me = caller_id()
            users = [r for r in users
                      if str(getattr(r, 'id', None)) == _me]

        try:
            if not users:
                return jsonify({
                    'code': 404,
                    'status_message': 'data not found',
                    'message': 'no user account was found'
                }), 404

            data = []

            for user in users:
                data.append({
                    'id': user.id,
                    'first_name': user.first_name,
                    'last_name': user.last_name,
                    'middle_name': user.middle_name,
                    'username': user.username,
                    'email_address': user.email_address,
                    'mobile_number': user.mobile_number,
                    'gender': user.gender,
                    'date_of_birth': user.date_of_birth,
                    # 'house_number': user.house_number,
                    # 'street_name': user.street_name,
                    # 'city': user.city,
                    # 'state': user.state,
                    # 'zipcode': user.zipcode,
                    # 'country': user.country,
                    'photo': user.photo,
                    'customer_code': user.customer_code,
                    'deleted': user.deleted,
                    'deleted_date': user.deleted_date.strftime("%d %b %Y, %I:%M %p") if user.deleted_date else None,
                    'email_verified': user.email_verified,
                    'account_active': user.account_active,
                    'kyc_level': user.kyc.tier,
                    'created_at': user.created_at.strftime("%d %b %Y, %I:%M %p"),
                    'updated_at': user.updated_at.strftime("%d %b %Y, %I:%M %p") if user.updated_at else None,
                })

            return jsonify({
                'code': 200,
                'status_message': 'success',
                'data': data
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

    @staticmethod
    def read_one(id=None):
        """ Retrieve a user account by id """

        user = UserModel.query.filter_by(id=id).first()

        try:
            # the id in the path was trusted outright, with no check that it belongs to the caller.
            if not owns(id):
                return not_found(
                    'no user account was found')

            if not user:
                return jsonify({
                    'code': 404,
                    'status_message': 'data not found',
                    'message': 'no user account was found'
                }), 404

            data = {
                'id': user.id,
                'first_name': user.first_name,
                'last_name': user.last_name,
                'middle_name': user.middle_name,
                'username': user.username,
                'email_address': user.email_address,
                'mobile_number': user.mobile_number,
                'gender': user.gender,
                'date_of_birth': user.date_of_birth,
                # 'house_number': user.house_number,
                # 'street_name': user.street_name,
                # 'city': user.city,
                # 'state': user.state,
                # 'zipcode': user.zipcode,
                # 'country': user.country,
                'photo': user.photo,
                'customer_code': user.customer_code,
                'deleted': user.deleted,
                'deleted_date': user.deleted_date.strftime("%d %b %Y, %I:%M %p") if user.deleted_date else None,
                'email_verified': user.email_verified,
                'account_active': user.account_active,
                'kyc_level': user.kyc.tier,
                'created_at': user.created_at.strftime("%d %b %Y, %I:%M %p"),
                'updated_at': user.updated_at.strftime("%d %b %Y, %I:%M %p") if user.updated_at else None,
            }

            return jsonify({
                'code': 200,
                'status_message': 'success',
                'data': data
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

    @staticmethod
    @parse_params(
        Argument("first_name", location="json"),
        Argument("last_name", location="json"),
        Argument("middle_name", location="json"),
        Argument("email_address", location="json"),
        Argument("mobile_number", location="json"),
        Argument("gender", location="json"),
        Argument("date_of_birth", location="json"),
        # Argument("house_number", location="json"),
        # Argument("street_name", location="json"),
        # Argument("city", location="json"),
        # Argument("state", location="json"),
        # Argument("zipcode", location="json"),
        # Argument("country", location="json"),
        Argument("photo", location="json"),
        Argument("username", location="json"),
    )
    def update(id=None, **fields):
        """ Updates a user account by id """

        user = UserModel.query.filter_by(id=id).first()

        try:
            # the id in the path was trusted outright, with no check that it belongs to the caller.
            if not owns(id):
                return forbidden(
                    'you cannot modify another customer account')

            if not user:
                return jsonify({
                    'code': 404,
                    'status_message': 'data not found',
                    'message': 'no user account was found'
                }), 404

            # Name, date of birth and gender are what the BVN check compared.
            # Until the BVN is verified the customer may correct them -- that
            # is how a mismatch at the KYC step gets fixed. After it, they are
            # locked: changing them would leave the account disagreeing with
            # the BVN record and with the client already created at the bank.
            # Staff can still change them through the audited repair tool.
            identity = _identity_changes(user, fields)

            if isinstance(identity, tuple):
                return identity  # a validation error response

            if identity and _bvn_verified(user):
                return jsonify({
                    'code': 403,
                    'status_message': 'forbidden',
                    'message': 'your name, date of birth and gender are '
                               'locked once your bvn is verified, contact '
                               'support to change them',
                    'data': {'locked_fields': sorted(identity)}
                }), 403

            for name, value in identity.items():
                setattr(user, name, value)

            if 'email_address' in fields and fields['email_address'] is not None:
                user.email_address = fields['email_address']

            if 'mobile_number' in fields and fields['mobile_number'] is not None:
                user.mobile_number = fields['mobile_number']


            # if 'house_number' in fields and fields['house_number'] is not None:
            #     user.house_number = fields['house_number']
            #
            # if 'street_name' in fields and fields['street_name'] is not None:
            #     user.street_name = fields['street_name']
            #
            # if 'city' in fields and fields['city'] is not None:
            #     user.city = fields['city']
            #
            # if 'state' in fields and fields['state'] is not None:
            #     user.state = fields['state']
            #
            # if 'zipcode' in fields and fields['zipcode'] is not None:
            #     user.zipcode = fields['zipcode']
            #
            # if 'country' in fields and fields['country'] is not None:
            #     user.country = fields['country']

            if 'photo' in fields and fields['photo'] is not None:
                user.photo = fields['photo']

            if 'username' in fields and fields['username'] is not None:
                user.username = fields['username']

            user.save()
            #
            # if user.house_number is not None and user.street_name is not None and user.city is not None and user.state is not None and user.country is not None:
            #     user.kyc.address_present = True
            #     user.kyc.save()

            return jsonify({
                'code': 200,
                'status_message': 'success',
                'message': "user account was successfully updated",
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

    @staticmethod
    def delete(id=None):
        """ Retrieve and delete a user account by id """

        user = UserModel.query.filter_by(id=id).first()

        try:
            # the id in the path was trusted outright, with no check that it belongs to the caller.
            if not owns(id):
                return forbidden(
                    'you cannot delete another customer account')

            if not user:
                return jsonify({
                    'code': 404,
                    'status_message': 'data not found',
                    'message': 'no user account was found'
                }), 404

            if user.deleted:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'account is already staged for deleting'
                }), 400

            # user.deleted = True
            # user.deleted_date = datetime.now()
            # user.account_active = False
            # user.save()

            user.delete()

            return jsonify({
                'code': 200,
                'status_message': 'success',
                'message': 'account has been staged for deleting'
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

    @staticmethod
    @parse_params(
        Argument("email_address", location="json", required=True),
        Argument("verification_code", location="json", required=True),
    )
    def email_otp_base_verification(verification_code: str, email_address: str):
        """ this method is used to verify the email address of a user """

        try:

            EmailCheck(email_address)

            if len(verification_code) != 6:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'verification code must be 6 digits'
                }), 400

            customer = UserModel.query.filter_by(
                email_address=email_address).first()

            if not customer:
                return jsonify({
                    'code': 404,
                    'status_message': 'not found',
                    'message': f'no account with {email_address} was found'
                }), 404

            if customer.email_verified:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'this user is already verified'
                }), 400

            confirmation = TokenVerificationModel.query.filter_by(
                channel="email",
                channel_contact=email_address,
            ).order_by(TokenVerificationModel.created_at.desc()).first()

            if not confirmation:
                return jsonify({
                    'code': 404,
                    'status_message': 'not found',
                    'message': 'verification code not found'
                }), 400

            confirmation_code = confirmation.code_sent
            decrypt_confirmation_code = Cryptographer.decrypt(
                confirmation_code)

            if not compare_digest(decrypt_confirmation_code, verification_code):
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'verification code does not match, try again'
                }), 400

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

            if confirmation.status == "verified":
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'this code has been verified'
                }), 400

            confirmation.status = 'verified'
            confirmation.save()

            customer.email_verified = True
            customer.account_active = True
            customer.save()

            NotificationResource.store_nofication(
                title="Account Verified",
                body="Your account has been verified successfully",
                user_id=customer.id,
            )

            return jsonify({
                'code': 200,
                'status_message': 'successful',
                'message': 'verification was successful'
            }), 200

        except ValueError as e:
            return jsonify({
                'code': 500,
                'status_message': 'value error',
                'message': f'an incorrect value was inputted: {str(e)}',
            }), 500

        except DataError:
            return jsonify({
                'code': 400,
                'status_message': 'bad request',
                'message': 'this error is a datatype error',
            }), 400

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
    def resend_email_otp_base_verification(email_address: str):
        """ this method is used to resend the email verification token """
        print(">>>>>>>> ENTERED resend_email_otp_base_verification <<<<<<<<")

        try:

            EmailCheck(email_address)

            customer = UserModel.query.filter_by(
                email_address=email_address).first()

            if not customer:
                return jsonify({
                    'code': 404,
                    'status_message': 'not found',
                    'message': f'no account with {email_address} was found'
                }), 404

            if customer.email_verified:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'this user is already verified'
                }), 400

            confirmation = TokenVerificationModel.query.filter_by(
                channel="email",
                channel_contact=email_address,
                status='pending',
            ).order_by(TokenVerificationModel.created_at.desc()).first()
            print("3. confirmation =", confirmation)
            if confirmation:
                expected_expiry = confirmation.timestamp + \
                    timedelta(seconds=confirmation.expiration_time)

                if expected_expiry > datetime.now():
                    print("6. Generating OTP")
                    return jsonify({
                        'code': 400,
                        'status_message': 'bad request',
                        'message': 'the previous code has not expire yet'
                    }), 400
            if confirmation:
                confirmation.status = 'expired'
                confirmation.save()

            # resend verification email

            verification_code = str(secrets.randbelow(1000000)).zfill(6)
            # Local-dev convenience only; see the note in create().
            if config.is_dev:
                print(f"[DEV] Resend verification code: {verification_code}")

            # noinspection PyArgumentList
            new_verification_code = TokenVerificationModel(
                channel='email',
                channel_contact=email_address,
                code_sent=Cryptographer.encrypt(verification_code),
                expiration_time=900,
                timestamp=datetime.now(),
                status='pending'
            )

            new_verification_code.save()

            expiry_time = new_verification_code.timestamp + \
                timedelta(seconds=new_verification_code.expiration_time)

            current_year = datetime.now().year

            endpoint = '/send'
            receipient = [
                {"email": email_address,
                    "name": f"{customer.first_name} {customer.last_name}"},
            ]
            subject = f"{customer.first_name} Verify your Account"
            mail_status_message = render_template(
                'customer/email_verification.html',
                first_name=customer.first_name,
                last_name=customer.last_name,
                verification_code=verification_code,
                user_email_address=email_address,
                current_year=current_year,
                expiry_time=expiry_time.strftime("%I:%M %p"),
            )

            MailtrapHelper.mailtrap_email_sender(config.mailtrap_payverve_security_name,
                                                 config.mailtrap_payverve_security_email,
                                                 endpoint,
                                                 receipient,
                                                 subject,
                                                 mail_status_message)

            return jsonify({
                'code': 200,
                'status_message': 'successful',
                'message': 'verification code sent successfully'
            }), 200

        except ValueError as e:
            return jsonify({
                'code': 500,
                'status_message': 'value error',
                'message': f'an incorrect value was inputted: {str(e)}',
            }), 500

        except DataError:
            return jsonify({
                'code': 400,
                'status_message': 'bad request',
                'message': 'this error is a datatype error',
            }), 400

        except (ProgrammingError, DBAPIError, DisconnectionError, InternalError, OperationalError):
            return jsonify({
                "code": 500,
                'status_message': 'database error',
                'message': "this error is a database error",
            }), 500

    @staticmethod
    @parse_params(
        Argument("old_password", location="json", required=True),
        Argument("password", location="json", required=True),
    )
    def user_change_password(old_password: str, password: str, id=None):
        """ this method is used to change the password of a user """

        try:
            # the id in the path was trusted outright, with no check that it belongs to the caller.
            if not owns(id):
                return forbidden(
                    'you cannot change the password on another customer account')


            PasswordValidation(password)

            user = UserModel.query.filter_by(id=id).first()

            if not user:
                return jsonify({
                    'code': 404,
                    'status_message': 'data not found',
                    'message': 'no user account was found'
                }), 404

            old_password_check = user.check_password(old_password)

            if not old_password_check:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'old password is incorrect'
                }), 400

            if compare_digest(old_password, password):
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'old auth pin cannot be the same as the new auth pin'
                }), 400

            user.set_password(password)
            user.save()

            NotificationResource.store_nofication(
                title="Password Changed",
                body="Your password was changed successfully",
                user_id=user.id,
            )

            return jsonify({
                'code': 200,
                'status_message': 'success',
                'message': "password changed successfully"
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
        Argument("auth_pin", location="json", required=True, type=pin_digits),
    )
    def user_create_auth_pin(auth_pin, id=None):
        """ this method is used to create the auth pin of a user """

        try:
            # the owner id came from the URL and was trusted outright.
            if not owns(id):
                return forbidden(
                    'you cannot set a pin on another customer account')


            if auth_pin is None or len(str(auth_pin)) != 6:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'auth pin must be a 6 digit number'
                }), 400

            if not isinstance(auth_pin, str) or not auth_pin.isdigit():
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'auth pin must be a number'
                }), 400

            user = UserModel.query.filter_by(id=id).first()

            if not user:
                return jsonify({
                    'code': 404,
                    'status_message': 'data not found',
                    'message': 'no user account was found'
                }), 404

            auth_pin = str(auth_pin)

            user.set_auth_pin(str(auth_pin))
            user.save()

            NotificationResource.store_nofication(
                title="Authentication Pin Set",
                body="Your authentication pin was set successfully",
                user_id=user.id,
            )

            return jsonify({
                'code': 200,
                'status_message': 'success',
                'message': "Auth pin created successfully"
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
        Argument("old_auth_pin", location="json", required=True, type=pin_digits),
        Argument("auth_pin", location="json", required=True, type=pin_digits),
    )
    def user_change_auth_pin(old_auth_pin, auth_pin, id=None):
        """ this method is used to change the auth pin of a user """

        try:
            # the owner id came from the URL and was trusted outright.
            if not owns(id):
                return forbidden(
                    'you cannot change the pin on another customer account')


            if old_auth_pin is None or len(str(old_auth_pin)) != 6:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'old auth pin must be a 6 digit number'
                }), 400

            if auth_pin is None or len(str(auth_pin)) != 6:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'auth pin must be a 6 digit number'
                }), 400

            if not isinstance(old_auth_pin, str) or not old_auth_pin.isdigit():
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'old auth pin must be a number'
                }), 400

            if not isinstance(auth_pin, str) or not auth_pin.isdigit():
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'auth pin must be a number'
                }), 400

            user = UserModel.query.filter_by(id=id).first()

            if not user:
                return jsonify({
                    'code': 404,
                    'status_message': 'data not found',
                    'message': 'no user account was found'
                }), 404

            if not user.auth_pin:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'no auth pin set for this user, set/create one first'
                }), 400

            check_pin = user.check_auth_pin(str(old_auth_pin))

            if not check_pin:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'old auth pin is incorrect'
                }), 400

            if compare_digest(str(old_auth_pin), str(auth_pin)):
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'old auth pin cannot be the same as the new auth pin'
                }), 400

            auth_pin = str(auth_pin)

            user.set_auth_pin(str(auth_pin))
            user.save()

            NotificationResource.store_nofication(
                title="Authentication Pin Changed",
                body="Your authentication pin was changed successfully",
                user_id=user.id,
            )

            return jsonify({
                'code': 200,
                'status_message': 'success',
                'message': "auth pin changed successfully"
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
        Argument("transaction_pin", location="json", required=True, type=pin_digits),
    )
    def user_create_transaction_pin(transaction_pin, id=None):
        """ this method is used to create the transaction_pin of a user """

        try:
            # the owner id came from the URL and was trusted outright, so a
            # caller could set a transaction pin on any account that had none.
            if not owns(id):
                return forbidden(
                    'you cannot set a pin on another customer account')


            if transaction_pin is None or len(str(transaction_pin)) != 4:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'transaction pin must be a 4 digit number'
                }), 400

            if not isinstance(transaction_pin, str) or not transaction_pin.isdigit():
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'transaction pin must be a number'
                }), 400

            user = UserModel.query.filter_by(id=id).first()

            if not user:
                return jsonify({
                    'code': 404,
                    'status_message': 'data not found',
                    'message': 'no user account was found'
                }), 404

            user.set_transaction_pin(str(transaction_pin))
            user.save()

            NotificationResource.store_nofication(
                title="Transaction Pin Set",
                body="Your transaction pin was set successfully",
                user_id=user.id,
            )

            return jsonify({
                'code': 200,
                'status_message': 'success',
                'message': "Transaction pin created successfully"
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
        Argument("old_transaction_pin", location="json",
                 required=True, type=pin_digits),
        Argument("transaction_pin", location="json", required=True, type=pin_digits),
    )
    def user_change_transaction_pin(old_transaction_pin, transaction_pin, id=None):
        """ this method is used to change the transaction_pin of a user """

        try:
            # the owner id came from the URL and was trusted outright; the old
            # pin is verified, so this was a pin-guessing oracle.
            if not owns(id):
                return forbidden(
                    'you cannot change the pin on another customer account')


            if old_transaction_pin is None or len(str(old_transaction_pin)) != 4:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'old transaction pin must be a 4 digit number'
                }), 400

            if transaction_pin is None or len(str(transaction_pin)) != 4:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'transaction pin must be a 4 digit number'
                }), 400

            if not isinstance(old_transaction_pin, str) or not old_transaction_pin.isdigit():
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'old transaction pin must be a number'
                }), 400

            if not isinstance(transaction_pin, str) or not transaction_pin.isdigit():
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'transaction pin must be a number'
                }), 400

            user = UserModel.query.filter_by(id=id).first()

            if not user:
                return jsonify({
                    'code': 404,
                    'status_message': 'data not found',
                    'message': 'no user account was found'
                }), 404

            if not user.transaction_pin:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'you do not have a transaction pin, create one'
                }), 400

            old_transaction_pin_check = user.check_transaction_pin(
                str(old_transaction_pin))

            if not old_transaction_pin_check:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'old transaction pin is incorrect'
                }), 400

            if compare_digest(str(old_transaction_pin), str(transaction_pin)):
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'old transaction pin cannot be the same as the new transaction pin'
                }), 400

            user.set_transaction_pin(str(transaction_pin))
            user.save()

            NotificationResource.store_nofication(
                title="Transaction Pin Changed",
                body="Your transaction pin was changed successfully",
                user_id=user.id,
            )

            return jsonify({
                'code': 200,
                'status_message': 'success',
                'message': "transaction pin changed successfully"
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
        Argument("transaction_pin", location="json", required=True, type=pin_digits),
    )
    def confirm_transaction_pin(transaction_pin, id=None):
        """  """

        try:
            # the owner id came from the URL and was trusted outright, which
            # made this a pin-guessing oracle against any account.
            if not owns(id):
                return forbidden(
                    'you cannot verify a pin on another customer account')


            if transaction_pin is None or len(str(transaction_pin)) != 4:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'transaction pin must be a 4 digit number'
                }), 400

            if not isinstance(transaction_pin, str) or not transaction_pin.isdigit():
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'transaction pin must be a number'
                }), 400

            user = UserModel.query.filter_by(id=id).first()

            if not user:
                return jsonify({
                    'code': 404,
                    'status_message': 'data not found',
                    'message': 'no user account was found'
                }), 404

            if not user.transaction_pin:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'you do not have a transaction pin, create one'
                }), 400

            transaction_pin_check = user.check_transaction_pin(
                str(transaction_pin))

            if not transaction_pin_check:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'transaction pin is incorrect'
                }), 400

            return jsonify({
                'code': 200,
                'status_message': 'success',
                'message': "transaction pin is correct"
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
        Argument("auth_pin", location="json", required=True, type=pin_digits),
    )
    def confirm_auth_pin(auth_pin, id=None):
        """  """

        try:
            # the owner id came from the URL and was trusted outright.
            if not owns(id):
                return forbidden(
                    'you cannot verify a pin on another customer account')


            if auth_pin is None or len(str(auth_pin)) != 6:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'auth pin must be a 6 digit number'
                }), 400

            if not isinstance(auth_pin, str) or not auth_pin.isdigit():
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'auth pin must be a number'
                }), 400

            user = UserModel.query.filter_by(id=id).first()

            if not user:
                return jsonify({
                    'code': 404,
                    'status_message': 'data not found',
                    'message': 'no user account was found'
                }), 404

            if not user.auth_pin:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'you do not have a auth pin, create one'
                }), 400

            auth_pin_check = user.check_auth_pin(str(auth_pin))

            if not auth_pin_check:
                return jsonify({
                    'code': 400,
                    'status_message': 'bad request',
                    'message': 'auth pin is incorrect'
                }), 400

            return jsonify({
                'code': 200,
                'status_message': 'success',
                'message': "auth pin is correct"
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
