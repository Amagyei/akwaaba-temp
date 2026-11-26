"""The Studio form: models, arcs, engines, and sizes or colours with labeled photos."""

import base64
import http.server
import io
import json
import threading
from unittest.mock import patch

import frappe
from PIL import Image

from akwaaba_theme import stock
from akwaaba_theme.catalog_sync.export import export_catalog
from akwaaba_theme.install import ensure_studio_defaults
from akwaaba_theme.studio import api as studio, catalog, gemini, local_engine, slicer
from akwaaba_theme.tests.test_studio import StudioTestCase, jpeg_bytes, make_session, unique_name
from akwaaba_theme.www.product import index as product_page

ABENA, ARC_1 = "Abena", "Hesitation to Authority"
BUBU = {
	"garment_shape": "Rectangle with sleeves", "garment_length": "Maxi", "garment_length_inches": "58/60", "garment_waist": "Wide",
	"garment_waist_inches": "60 in", "garment_belt": "Inside", "garment_waist_closed_inches": "24", "garment_slit": "Side",
}


def story_prompt():
	return frappe.db.get_value(studio.PROMPT, {"uses_model_arc": 1})


def add_labeled_photo(sess, label, color=(10, 20, 30)):
	buf = io.BytesIO()
	Image.new("RGB", (300, 400), color).save(buf, "JPEG")
	f = studio._save_file(sess, buf.getvalue(), f"opt-{frappe.generate_hash(length=4)}")
	sess.reload()
	sess.append("images", {"image": f.file_url, "kind": "Extra", "include": 1, "option_label": label})
	sess.save(ignore_permissions=True)
	frappe.db.commit()
	return f.file_url


class FormTestCase(StudioTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_studio_defaults()


class TestPromptLibrary(FormTestCase):
	def test_library_is_seeded(self):
		self.assertEqual(frappe.db.count(studio.MODEL), 4)
		self.assertEqual(frappe.db.count(studio.ARC), 46)
		self.assertEqual(frappe.db.count(studio.ARC, {"enabled": 1}), 18)
		self.assertEqual(frappe.db.count(studio.ARC, {"enabled": 1, "skirts_only": 1}), 5)

	def test_seeding_again_keeps_desk_edits(self):
		frappe.db.set_value(studio.ARC, ARC_1, "enabled", 0)
		ensure_studio_defaults()
		self.assertEqual(frappe.db.get_value(studio.ARC, ARC_1, "enabled"), 0)
		frappe.db.set_value(studio.ARC, ARC_1, "enabled", 1)
		frappe.db.commit()

	def test_every_model_is_an_adult(self):
		for profile in frappe.get_all(studio.MODEL, pluck="profile"):
			self.assertIn("adult", profile.lower())

	def test_built_prompt_has_the_model_and_all_four_shots_and_no_sample_outfit(self):
		s = frappe.get_single(studio.SETTINGS)
		arc = frappe.get_doc(studio.ARC, ARC_1)
		text = studio._full_prompt(frappe.get_doc(studio.PROMPT, story_prompt()), s, frappe.get_doc(studio.MODEL, ABENA), arc)
		self.assertIn("named Abena", text)
		for i in range(1, 5):
			self.assertIn(arc.get(f"shot_{i}"), text)
		self.assertIn("garment in the attached photo", text)
		for sample in ("batik", "scalloped", "mini skirt", "{story}", "{model}"):
			self.assertNotIn(sample, text)
		self.assertIn("2 rows × 2 columns", text)


class TestGenerate(FormTestCase):
	def test_story_needs_a_model_and_an_arc(self):
		sess = make_session()
		with patch.object(gemini, "edit_image") as call, self.assertRaises(frappe.ValidationError):
			studio.generate(sess.name, [story_prompt()])
		call.assert_not_called()

	def test_story_run_is_labeled_and_shot_4_starts_as_main(self):
		sess = make_session()
		with patch.object(gemini, "edit_image", return_value=jpeg_bytes(800, 1000)) as call:
			out = studio.generate(sess.name, [story_prompt()], model=ABENA, arc=ARC_1, engine=studio.ENGINE_GEMINI)
		run = out["runs"][0]
		self.assertEqual(run["label"], f"{ABENA} · {ARC_1}")
		self.assertEqual([p["panel"] for p in run["panels"] if p["main"]], [4])
		self.assertIn("named Abena", call.call_args.kwargs["prompt"])
		self.assertGreater(out["est_cost"], 0)

	def test_other_styles_do_not_need_a_model(self):
		sess = make_session()
		with patch.object(gemini, "edit_image", return_value=jpeg_bytes(800, 1000)):
			out = studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_GEMINI)
		self.assertEqual(out["errors"], [])
		self.assertIsNone(out["runs"][0]["label"])


class FakeLocalTool(http.server.BaseHTTPRequestHandler):
	"""The image Mac's job API: POST /jobs, GET /jobs/<id>[/result], DELETE /jobs/<id>."""

	requests_seen = []
	jobs = {}
	finished = True  # flip to False to play a Mac that is still drawing
	failed = False  # flip to True to play a Mac that couldn't draw
	lose_answer = False  # flip to True to play a connection that drops before the answer

	def _send(self, status, payload):
		body = json.dumps(payload).encode()
		self.send_response(status)
		self.send_header("Content-Type", "application/json")
		self.send_header("Content-Length", str(len(body)))
		self.end_headers()
		self.wfile.write(body)

	def do_POST(self):
		body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
		FakeLocalTool.requests_seen.append((self.path, body))
		# Like the real one, the same prompt and seed on the same photo is the same job.
		job_id = f"job-{body['seed']}-{hash(body['prompt'])}"
		FakeLocalTool.jobs[job_id] = body
		if FakeLocalTool.lose_answer:
			self.close_connection = True
			return
		self._send(202, {"job_id": job_id, "status": "queued"})

	def do_GET(self):
		parts = self.path.strip("/").split("/")
		if parts[1] not in FakeLocalTool.jobs:
			return self._send(404, {"error": "No such job."})
		if len(parts) == 3:
			image = base64.b64encode(jpeg_bytes(400, 500)).decode()
			return self._send(200, {"images": [image]})
		if FakeLocalTool.failed:
			return self._send(200, {"status": "failed", "error": "The Mac ran out of memory."})
		self._send(200, {"status": "done" if FakeLocalTool.finished else "running"})

	def do_DELETE(self):
		FakeLocalTool.jobs.pop(self.path.strip("/").split("/")[1], None)
		self._send(200, {"removed": True})

	def log_message(self, *args):
		pass


class TestLocalEngine(FormTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeLocalTool)
		threading.Thread(target=cls.server.serve_forever, daemon=True).start()
		cls.addClassCleanup(cls.server.shutdown)
		cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}"

	def setUp(self):
		super().setUp()
		frappe.db.set_single_value(studio.SETTINGS, "local_engine_url", self.url)
		frappe.db.commit()
		self.addCleanup(lambda: (frappe.db.set_single_value(studio.SETTINGS, "local_engine_url", ""), frappe.db.commit()))
		FakeLocalTool.requests_seen.clear()
		FakeLocalTool.jobs.clear()
		FakeLocalTool.finished = True
		FakeLocalTool.failed = False
		FakeLocalTool.lose_answer = False

	def test_local_run_is_queued_then_collected_as_a_free_sliced_draft(self):
		sess = make_session()
		with patch.object(gemini, "edit_image") as paid:
			out = studio.generate(sess.name, [story_prompt()], model=ABENA, arc=ARC_1, engine=studio.ENGINE_LOCAL)
		paid.assert_not_called()
		# Handed over, not waited for.
		self.assertEqual((out["status"], out["busy"], out["queued"], out["runs"]), ("Generating", False, 1, []))
		path, body = FakeLocalTool.requests_seen[0]
		self.assertEqual(path, "/jobs")
		self.assertTrue(body["init_images"][0])
		self.assertIn("named Abena", body["prompt"])

		self.assertTrue(studio.collect_session(sess.name))
		out = studio.get_session(sess.name)
		self.assertEqual((out["status"], out["busy"], out["queued"]), ("Review", False, 0))
		self.assertEqual(len(out["runs"][0]["panels"]), 4)
		self.assertEqual(out["est_cost"], 0)
		self.assertEqual(FakeLocalTool.jobs, {})  # the Mac was told it can let go

	def test_nothing_is_collected_while_the_mac_is_still_drawing(self):
		FakeLocalTool.finished = False
		sess = make_session()
		studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL)
		self.assertFalse(studio.collect_session(sess.name))
		out = studio.get_session(sess.name)
		self.assertEqual((out["status"], out["busy"], out["queued"]), ("Generating", False, 1))

	def test_an_unreachable_mac_keeps_the_job_for_later(self):
		sess = make_session()
		studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL)
		frappe.db.set_single_value(studio.SETTINGS, "local_engine_url", "http://127.0.0.1:9")
		self.assertFalse(studio.collect_session(sess.name))
		self.assertEqual(studio.get_session(sess.name)["queued"], 1)
		frappe.db.set_single_value(studio.SETTINGS, "local_engine_url", self.url)  # back in reach
		self.assertTrue(studio.collect_session(sess.name))
		self.assertEqual(studio.get_session(sess.name)["status"], "Review")

	def test_a_job_the_mac_lost_is_reported_not_waited_for_forever(self):
		sess = make_session()
		studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL)
		FakeLocalTool.jobs.clear()
		studio.collect_session(sess.name)
		out = studio.get_session(sess.name)
		self.assertEqual((out["busy"], out["queued"], out["status"]), (False, 0, "Draft"))
		self.assertIn("no longer has this job", out["last_error"])

	def test_the_same_style_tapped_twice_is_sent_once(self):
		FakeLocalTool.finished = False
		sess = make_session()
		studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL)
		out = studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL)
		self.assertEqual(out["queued"], 1)
		self.assertEqual(len(FakeLocalTool.requests_seen), 1)

	def test_another_model_on_the_same_style_is_another_drawing(self):
		FakeLocalTool.finished = False
		sess = make_session()
		studio.generate(sess.name, [story_prompt()], model=ABENA, arc=ARC_1, engine=studio.ENGINE_LOCAL)
		out = studio.generate(sess.name, [story_prompt()], model="Akosua", arc=ARC_1, engine=studio.ENGINE_LOCAL)
		self.assertEqual(out["queued"], 2)
		out = studio.generate(sess.name, [story_prompt()], model="Akosua", arc=ARC_1, engine=studio.ENGINE_LOCAL)
		self.assertEqual((out["queued"], len(FakeLocalTool.requests_seen)), (2, 2))

	def test_a_lost_answer_retried_finds_the_same_job(self):
		sess = make_session()
		FakeLocalTool.lose_answer = True
		out = studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL)
		self.assertEqual((out["queued"], len(out["errors"])), (0, 1))
		self.assertEqual(len(FakeLocalTool.jobs), 1)  # the Mac did get it

		FakeLocalTool.lose_answer = False
		out = studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL)
		self.assertEqual((out["queued"], out["errors"]), (1, []))
		self.assertEqual(len(FakeLocalTool.jobs), 1)  # …and draws it once
		self.assertIsNone(frappe.db.get_value(studio.SESSION, sess.name, "host_retry_seeds"))

	def test_redoing_a_finished_drawing_gets_a_new_look(self):
		sess = make_session()
		studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL)
		self.assertTrue(studio.collect_session(sess.name))
		studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL)
		seeds = [body["seed"] for _path, body in FakeLocalTool.requests_seen]
		self.assertEqual(len(set(seeds)), 2)

	def test_a_failed_drawing_stays_on_the_mac_and_a_retry_carries_on(self):
		sess = make_session()
		studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL)
		FakeLocalTool.failed = True
		self.assertTrue(studio.collect_session(sess.name))
		out = studio.get_session(sess.name)
		self.assertEqual((out["queued"], out["status"]), (0, "Draft"))
		self.assertIn("ran out of memory", out["last_error"])
		self.assertEqual(len(FakeLocalTool.jobs), 1)  # what it finished is still there

		FakeLocalTool.failed = False
		out = studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL)
		self.assertEqual((out["queued"], out["last_error"]), (1, None))
		seeds = {body["seed"] for _path, body in FakeLocalTool.requests_seen}
		self.assertEqual(len(seeds), 1)

	def test_a_drawing_that_will_not_save_stays_on_the_mac_until_it_does(self):
		sess = make_session()
		studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL)

		def half_saved(sess, *args, **kwargs):
			sess.append("images", {"image": "/private/files/half.jpg", "kind": "AI", "run": 1, "panel": 1})
			raise OSError("No space left on device")

		with patch.object(studio, "_store_run", side_effect=half_saved):
			for _try in range(studio.STORE_TRIES - 1):
				self.assertTrue(studio.collect_session(sess.name))
				self.assertEqual(studio._get_session(sess.name).images[-1].kind, "Original")
				self.assertEqual(frappe.db.get_value(studio.SESSION, sess.name, "status"), "Generating")
			self.assertEqual(len(FakeLocalTool.jobs), 1)
			self.assertTrue(studio.collect_session(sess.name))

		out = studio.get_session(sess.name)
		self.assertEqual((out["queued"], out["runs"]), (0, []))
		self.assertIn("No space left", out["last_error"])
		self.assertEqual(len(FakeLocalTool.jobs), 1)  # given up on for now, but not thrown away

		out = studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL)
		self.assertEqual(len(FakeLocalTool.jobs), 1)  # the same drawing again
		self.assertTrue(studio.collect_session(sess.name))
		self.assertEqual(len(studio.get_session(sess.name)["runs"]), 1)
		self.assertEqual(FakeLocalTool.jobs, {})

	def test_discarding_a_session_stops_what_it_has_on_the_mac(self):
		FakeLocalTool.finished = False
		sess = make_session()
		studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL)
		self.assertEqual(len(FakeLocalTool.jobs), 1)
		studio.discard(sess.name)
		self.assertEqual(FakeLocalTool.jobs, {})

	def test_saving_stops_what_is_still_waiting_on_the_mac(self):
		FakeLocalTool.finished = False
		sess = make_session()
		studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL)
		studio.finalize(sess.name, frappe.as_json({
			"mode": "new", "item_name": unique_name(), "item_group": self.group, "price": 300, "publish": 0,
		}))
		self.assertEqual(FakeLocalTool.jobs, {})
		self.assertIsNone(frappe.db.get_value(studio.SESSION, sess.name, "host_jobs"))
		self.assertEqual(frappe.db.get_value(studio.SESSION, sess.name, "status"), "Completed")

	def test_a_draft_the_page_never_showed_is_not_kept(self):
		sess = make_session()
		studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL)
		self.assertTrue(studio.collect_session(sess.name))
		rows = studio._get_session(sess.name).images
		seen = {r.name: 1 for r in rows if r.kind == "Original"}
		studio.finalize(sess.name, frappe.as_json({
			"selection": seen, "mode": "new", "item_name": unique_name(), "item_group": self.group, "price": 300, "publish": 0,
		}))
		rows = studio._get_session(sess.name).images
		self.assertTrue(any(r.kind == "AI" for r in rows))
		self.assertFalse(any(r.include for r in rows if r.kind in studio.GALLERY_KINDS))

	def test_a_paid_run_does_not_lose_track_of_drawings_on_the_mac(self):
		FakeLocalTool.finished = False
		sess = make_session()
		studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL)
		with patch.object(gemini, "edit_image", return_value=jpeg_bytes(800, 1000)):
			out = studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_GEMINI)
		self.assertEqual((out["status"], out["queued"], len(out["runs"])), ("Generating", 1, 1))
		FakeLocalTool.finished = True
		self.assertTrue(studio.collect_session(sess.name))
		self.assertEqual(studio.get_session(sess.name)["status"], "Review")

	def test_the_collector_lets_go_of_each_session_before_the_next(self):
		FakeLocalTool.finished = False
		first, second = make_session(), make_session()
		for sess in (first, second):
			studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL)
		with patch.object(frappe.db, "rollback", wraps=frappe.db.rollback) as rollback:
			studio.collect_host_jobs()
		self.assertGreaterEqual(rollback.call_count, 2)

	def test_the_garment_details_reach_the_prompt_and_stay_on_the_session(self):
		FakeLocalTool.finished = False
		sess = make_session()
		out = studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL, garment=BUBU)
		self.assertEqual(
			[out[field] for field in catalog.GARMENT_FIELDS],
			["Rectangle with sleeves", "Maxi", "58–60", "Wide", "60", "Inside", "24", "Side"],
		)
		prompt = FakeLocalTool.requests_seen[0][1]["prompt"]
		for line in (
			"Shape: one wide, flat rectangle of fabric with short sleeves added at its top corners.",
			"Length: maxi, 58–60 inches from top to hem, reaching her ankles.",
			"Waist: wide, 60 inches.",
			"the same width from top to bottom",
			"Belt: on the inside and never visible",
			"at the side of the hem only",
		):
			self.assertIn(line, prompt)
		self.assertNotIn("24", prompt.split("This garment's shape")[1].split("The fabric's finish")[0])  # it's shown open
		out = studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL)
		self.assertEqual(out["garment_slit"], "Side")  # sending nothing keeps what's saved
		blank = {field: "" for field in catalog.GARMENT_FIELDS}
		out = studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL, garment=blank)
		self.assertIsNone(out["garment_length"])
		self.assertNotIn("garment's shape", FakeLocalTool.requests_seen[-1][1]["prompt"])

	def test_each_choice_says_what_it_means(self):
		FakeLocalTool.finished = False
		sess = make_session()
		studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL, garment={
			"garment_shape": "Rectangle", "garment_waist": "Narrow", "garment_waist_inches": "30", "garment_belt": "Outside", "garment_slit": "Front",
		})
		prompt = FakeLocalTool.requests_seen[-1][1]["prompt"]
		for words in ("rectangle of fabric with no sleeves", "Waist: narrow, 30 inches. It is defined at the waist.", "a visible belt on the outside", "at the front of the hem"):
			self.assertIn(words, prompt)
		studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL, garment={"garment_belt": "No belt", "garment_slit": "No slit"})
		prompt = FakeLocalTool.requests_seen[-1][1]["prompt"]
		for words in ("Belt: none", "Slit: none"):
			self.assertIn(words, prompt)

	def test_sleeveless_rectangles_keep_her_arms_down(self):
		# A raised arm on a sleeveless rectangle opens the side and can look like a sleeve.
		FakeLocalTool.finished = False
		sess = make_session()
		studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL, garment={"garment_shape": "Rectangle"})
		self.assertIn("no pose with a raised or outstretched arm", FakeLocalTool.requests_seen[-1][1]["prompt"])
		studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL, garment={"garment_shape": "Rectangle with sleeves"})
		self.assertNotIn("raised", FakeLocalTool.requests_seen[-1][1]["prompt"])

	def test_a_shaped_dress_is_told_apart_from_a_rectangle(self):
		FakeLocalTool.finished = False
		sess = make_session()
		studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL, garment={"garment_shape": "Shaped dress"})
		prompt = FakeLocalTool.requests_seen[-1][1]["prompt"]
		self.assertIn("tailored dress, not a flat rectangle", prompt)
		self.assertNotIn("raised", prompt)

	def test_a_wrong_choice_or_measure_is_refused(self):
		sess = make_session()
		for garment in ({"garment_slit": "Back"}, {"garment_length": "Long"}, {"garment_waist_inches": "very wide"}):
			with self.assertRaises(frappe.ValidationError):
				studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL, garment=garment)
		self.assertEqual(FakeLocalTool.requests_seen, [])

	def test_inches_can_be_typed_several_ways(self):
		for typed in ("58/60", "58-60", "58 to 60", "58 - 60 in", '58–60"', "58-60 inches"):
			self.assertEqual(studio._clean_inches(typed), "58–60")
		self.assertEqual(studio._clean_inches("60"), "60")
		self.assertEqual(studio._clean_inches("34.5 in"), "34.5")
		self.assertIsNone(studio._clean_inches(""))

	def test_grids_from_the_image_mac_are_cut_exactly_where_it_placed_them(self):
		# Plain backdrop at the top of the lower panels looks like a gutter to the seam search.
		grid = Image.new("RGB", (800, 1000), (225, 215, 190))
		grid.paste(Image.effect_noise((800, 500), 80).convert("RGB"), (0, 0))
		grid.paste(Image.effect_noise((800, 480), 80).convert("RGB"), (0, 520))
		searched, _ = slicer.slice_grid(grid, 2, 2)
		self.assertNotEqual(searched[2].height, 500)  # the mistake this guards against

		panels, seams_ok = slicer.slice_grid(grid, 2, 2, exact=True)
		self.assertTrue(seams_ok)
		self.assertEqual([p.size for p in panels], [(400, 500)] * 4)

	def test_unreachable_tool_comes_back_as_a_style_error(self):
		frappe.db.set_single_value(studio.SETTINGS, "local_engine_url", "http://127.0.0.1:9")
		frappe.db.commit()
		sess = make_session()
		out = studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_LOCAL)
		self.assertIn("Couldn't reach", out["errors"][0]["error"])
		self.assertEqual(out["queued"], 0)

	def test_form_offers_local_only_when_a_url_is_set(self):
		keys = [e["key"] for e in studio.bootstrap()["engines"]]
		self.assertIn(studio.ENGINE_LOCAL, keys)
		frappe.db.set_single_value(studio.SETTINGS, "local_engine_url", "")
		self.assertNotIn(studio.ENGINE_LOCAL, [e["key"] for e in studio.bootstrap()["engines"]])

	def test_sizes_are_multiples_of_64(self):
		self.assertEqual(local_engine.dimensions("3:4", "1K"), (768, 1024))
		for side in local_engine.dimensions("3:2", "2K"):
			self.assertEqual(side % 64, 0)


class TestOptions(FormTestCase):
	def session_with(self, kind, options):
		sess = make_session()
		studio.set_options(sess.name, kind, frappe.as_json(options))
		sess.reload()
		return sess

	def finalize(self, sess, **data):
		return studio.finalize(sess.name, frappe.as_json(dict(
			{"mode": "new", "item_name": unique_name(), "item_group": self.group, "price": 300, "publish": 1}, **data
		)))

	def test_first_photo_goes_to_the_first_option_and_labels_are_validated(self):
		sess = self.session_with("Size", [{"label": "Mini", "price": 350}, {"label": "Maxi"}])
		self.assertEqual(next(r.option_label for r in sess.images if r.kind == "Original"), "Mini")
		with self.assertRaises(frappe.ValidationError):
			studio.set_options(sess.name, "Size", frappe.as_json([{"label": "Mini"}, {"label": "mini"}]))
		with self.assertRaises(frappe.ValidationError):
			studio.set_options(sess.name, "Weight", frappe.as_json([{"label": "Heavy"}]))

	def test_removing_an_option_clears_its_photos_labels(self):
		sess = self.session_with("Size", [{"label": "Mini"}, {"label": "Maxi"}])
		add_labeled_photo(sess, "Maxi")
		out = studio.set_options(sess.name, "Size", frappe.as_json([{"label": "Mini"}]))
		self.assertEqual({r["option"] for r in out["supporting"]}, {"Mini", None})

	def test_generating_starts_from_that_options_photo_and_labels_the_results(self):
		sess = self.session_with("Colour", [{"label": "Indigo"}, {"label": "Wine"}])
		add_labeled_photo(sess, "Wine", (120, 10, 40))
		wine_url = next(r.image for r in frappe.get_doc(studio.SESSION, sess.name).images if r.option_label == "Wine")
		wine_bytes = studio._file_bytes(sess, wine_url)
		with patch.object(gemini, "edit_image", return_value=jpeg_bytes(800, 1000)) as call:
			out = studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_GEMINI, option_label="Wine")
		self.assertEqual(call.call_args.kwargs["image_bytes"], wine_bytes)
		self.assertIsInstance(wine_bytes, bytes, "a plain JPEG must not come back as text")
		self.assertEqual(out["runs"][0]["option"], "Wine")
		self.assertTrue(all(p["option"] == "Wine" for p in out["runs"][0]["panels"]))

	def test_option_with_no_photo_says_so(self):
		sess = self.session_with("Size", [{"label": "Mini"}, {"label": "Maxi"}])
		with patch.object(gemini, "edit_image") as call, self.assertRaises(frappe.ValidationError):
			studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_GEMINI, option_label="Maxi")
		call.assert_not_called()

	def test_saving_sizes_makes_variants_with_their_own_price_and_photos(self):
		sess = self.session_with("Size", [{"label": "Mini", "price": 350}, {"label": "Maxi", "price": 500}])
		maxi_photo = add_labeled_photo(sess, "Maxi", (200, 30, 30))

		out = self.finalize(sess)

		template = out["item_code"]
		self.assertEqual(frappe.db.get_value("Item", template, "has_variants"), 1)
		variants = frappe.get_all("Item", filters={"variant_of": template}, pluck="name")
		self.assertEqual(len(variants), 2)

		wi = frappe.db.get_value("Website Item", {"item_code": template}, ["name", "item_code", "has_variants"], as_dict=True)
		options = {o["size"]: o for o in product_page._variants(frappe._dict(wi))}
		self.assertEqual({k: v["price"] for k, v in options.items()}, {"Mini": 350.0, "Maxi": 500.0})
		self.assertTrue(options["Maxi"]["images"] and options["Mini"]["images"])
		self.assertNotEqual(options["Maxi"]["images"][0], options["Mini"]["images"][0])
		self.assertTrue(maxi_photo)

	def test_colours_work_and_say_colour_on_the_page(self):
		sess = self.session_with("Colour", [{"label": "Indigo"}, {"label": "Wine"}])
		add_labeled_photo(sess, "Wine", (120, 10, 40))
		out = self.finalize(sess)
		item = frappe._dict(item_code=out["item_code"], has_variants=1)
		options = product_page._variants(item)
		self.assertEqual({o["size"] for o in options}, {"Indigo", "Wine"})
		self.assertEqual(item.option_word, "colour")

	def test_option_without_a_price_uses_the_main_price(self):
		sess = self.session_with("Size", [{"label": "Mini", "price": 350}, {"label": "Maxi"}])
		out = self.finalize(sess, price=420)
		item = frappe._dict(item_code=out["item_code"], has_variants=1)
		self.assertEqual({o["size"]: o["price"] for o in product_page._variants(item)}, {"Mini": 350.0, "Maxi": 420.0})

	def test_publishing_needs_a_price_for_every_option(self):
		sess = self.session_with("Size", [{"label": "Mini", "price": 350}, {"label": "Maxi"}])
		with self.assertRaises(frappe.ValidationError):
			self.finalize(sess, price=0)

	def test_limited_stock_is_tracked_per_option(self):
		sess = self.session_with("Size", [{"label": "Mini", "price": 350}, {"label": "Maxi", "price": 500}])
		out = self.finalize(sess, stock_mode="limited")
		variants = frappe.get_all("Item", filters={"variant_of": out["item_code"]}, pluck="name")
		self.assertTrue(all(frappe.db.get_value("Item", v, "is_stock_item") for v in variants))
		self.assertEqual(set(stock.available(variants).values()), {0.0})
		item = frappe._dict(item_code=out["item_code"], has_variants=1)
		options = product_page._variants(item)
		self.assertTrue(all(o["oos"] for o in options))
		self.assertTrue(product_page._sold_out(item, options))

	def test_made_to_order_is_the_default(self):
		out = self.finalize(make_session())
		self.assertEqual(frappe.db.get_value("Item", out["item_code"], "is_stock_item"), 0)

	def test_saved_details_reach_the_product_page_and_the_catalog_sync(self):
		out = self.finalize(make_session(), garment=BUBU)
		item = product_page._resolve_item(frappe.db.get_value("Website Item", {"item_code": out["item_code"]}, "route"))
		self.assertEqual(product_page._garment_specs(item, []), [
			{"label": "Shape", "description": "Rectangle, with sleeves added"},
			{"label": "Length", "description": "Maxi, 58–60 in"},
			{"label": "Waist", "description": "Wide, 60 in, same width top to bottom"},
			{"label": "Belt", "description": "Inside, not visible, closes the waist to 24 in"},
			{"label": "Slit", "description": "On the side"},
		])
		synced = export_catalog()["website_items"][out["item_code"]]
		self.assertEqual((synced["garment_length_inches"], synced["garment_slit"]), ("58–60", "Side"))

		item["garment_details_hidden"] = 1
		self.assertEqual(product_page._garment_specs(item, []), [])

	def test_a_belt_shows_and_a_piece_with_no_details_shows_nothing(self):
		out = self.finalize(make_session(), garment={"garment_belt": "Outside", "garment_waist": "Narrow", "garment_waist_inches": "30"})
		item = product_page._resolve_item(frappe.db.get_value("Website Item", {"item_code": out["item_code"]}, "route"))
		self.assertEqual(product_page._garment_specs(item, []), [
			{"label": "Waist", "description": "Narrow, 30 in, opens up"},
			{"label": "Belt", "description": "On the outside, adjusts the waist"},
		])
		out = self.finalize(make_session())
		item = product_page._resolve_item(frappe.db.get_value("Website Item", {"item_code": out["item_code"]}, "route"))
		self.assertEqual(product_page._garment_specs(item, []), [])

	def test_a_size_named_for_a_length_has_its_own_inches(self):
		sess = make_session()
		studio.set_options(sess.name, "Size", frappe.as_json([
			{"label": "Mini", "price": 300, "inches": "34"}, {"label": "Maxi", "price": 400, "inches": "58/60"},
		]))
		add_labeled_photo(studio._get_session(sess.name), "Maxi")
		with patch.object(gemini, "edit_image", return_value=jpeg_bytes(800, 1000)) as call:
			studio.generate(sess.name, [self.prompt], engine=studio.ENGINE_GEMINI, option_label="Maxi", garment={"garment_waist": "Wide"})
		self.assertIn("Length: maxi, 58–60 inches", call.call_args.kwargs["prompt"])

		out = self.finalize(studio._get_session(sess.name))
		codes = frappe.get_all("Item", filters={"variant_of": out["item_code"]}, fields=["name", "item_name"])
		lengths = {
			c.item_name.rpartition(" — ")[2]: frappe.db.get_value("Website Item", {"item_code": c.name}, ["garment_length", "garment_length_inches", "garment_waist"])
			for c in codes
		}
		self.assertEqual(lengths, {"Mini": ("Mini", "34", "Wide"), "Maxi": ("Maxi", "58–60", "Wide")})

		item = product_page._resolve_item(frappe.db.get_value("Website Item", {"item_code": out["item_code"]}, "route"))
		specs = product_page._garment_specs(item, product_page._variants(item))
		self.assertEqual(specs[0]["label"], "Length")
		self.assertIn("Maxi: 58–60 in", specs[0]["description"])
		self.assertIn("Mini: 34 in", specs[0]["description"])

	def test_variants_travel_in_the_catalog_sync(self):
		sess = self.session_with("Size", [{"label": "Mini", "price": 350}])
		out = self.finalize(sess)
		data = export_catalog()
		variant = frappe.get_all("Item", filters={"variant_of": out["item_code"]}, pluck="name")[0]
		self.assertEqual(data["items"][variant]["variant_of"], out["item_code"])
		self.assertEqual(data["items"][variant]["attributes"], [{"attribute": "Size", "attribute_value": "Mini"}])
		self.assertEqual(data["prices"][variant]["price_list_rate"], 350.0)
		self.assertIn(variant, data["website_items"])
