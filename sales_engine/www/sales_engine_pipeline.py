"""The Sales Engine pipeline page: every stage left to right with its numbers, the latest
runs, and every setting. Viewing needs System Manager, Admin or Operations; saving settings needs
System Manager (sales_engine.api enforces both)."""

import frappe

from sales_engine.api import ROLES

no_cache = 1


def get_context(context):
	context.no_cache = 1
	if frappe.session.user == "Guest":
		frappe.local.flags.redirect_location = "/login?redirect-to=/sales-engine-pipeline"
		raise frappe.Redirect(302)
	if not set(ROLES) & set(frappe.get_roles()):
		raise frappe.PermissionError("The Sales Engine pipeline needs the System Manager, Admin or Operations role.")
	context.page_csrf = frappe.sessions.get_csrf_token()
	context.user_name = frappe.utils.get_fullname(frappe.session.user)
	context.can_edit = 1 if "System Manager" in frappe.get_roles() else 0
	return context
