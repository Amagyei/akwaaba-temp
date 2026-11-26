"""Homepage cards: one Short, one Midi and one Long collection, picked on Item Group."""

import frappe
from frappe.tests import IntegrationTestCase

from akwaaba_theme.context import get_homepage_collections
from akwaaba_theme.install import ensure_schema


class TestHomepageSlots(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		ensure_schema()
		cls.saved = dict(frappe.get_all("Item Group", fields=["name", "homepage_slot"], as_list=True))

	def setUp(self):
		frappe.db.sql("update `tabItem Group` set homepage_slot = null")
		tag = frappe.generate_hash(length=5)
		self.groups = [self.make_group(f"Slot Test {tag} {i}") for i in range(3)]

	def tearDown(self):
		for g in self.groups:
			frappe.delete_doc("Item Group", g, force=True)
		for name, slot in self.saved.items():
			if frappe.db.exists("Item Group", name):
				frappe.db.set_value("Item Group", name, "homepage_slot", slot)
		frappe.db.commit()

	def make_group(self, name):
		root = frappe.db.get_value("Item Group", {"is_group": 1, "parent_item_group": ["in", ["", None]]})
		return frappe.get_doc({
			"doctype": "Item Group", "item_group_name": name, "parent_item_group": root,
			"is_group": 0, "show_in_website": 1,
		}).insert(ignore_permissions=True).name

	def pick(self, group, slot):
		doc = frappe.get_doc("Item Group", group)
		doc.homepage_slot = slot
		doc.save()

	def test_cards_show_short_midi_long_in_that_order(self):
		self.pick(self.groups[0], "Long")
		self.pick(self.groups[1], "Short")
		self.pick(self.groups[2], "Midi")

		cards = get_homepage_collections()

		self.assertEqual([c.name for c in cards], [self.groups[1], self.groups[2], self.groups[0]])
		self.assertEqual([c.eyebrow for c in cards], ["Short", "Midi", "Long"])

	def test_picking_a_card_takes_it_off_the_other_collection(self):
		self.pick(self.groups[0], "Midi")
		self.pick(self.groups[1], "Midi")

		self.assertIsNone(frappe.db.get_value("Item Group", self.groups[0], "homepage_slot"))
		self.assertEqual([c.name for c in get_homepage_collections()], [self.groups[1]])

	def test_with_no_card_picked_the_old_ordering_still_decides(self):
		frappe.db.set_value("Item Group", self.groups[0], "homepage_position", 1)
		names = [c.name for c in get_homepage_collections()]
		self.assertIn(self.groups[0], names)
		self.assertNotIn(self.groups[1], names)
