"""
merchant.py

Routes for registering a shop and reading its profile.
"""

from flask import Blueprint

from ..auth import jwt_required
from ..resources import (MerchantDashboardResource, MerchantResource,
                         MerchantSettingsResource)

MerchantBlueprint = Blueprint("merchant", __name__)

MerchantBlueprint.route("/merchants", methods=['POST'])(
    jwt_required(MerchantResource.create))
MerchantBlueprint.route("/merchants/me", methods=['GET'])(
    jwt_required(MerchantResource.read_mine))

# Owner-only, and each needs the owner's transaction pin in the body.
MerchantBlueprint.route("/merchants/me/secret-key", methods=['POST'])(
    jwt_required(MerchantSettingsResource.rotate_secret_key))
MerchantBlueprint.route("/merchants/me/webhook-secret", methods=['POST'])(
    jwt_required(MerchantSettingsResource.rotate_webhook_secret))
MerchantBlueprint.route("/merchants/me/webhook", methods=['PUT'])(
    jwt_required(MerchantSettingsResource.update_webhook_url))
# Each of the three above takes "mode": "live" (default) or "test" in the body.
MerchantBlueprint.route("/merchants/me/test-keys", methods=['POST'])(
    jwt_required(MerchantSettingsResource.generate_test_keys))

# The business dashboard. Signed-in owner only; no merchant id is ever taken
# from the request, so an owner can only ever see their own shop.
MerchantBlueprint.route("/merchants/me/onboarding", methods=['GET'])(
    jwt_required(MerchantDashboardResource.onboarding))
MerchantBlueprint.route("/merchants/me/charges", methods=['GET'])(
    jwt_required(MerchantDashboardResource.charges))
MerchantBlueprint.route("/merchants/me/receiving", methods=['GET'])(
    jwt_required(MerchantDashboardResource.receiving))
