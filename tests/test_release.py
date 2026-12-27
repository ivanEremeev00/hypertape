"""Offline checks for the remote-only MCP manifest and discovery pages."""

import json
import re
import unittest
from pathlib import Path
from xml.etree import ElementTree

import hypertape_mcp as mcp

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
SITE = "https://hypertape.tgharbor.fyi"
REGISTRY_ID = "io.github.ivanEremeev00/hypertape"


class ReleaseTests(unittest.TestCase):
    def test_registry_manifest(self):
        manifest = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["$schema"], "https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json")
        self.assertEqual(manifest["name"], REGISTRY_ID)
        # ServerDetail limits in the 2025-12-11 schema. The publisher checks the full schema in CI.
        for key in ("description", "title"):
            self.assertIsInstance(manifest[key], str)
            self.assertTrue(1 <= len(manifest[key]) <= 100, key)
        self.assertEqual(manifest["websiteUrl"], SITE)
        self.assertEqual(manifest["repository"], {
            "url": "https://github.com/ivanEremeev00/hypertape", "source": "github",
        })
        self.assertEqual(manifest["remotes"], [{"type": "streamable-http", "url": SITE + "/mcp"}])

    def test_every_version_matches(self):
        """The registry rejects a version it already has, so a release must bump all of these together."""
        version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
        self.assertRegex(version, r"^\d+\.\d+\.\d+$")
        self.assertEqual(json.loads((ROOT / "server.json").read_text(encoding="utf-8"))["version"], version)
        self.assertEqual(mcp.SERVER_VERSION, version)
        packages = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))["package"]
        self.assertEqual([p["version"] for p in packages if p["name"] == "hypertape-mcp"], [version])
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertEqual(set(re.findall(r"(?:HyperTape MCP v|hypertape-mcp:)(\d[\d.]*\d)", readme)), {version})

    def test_publish_workflow_checks_the_tag_first(self):
        """Matching files are not enough: v1.3.0 was tagged while all of them still said 1.2.1."""
        workflow = (ROOT / ".github/workflows/publish-mcp.yml").read_text(encoding="utf-8")
        self.assertIn('[ "$GITHUB_REF_NAME" != "v$version" ]', workflow)
        self.assertLess(workflow.index("$GITHUB_REF_NAME"), workflow.index("mcp-publisher login"))

    def test_llms_guide_and_sitemap(self):
        guide = (DOCS / "llms.txt").read_text(encoding="utf-8")
        for text in (SITE + "/mcp", REGISTRY_ID, "@HyperTapeHLBot", "?start=web", "@HyperTapeHL", *mcp.TOOLS):
            self.assertIn(text, guide)
        sitemap = ElementTree.parse(DOCS / "sitemap.xml")
        self.assertIn(SITE + "/llms.txt", [loc.text for loc in sitemap.findall(".//{*}loc")])

    def test_discovery_markup(self):
        page = (DOCS / "index.html").read_text(encoding="utf-8")
        self.assertIn(SITE + "/llms.txt", page)
        self.assertIn(REGISTRY_ID, page)
        markup = re.search(r'<script type="application/ld\+json">(.*?)</script>', page, re.DOTALL)
        self.assertIsNotNone(markup)
        graph = json.loads(markup[1])["@graph"]
        nodes = {item["@type"]: item for item in graph}
        self.assertEqual(nodes["SoftwareApplication"]["url"], SITE + "/")
        for question in nodes["FAQPage"]["mainEntity"]:
            self.assertIn(f'<summary>{question["name"]}</summary>', page)
            self.assertIn(f'<p>{question["acceptedAnswer"]["text"]}</p>', page)

    def test_scanner_examples(self):
        page = (DOCS / "index.html").read_text(encoding="utf-8")
        scanner = page.split('<section id="scanner"', 1)[1].split("</section>", 1)[0]
        self.assertIn("Try live example wallet", scanner)
        addresses = re.findall(r'<button [^>]*data-addr="(0x[0-9a-fA-F]{40})"', scanner)
        self.assertIn(len(addresses), (2, 3))
        self.assertEqual(len(set(addresses)), len(addresses))
        self.assertIn("https://t.me/HyperTapeHLBot?start=scanner", page)
