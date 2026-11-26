"""Batch loading garment folders into Studio and the catalog from the owner's CSV."""

import os
import shutil
import tempfile

import frappe
from frappe.utils import flt

from akwaaba_theme.studio import api as studio, batch
from akwaaba_theme.tests.test_studio import StudioTestCase, jpeg_bytes


class TestBatch(StudioTestCase):
	def setUp(self):
		self.dir = tempfile.mkdtemp()
		os.makedirs(os.path.join(self.dir, "eli mix"))
		for n in ("A.JPG", "B.jpg", "C.jpg"):
			with open(os.path.join(self.dir, "eli mix", n), "wb") as f:
				f.write(jpeg_bytes(600, 800))
		self.sheet = os.path.join(self.dir, "garments.csv")
		self.tag = frappe.generate_hash(length=6)
		self.new_group = f"Batch Test {self.tag}"

	def tearDown(self):
		shutil.rmtree(self.dir, ignore_errors=True)

	def write(self, rows):
		batch.write_sheet(self.sheet, [{**{c: "" for c in batch.COLUMNS}, **r} for r in rows])

	def run_step(self, step, apply=True):
		lines = []
		out = batch.run(step, self.sheet, apply=apply, log=lines.append)
		return out, lines

	def test_dry_run_changes_nothing(self):
		self.write([{"folder": "eli mix", "photos": "A.JPG", "group": self.group, "length": "Maxi"}])
		before = frappe.db.count(studio.SESSION)

		out, lines = self.run_step("sessions", apply=False)

		self.assertEqual(out["done"], 1)
		self.assertEqual(frappe.db.count(studio.SESSION), before)
		self.assertEqual(batch.read_sheet(self.sheet)[0]["session"], "")
		self.assertIn("would start a session", lines[0])

	def test_sessions_then_new_item_from_the_originals(self):
		self.write([{
			"folder": "eli mix", "photos": "A.JPG B.jpg", "group": self.new_group, "length": "Maxi",
			"shape": "Rectangle", "price": "", "note": "kept as written",
		}])

		self.run_step("sessions")
		row = batch.read_sheet(self.sheet)[0]
		sess = frappe.get_doc(studio.SESSION, row["session"])
		self.assertEqual([r.kind for r in sess.images], ["Original", "Extra"])
		self.assertEqual((sess.garment_length, sess.garment_shape), ("Maxi", "Rectangle"))
		self.assertEqual(row["note"], "kept as written")

		# No name or price yet: finalize leaves it alone and says why.
		out, _ = self.run_step("finalize")
		self.assertEqual(out["done"], 0)
		self.assertIn("no name yet", out["skipped"][0][1])

		# A redrawn draft that nobody chose must not reach the shop.
		sess.append("images", {"image": sess.source_image, "kind": "AI", "include": 1, "run": 1, "panel": 1})
		sess.save(ignore_permissions=True)
		frappe.db.commit()

		row.update(name=f"Eli Mix Bubu — {self.tag}", price="280")
		batch.write_sheet(self.sheet, [row])
		out, _ = self.run_step("finalize")

		self.assertEqual(out["done"], 1)
		code = batch.read_sheet(self.sheet)[0]["item_code"]
		self.assertEqual(frappe.db.get_value("Item", code, "item_group"), self.new_group)
		wi = frappe.get_doc("Website Item", {"item_code": code})
		self.assertEqual(wi.published, 0)
		# Only the original leads the gallery; the unchosen AI draft stayed behind.
		self.assertEqual(len(frappe.get_doc("Website Slideshow", wi.slideshow).slideshow_items), 1)
		self.assertTrue(wi.website_image)
		self.assertEqual(flt(frappe.db.get_value("Item Price", {"item_code": code}, "price_list_rate")), 280)
		self.assertEqual(frappe.db.get_value(studio.SESSION, row["session"], "status"), "Completed")

		# Running it again does nothing: the row has its item code.
		out, _ = self.run_step("finalize")
		self.assertEqual(out, {"done": 0, "skipped": []})

	def test_existing_item_gets_the_photos_instead(self):
		self.write([{"folder": "eli mix", "photos": "C.jpg", "group": self.group}])
		self.run_step("sessions")
		first = studio.finalize(batch.read_sheet(self.sheet)[0]["session"], frappe.as_json({
			"mode": "new", "item_name": f"Existing {self.tag}", "item_group": self.group, "price": 300,
		}))
		frappe.db.commit()

		self.write([{"folder": "eli mix", "photos": "A.JPG", "group": self.group, "existing_item": first["item_code"]}])
		self.run_step("sessions")
		out, _ = self.run_step("finalize")

		self.assertEqual(out["done"], 1)
		self.assertEqual(batch.read_sheet(self.sheet)[0]["item_code"], first["item_code"])
		self.assertEqual(frappe.db.count("Item", {"item_name": f"Existing {self.tag}"}), 1)

	def test_bad_rows_are_skipped_with_reasons(self):
		self.write([
			{"folder": "eli mix", "photos": "missing.jpg", "group": self.group},
			{"folder": "eli mix", "photos": "B.jpg", "group": self.group, "length": "Ankle"},
		])
		out, _ = self.run_step("sessions")
		self.assertEqual(out["done"], 0)
		reasons = " ".join(r for _, r in out["skipped"])
		self.assertIn("missing.jpg", reasons)
		self.assertIn("length must be one of", reasons)

	def test_a_photo_on_two_rows_stops_the_run(self):
		self.write([
			{"folder": "eli mix", "photos": "A.JPG", "group": self.group},
			{"folder": "eli mix", "photos": "a.jpg B.jpg", "group": self.group},
		])
		with self.assertRaises(ValueError):
			self.run_step("sessions", apply=False)
