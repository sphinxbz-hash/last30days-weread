"""Exercise the request sent to the read-only gateway without a real account."""
from io import BytesIO
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import booklists


class WeReadManifestTests(unittest.TestCase):
    def test_legacy_and_metadata_versions(self):
        for field, expected in [
            ("version: 1.0.6", "1.0.6"),
            ("metadata:\n  version: 1.0.7", "1.0.7"),
            ('metadata:\n  version: "1.0.8"', "1.0.8"),
        ]:
            with self.subTest(field=field), TemporaryDirectory() as root:
                Path(root, "SKILL.md").write_text(
                    f"---\nname: weread-skills\n{field}\n---\n", encoding="utf-8-sig")
                with patch.dict(os.environ, WEREAD_SKILL_DIR=root, WEREAD_API_KEY="test-only"), \
                     patch.object(booklists, "urlopen", return_value=BytesIO(b"{}")) as send:
                    booklists.api("/shelf/sync")
                    body = json.loads(send.call_args.args[0].data)
                    self.assertEqual(body, {"api_name": "/shelf/sync", "skill_version": expected})

    def test_never_guess_version_from_unrelated_fields_or_body(self):
        with TemporaryDirectory() as root:
            Path(root, "SKILL.md").write_text(
                "---\nname: weread-skills\nother:\n  version: 9.9.9\n---\nversion: 1.0.6\n",
                encoding="utf-8")
            with patch.dict(os.environ, WEREAD_SKILL_DIR=root, WEREAD_API_KEY="test-only"), \
                 patch.object(booklists, "urlopen") as send:
                with self.assertRaisesRegex(ValueError, "版本"):
                    booklists.api("/shelf/sync")
                send.assert_not_called()

    def test_search_uses_gateway_default_count_and_keeps_ebook_groups(self):
        book = {"bookId": "123", "title": "Example"}
        group = {"scope": 17, "books": [{"bookInfo": book}]}
        with patch.object(booklists, "api", return_value={"results": [group]}) as send:
            rows = booklists.search("Example", "Find the ebook")
        send.assert_called_once_with("/store/search", scope=10, keyword="Example",
                                     context="Find the ebook")
        self.assertEqual([row["bookId"] for row in rows], ["123"])
