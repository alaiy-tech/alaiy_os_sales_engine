"""The Sales Engine page: pick a skill, talk to the merchant agent, approve its changes.

Signed-in System Manager, Admin and Operations users only. The page holds no data; it calls
sales_engine.api.
"""

import frappe

from sales_engine.api import ROLES

no_cache = 1


def get_context(context):
	context.no_cache = 1
	if frappe.session.user == "Guest":
		frappe.local.flags.redirect_location = "/login?redirect-to=/sales-engine"
		raise frappe.Redirect(302)
	if not set(ROLES) & set(frappe.get_roles()):
		raise frappe.PermissionError("Sales Engine needs the System Manager, Admin or Operations role.")
	context.page_csrf = frappe.sessions.get_csrf_token()
	context.user_name = frappe.utils.get_fullname(frappe.session.user)
	return context
