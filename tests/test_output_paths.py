import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


script = next(Path(__file__).resolve().parents[1].glob("page_capture_*_v*.py"))
capture = runpy.run_path(str(script))
paths = capture["build_output_paths"]
exists = capture["already_captured"]


class OutputPathsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        output = patch.dict(paths.__globals__, OUTPUT_DIR=folder.name, IMAGE_EXT=".jpg")
        output.start()
        self.addCleanup(output.stop)

    def test_short_name_unchanged(self):
        image, archive = paths("https://example.com/es/offer/?category=tv", "PC", "1218")
        self.assertEqual(Path(image).name, "ES_PC_offer_page_category-tv_1218.jpg")
        self.assertEqual(Path(archive), Path(image).with_suffix(".mhtml"))

    def test_long_names_keep_date_and_device(self):
        url = "https://example.com/es/offer/?category=" + "a" * 200
        image, archive = paths(url, "PC", "1218")
        self.assertLessEqual(len(Path(image).name), 120)
        self.assertRegex(Path(image).name, r"^ES_PC_offer_page_.*_[a-f0-9]{16}_1218\.jpg$")
        self.assertEqual(Path(archive), Path(image).with_suffix(".mhtml"))
        self.assertEqual(archive.replace("_1218.mhtml", "_1219.mhtml"), paths(url, "PC", "1219")[1])
        self.assertNotEqual(image, paths(url, "MO", "1218")[0])

    def test_resume_only_skips_same_url_after_foldering(self):
        url = "https://example.com/es/" + "a" * 200
        for name in paths(url, "MO", "1218"):
            target = Path(name).parent / "ES" / Path(name).name
            target.parent.mkdir(exist_ok=True)
            target.touch()
        self.assertTrue(exists(*paths(url, "MO", "1218")))
        self.assertFalse(exists(*paths(url + "b", "MO", "1218")))
