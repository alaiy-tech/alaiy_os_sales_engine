import frappe


def allowed():
	settings = frappe.get_single("Sales Engine Settings")
	return bool(settings.live_writes and frappe.conf.get("sales_engine_allow_live_writes"))
