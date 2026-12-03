import frappe

BRANDS = (("BLUETAILS", "Pet items"), ("BLUEGEARS", "Car and motorbike parts"), ("BlueSailor", "Home improvement"))


def execute():
	settings = frappe.get_single("Sales Engine Settings")
	if settings.listing_brands:
		return
	for brand, covers in BRANDS:
		settings.append("listing_brands", {"brand": brand, "covers": covers})
	settings.save(ignore_permissions=True)
