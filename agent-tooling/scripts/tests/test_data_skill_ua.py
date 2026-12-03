"""The wikimedia-data-collection skills send the User-Agent outbound-identity.json defines.

Those skills run in Cowork VMs without agent-tooling, so their examples carry the UA as a
literal. This test fails when a skill drifts from the registered identity, or goes back to a
placeholder or an e-mail address.

Run: python3 -m unittest agent-tooling.scripts.tests.test_data_skill_ua
"""
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
IDENTITY = ROOT / "agent-tooling" / "settings" / "outbound-identity.json"
SKILLS = ROOT / "cowork-skills" / "wikimedia-data-collection"
ENTRY = {  # skill folder -> outbound-identity entry
    "mediawiki-action-api": "mediawiki-action-api",
    "wikidata-sparql": "wikidata-sparql",
    "wikimedia-analytics-api": "wikimedia-analytics",
    "phabricator-conduit": "mediawiki-action-api",  # no own entry; same Wikimedia form
}


def expected_ua(entry):
    cfg = json.loads(IDENTITY.read_text())
    tpl = cfg["entries"][entry]["user_agent"]
    return re.sub(r"\{([a-z0-9-]+)\}", lambda m: cfg["identities"][m.group(1)]["value"], tpl)


def skill_ua(text):
    m = re.search(r'UA = \("([^"]+) "\n', text)
    return m.group(1) if m else None


class TestDataSkillUA(unittest.TestCase):
    def test_each_skill_matches_identity(self):
        for folder, entry in ENTRY.items():
            with self.subTest(skill=folder):
                text = (SKILLS / "skills" / folder / "SKILL.md").read_text()
                self.assertEqual(skill_ua(text), expected_ua(entry))

    def test_no_placeholder_or_email(self):
        for path in [SKILLS / "README.md", *sorted(SKILLS.glob("skills/*/SKILL.md"))]:
            with self.subTest(file=path.name):
                text = path.read_text()
                self.assertNotIn("WikimediaResearch/", text)
                self.assertIsNone(re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", text))

    def test_catches_drift(self):
        bad = 'UA = ("WikimediaResearch/1.0 (you@example.org; x) "\n'
        self.assertNotEqual(skill_ua(bad), expected_ua("mediawiki-action-api"))


if __name__ == "__main__":
    unittest.main()
