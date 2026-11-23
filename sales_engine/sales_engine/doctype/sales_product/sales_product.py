# Copyright (c) 2026, Alaiy-Tech and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import today

NEEDS_SKU = ("Live", "Paused")


class SalesProduct(Document):
	def validate(self):
		if self.status in NEEDS_SKU and not self.amazon_sku:
			frappe.throw(_("A {0} product needs its Amazon SKU.").format(_(self.status).lower()))
		if self.status not in ("Candidate", "Rejected") and not self.supplier_product:
			frappe.throw(_("A {0} product needs its Supplier Product.").format(_(self.status).lower()))
		if self.status == "Rejected" and self.has_value_changed("status"):
			self.rejected_on = today()
