import frappe

INPUT_STATUS = {"gates": "Pulled", "match": "Shortlisted", "demand": "Matched", "price": "Demand checked", "rank": "Priced"}
OUTPUT_STATUS = {"gates": "Shortlisted", "match": "Matched", "demand": "Demand checked", "price": "Priced", "rank": "Shown"}


class NotSet(Exception):
	pass


def required(doc, *fields):
	missing = [field for field in fields if doc.get(field) in (None, "")]
	if missing:
		raise NotSet("not set: " + ", ".join(missing))


def retailer():
	settings = frappe.get_single("Sales Engine Settings")
	required(settings, "store_connection")
	customer = frappe.db.get_value("Retailer Channel", {"marketplace": "Amazon", "connection": settings.store_connection}, "customer")
	if not customer:
		frappe.throw(f"No retailer owns the Amazon connection {settings.store_connection}.")
	return customer
