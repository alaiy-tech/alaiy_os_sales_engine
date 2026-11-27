import frappe

from sales_engine.utils import KeepsEmptyNumbers


class SalesEngineSettings(KeepsEmptyNumbers):
	def on_update(self):
		if not self.has_value_changed("live_writes"):
			return
		admins = frappe.get_all("Has Role", filters={"role": "Admin", "parenttype": "User"}, pluck="parent")
		admins = frappe.get_all("User", filters={"name": ["in", admins], "enabled": 1}, pluck="name")
		if not admins:
			return
		subject = f"Sales Engine live writes turned {'on' if self.live_writes else 'off'} by {frappe.session.user}"
		frappe.sendmail(recipients=admins, subject=subject, message=subject)
		for admin in admins:
			frappe.get_doc({"doctype": "Notification Log", "for_user": admin, "type": "Alert", "subject": subject}).insert(ignore_permissions=True)
