"""
models

Hold all models import
"""

from flask_sqlalchemy import SQLAlchemy

db = SQLAlchemy()

from .admin import AdminModel
from .admin_audit_log import AdminAuditLogModel
from .admin_roles import AdminRoleModel
from .bank_account import BankAccountModel
from .beneficiary import BeneficiaryModel
from .charge import ChargeModel
from .currency import CurrencyModel
from .exchange_rate import ExchangeRateModel
from .fixed_deposit import FixedDepositModel
from .foreign_transfer import ForeignTransferModel
from .inbound_transfer import InboundTransferModel
from .kyc import KYCModel
from .local_transfer import LocalTransferModel
from .merchant import MerchantModel
from .notification import NotificationModel
from .payverve_transfer import PayverveTransferModel
from .payverve_wallet import PayverveWalletModel
from .referral import ReferralModel
from .spend_save import SpendSaveModel
from .swap_currency import SwapCurrencyModel
from .target_save import TargetSaveModel
from .transaction import TransactionModel
from .user import UserModel
from .virtual_account_numbers import VirtualAccountNumberModel
from .webhook_delivery import WebhookDeliveryModel
from .wallet import WalletModel
