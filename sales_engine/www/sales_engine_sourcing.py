import frappe

from sales_engine.sourcing.page import ROLES

no_cache = 1


def get_context(context):
	context.no_cache = 1
	if frappe.session.user == "Guest":
		frappe.local.flags.redirect_location = "/login?redirect-to=/sales-engine-sourcing"
		raise frappe.Redirect(302)
	if not set(ROLES) & set(frappe.get_roles()):
		raise frappe.PermissionError("The sourcing queue needs the Operations, Retailer, Admin or System Manager role.")
	context.page_csrf = frappe.sessions.get_csrf_token()
	context.user_name = frappe.utils.get_fullname(frappe.session.user)
	return context
