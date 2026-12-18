"""

"""
from datetime import datetime
from uuid import uuid4

from sqlalchemy import UUID

from . import db
from .abc import BaseModel, MetaBaseModel


class KYCModel(db.Model, BaseModel, metaclass=MetaBaseModel):
    """ """

    __tablename__ = 'kycs'

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    tier = db.Column(db.Integer, nullable=False, default=0)
    # Encrypted at rest. Fernet is non-deterministic, so these cannot carry
    # a unique constraint -- the same BVN encrypts differently each time and
    # the database would accept it twice. Uniqueness lives on the *_hash
    # columns, which hold a keyed HMAC of the value. Read these through
    # utilities.decrypt_identifier, never directly.
    bvn = db.Column(db.String(), nullable=True)
    bvn_hash = db.Column(db.String(64), nullable=True, unique=True)
    nin = db.Column(db.String(), nullable=True)
    nin_hash = db.Column(db.String(64), nullable=True, unique=True)
    address = db.Column(db.Text, nullable=True)
    selfie = db.Column(db.String(), nullable=True)
    bvn_present = db.Column(db.Boolean(), nullable=False, default=False)
    nin_present = db.Column(db.Boolean(), nullable=False, default=False)
    full_name_present = db.Column(db.Boolean(), nullable=False, default=False)
    selfie_present = db.Column(db.Boolean(), nullable=False, default=False)
    phone_number_present = db.Column(db.Boolean(), nullable=False, default=False)
    address_present = db.Column(db.Boolean(), nullable=False, default=False)

    # Failed BVN identity checks in the current window. A customer can now
    # correct their name and date of birth and try again, and the error says
    # which fields disagree: unlimited tries would let anyone walk a stranger's
    # date of birth out of a BVN, each try a paid lookup. See
    # resources/kyc.py for the limit.
    bvn_check_failures = db.Column(db.Integer, nullable=False, default=0,
                                   server_default='0')
    bvn_check_failed_at = db.Column(db.DateTime(), nullable=True)

    created_at = db.Column(db.DateTime(), default=datetime.now, nullable=False)
    updated_at = db.Column(db.DateTime(), onupdate=datetime.now, nullable=True)

    # foreign keys

    user_id = db.Column(UUID(as_uuid=True), db.ForeignKey('users.id'), nullable=False)
