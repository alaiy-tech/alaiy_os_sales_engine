import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import now_datetime


class SalesStopFlag(Document):
	def before_insert(self):
		self.set_by = frappe.session.user
		self.set_on = now_datetime()

	def validate(self):
		if self.scope == "Role area" and not self.role_area:
			frappe.throw(_("Choose the role whose area this stops."))
		if self.scope == "Product" and not self.sales_product:
			frappe.throw(_("Choose the product this stops."))
		if self.flags.ignore_permissions or "Admin" in frappe.get_roles():
			return
		if self.scope != "Role area" or self.role_area != "Operations":
			frappe.throw(_("Operations can only stop its own area."))

	def before_save(self):
		if not self.is_new() and not self.active and self.has_value_changed("active"):
			self.cleared_by = frappe.session.user
			self.cleared_on = now_datetime()
