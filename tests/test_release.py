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
APP = "https://copy.tgharbor.fyi"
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
        self.assertEqual(manifest["websiteUrl"], APP)
        self.assertEqual(manifest["repository"], {
            "url": "https://github.com/ivanEremeev00/hypertape", "source": "github",
        })
        self.assertEqual(manifest["remotes"], [{"type": "streamable-http", "url": APP + "/mcp"}])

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
        for name in ("AGENTS.md", "skills/copyharbor/SKILL.md"):
            self.assertEqual(set(re.findall(r"\b\d+\.\d+\.\d+\b", (ROOT / name).read_text(encoding="utf-8"))), {version})

    def test_publish_workflow_checks_the_tag_first(self):
        """Matching files are not enough: v1.3.0 was tagged while all of them still said 1.2.1."""
        workflow = (ROOT / ".github/workflows/publish-mcp.yml").read_text(encoding="utf-8")
        self.assertIn('[ "$GITHUB_REF_NAME" != "v$version" ]', workflow)
        self.assertLess(workflow.index("$GITHUB_REF_NAME"), workflow.index("mcp-publisher login"))

    def test_pypi_workflow_is_checked_and_opt_in(self):
        workflow = (ROOT / ".github/workflows/publish-pypi.yml").read_text(encoding="utf-8")
        check, publish = workflow.split("\n  publish:\n")
        self.assertIn('[ "$GITHUB_REF_NAME" != "v$version" ]', check)
        self.assertLess(check.index("$GITHUB_REF_NAME"), check.index("uv build"))
        self.assertLess(check.index("twine check"), check.index("actions/upload-artifact@"))
        self.assertNotIn("id-token", check)
        for text in ("needs: build-and-check", "if: vars.PYPI_PUBLISH_ENABLED == 'true'", "environment: pypi",
                     "id-token: write", "pypa/gh-action-pypi-publish@"):
            self.assertIn(text, publish)
        self.assertNotIn("secrets.", workflow)  # Trusted Publishing needs no stored token.

    def test_readme_opens_with_the_canonical_sentence(self):
        # The website shows the same sentence, so compare the text a reader sees.
        sentence = (
            "CopyHarbor (copy.tgharbor.fyi) is a non-custodial Hyperliquid copy-trading app with a free "
            "leaderboard of copyable wallets; its open-source engine is HyperTape (hypertape-copy), and its only fee "
            "is 0.03% per copied fill."
        )
        lines = (ROOT / "README.md").read_text(encoding="utf-8").splitlines()
        title = "# Hyperliquid Copy Trading Bot & MCP Server (HyperTape / CopyHarbor)"
        rendered = re.sub(r"\[([^]]+)\]\([^)]+\)", r"\1", lines[2]).replace("`", "")
        self.assertEqual([*lines[:2], rendered, lines[3]], [title, "", sentence, ""])
        self.assertIn("[copy.tgharbor.fyi](https://copy.tgharbor.fyi/)", lines[2])

    def test_readme_links_work_on_pypi(self):
        """PyPI shows the README without the repository, so relative links and images break there."""
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        targets = re.findall(r"\]\(([^)\s]+)\)", readme)
        self.assertEqual([t for t in targets if not t.startswith(("https://", "#"))], [])
        repo = r"https://(?:github\.com/ivanEremeev00/hypertape/blob|raw\.githubusercontent\.com/ivanEremeev00/hypertape)/main/"
        files = [m[1] for t in targets if (m := re.fullmatch(repo + r"([^#]+)(?:#.*)?", t))]
        self.assertTrue(files)
        for name in files:
            self.assertTrue((ROOT / name).is_file(), name)

    def test_llms_guide_and_sitemap(self):
        guide = (DOCS / "llms.txt").read_text(encoding="utf-8")
        for text in (SITE + "/mcp", REGISTRY_ID, "@HyperTapeHLBot", "?start=web", "@HyperTapeHL", *mcp.TOOLS):
            self.assertIn(text, guide)
        sitemap = ElementTree.parse(DOCS / "sitemap.xml")
        self.assertIn(SITE + "/llms.txt", [loc.text for loc in sitemap.findall(".//{*}loc")])
