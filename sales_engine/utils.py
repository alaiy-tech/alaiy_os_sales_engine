from frappe.model.document import Document

NUMBER_FIELDS = ("Int", "Float", "Currency", "Percent")


# Frappe turns a blank number into 0 when it saves or sends a form, and a 0 gate would pass everything.
# Read these values with frappe.get_doc: frappe.db.get_single_value turns a blank back into 0.
class KeepsEmptyNumbers(Document):
	def get_valid_dict(self, *args, **kwargs):
		values = super().get_valid_dict(*args, **kwargs)
		for df in self.meta.fields:
			if df.fieldtype in NUMBER_FIELDS and self.get(df.fieldname) in (None, ""):
				values[df.fieldname] = None
		return values
