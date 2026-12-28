"""
This repository is the free version: no file, route, service or import of a Premium function is in it.

Run from the repository root: `python -m unittest discover -s tests -t .`
"""

from __future__ import annotations

import re
import unittest

from tests.tree import files, texts

# Files and folders of Premium functions.
PREMIUM_PATHS = re.compile(
    r"(^|/)(autopilot[^/]*|assist\.py|toolloop\.py|ai|ai_[^/]*\.py|chatgpt_oauth\.py|openrouter_oauth\.py"
    r"|kronos[-_]?lab[^/]*|kronoslab|mcp[-_.][^/]*|\.mcp[^/]*|mcp-access|ssh_tunnel\.py|tunnel_routes\.py"
    r"|netrules\.py|AssistantPanel\.tsx|AiCard\.tsx|McpCard\.tsx|TunnelCard\.tsx)(/|$)",
    re.IGNORECASE,
)
PREMIUM_PY_IMPORT = re.compile(
    r"^\s*(?:from\s+\.*(?:\S+\.)?|import\s+(?:\S+\.)?)"
    r"(autopilot\w*|assist|toolloop|ai_routes|mcp\w*|kronos_lab\w*|kronoslab|chatgpt_oauth|openrouter_oauth"
    r"|ssh_tunnel|tunnel_routes|netrules|anthropic|openai)\b",
    re.MULTILINE,
)
PREMIUM_TS_IMPORT = re.compile(
    r"""(?:from\s+|import\s*\(\s*)["'][^"']*(autopilot|AssistantPanel|kronos-lab|mcp|tunnel|AiCard)""",
    re.IGNORECASE,
)
PREMIUM_ROUTES = re.compile(
    r"/api/(assist|autopilot|mcp|kronos-lab|ai|settings/(ai|mcp|tunnel))(?![\w-])", re.IGNORECASE
)
PREMIUM_REQUIREMENTS = re.compile(
    r"^\s*(anthropic|openai|mcp|fastmcp)\b", re.MULTILINE | re.IGNORECASE
)
PREMIUM_SERVICES = re.compile(r"^\s*-?\s*(kronos[-_]lab|mcp[-_]\w+)\s*:?\s*$", re.MULTILINE)
# A mention in any text: a comment or a message about a function that is not here.
PREMIUM_WORDS = re.compile(
    r"auto[-_ ]?pilot|assistant|kronos[-_ ]?(ai[-_ ]?)?lab|\bAI-LAB\b|\bmcp", re.IGNORECASE
)

# The one page that says what Premium is, its menu entry, the guide, and the tests that check they are all there is.
MAY_NAME_PREMIUM = {
    "README.md",
    "platform/web/src/app/premium/page.tsx",
    "platform/web/src/lib/nav.ts",
    "platform/web/e2e/tests/page-numbers.spec.ts",
    "tests/test_no_premium.py",
    "tests/test_publish.py",  # gives the image check files that it must find
    # the free side of Premium: it gets, checks and starts the package
    "platform/api/premium_routes.py",
    "platform/premium/zevs_premium/launcher.py",
    "platform/premium/tests/rig.py",
    "platform/premium/tests/containers/test_launcher.py",
    "platform/web/src/lib/premium.ts",
    "platform/web/src/lib/premium.test.ts",
}
# the settings of the lab service: these four words and no others
MAY_BE_WORDS = {
    "docker-compose.yml": re.compile(r"\bKRONOS_LAB_(DIR|MODEL_DIR|THREADS|TOKEN)\b"),
}


# the two icons of the README's table that announces the Premium functions: drawings, no code
ANNOUNCEMENT_ICONS = {"docs/img/autopilot.svg", "docs/img/mcp.svg"}


class TestNoPremium(unittest.TestCase):
    maxDiff = None

    def hits(self, pattern: re.Pattern[str], only: tuple[str, ...] = ()) -> list[str]:
        found = []
        for rel, text in texts():
            if rel.endswith("package-lock.json"):  # checksums: any letters can appear in them
                continue
            if rel == "tests/test_no_premium.py" or (only and not rel.endswith(only)):
                continue
            if rel in MAY_BE_WORDS:
                text = MAY_BE_WORDS[rel].sub("", text)  # no newline goes: line numbers stay
            for match in pattern.finditer(text):
                line = text.count("\n", 0, match.start()) + 1
                found.append(f"{rel}:{line}: {match.group(0).strip()}")
        return found

    def test_no_premium_files(self) -> None:
        found = [rel for rel, _ in files() if PREMIUM_PATHS.search(rel)]
        self.assertEqual([rel for rel in found if rel not in ANNOUNCEMENT_ICONS], [])

    def test_no_premium_python_imports(self) -> None:
        self.assertEqual(self.hits(PREMIUM_PY_IMPORT, (".py",)), [])

    def test_no_premium_web_imports(self) -> None:
        self.assertEqual(self.hits(PREMIUM_TS_IMPORT, (".ts", ".tsx", ".js", ".mjs")), [])

    def test_no_premium_routes(self) -> None:
        self.assertEqual(self.hits(PREMIUM_ROUTES), [])

    def test_no_premium_packages(self) -> None:
        self.assertEqual(self.hits(PREMIUM_REQUIREMENTS, ("requirements.txt",)), [])

    def test_no_premium_services(self) -> None:
        self.assertEqual(self.hits(PREMIUM_SERVICES, (".yml", ".yaml")), [])

    def test_premium_is_named_only_where_it_is_announced(self) -> None:
        found = [h for h in self.hits(PREMIUM_WORDS) if h.split(":", 1)[0] not in MAY_NAME_PREMIUM]
        self.assertEqual(found, [], "\n".join(found))

    def test_nothing_is_called_coming_soon(self) -> None:
        # the functions exist; only the sale of the Premium version is still to open
        found = self.hits(re.compile(r"coming soon", re.IGNORECASE))
        allowed = (
            "platform/web/e2e/tests/page-numbers.spec.ts"  # it looks for the words on every page
        )
        self.assertEqual([h for h in found if not h.startswith(allowed)], [])


if __name__ == "__main__":
    unittest.main()
