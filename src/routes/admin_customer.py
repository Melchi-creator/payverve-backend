"""
admin_customer.py
Staff-only routes for correcting a customer's identity and bank account.
"""
from flask import Blueprint

from ..auth import admin_required, jwt_required
from ..resources import AdminCustomerResource

AdminCustomerBlueprint = Blueprint("admin_customer", __name__)

# admin_required answers a customer with 404, so these do not advertise
# that they exist.
AdminCustomerBlueprint.route("/admin/customers", methods=['GET'])(
    jwt_required(admin_required(AdminCustomerResource.search)))
AdminCustomerBlueprint.route("/admin/customers/<uuid:id>", methods=['GET'])(
    jwt_required(admin_required(AdminCustomerResource.read_one)))
AdminCustomerBlueprint.route(
    "/admin/customers/<uuid:id>/identity", methods=['PUT'])(
    jwt_required(admin_required(AdminCustomerResource.update_identity)))
AdminCustomerBlueprint.route(
    "/admin/customers/<uuid:id>/bank-account/check", methods=['POST'])(
    jwt_required(admin_required(AdminCustomerResource.check_account)))
AdminCustomerBlueprint.route(
    "/admin/customers/<uuid:id>/bank-account/recreate", methods=['POST'])(
    jwt_required(admin_required(AdminCustomerResource.recreate_account)))
