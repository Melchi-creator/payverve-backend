"""
src/models/admin_audit_log.py
A record of every change a staff member makes to a customer's account.

Correcting someone's name, date of birth or NIN, or replacing their bank
account number, changes who the bank thinks they are and where their money
lands. Each such change is kept here with who made it and why, so it can be
reviewed later and cannot happen silently.

Rows are only ever added. Nothing in the app updates or deletes them.
"""
from datetime import datetime
from uuid import uuid4

from sqlalchemy import UUID

from . import db
from .abc import BaseModel, MetaBaseModel


class AdminAuditLogModel(db.Model, BaseModel, metaclass=MetaBaseModel):
    """ One staff action on one customer """
    __tablename__ = 'admin_audit_logs'

    id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    # e.g. 'identity.update', 'bank_account.recreate'
    action = db.Column(db.String(), nullable=False)
    # JSON. Names and dates as {"from": ..., "to": ...}; government
    # identifiers only as "changed", never their values.
    changes = db.Column(db.Text(), nullable=False, default='{}')
    reason = db.Column(db.Text(), nullable=False)
    created_at = db.Column(db.DateTime(), default=datetime.now,
                           nullable=False)
    admin_id = db.Column(UUID(as_uuid=True), db.ForeignKey('admins.id'),
                         nullable=False)
    user_id = db.Column(UUID(as_uuid=True), db.ForeignKey('users.id'),
                        nullable=False, index=True)
