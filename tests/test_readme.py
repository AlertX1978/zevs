"""The pages a person reads first: every local link and picture is there, and nothing is loaded from elsewhere."""

from __future__ import annotations

import re
import unittest
from collections.abc import Iterator

from tests.tree import ROOT

PAGES = ("README.md", "docs/INSTALL.md", "AGENTS.md")
# [text](target), <a href="target">, <img src="target">
MARKDOWN = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)\)")
HTML_LINK = re.compile(r'<a\s[^>]*?href="([^"]+)"')
PICTURE = re.compile(r'<img\s[^>]*?src="([^"]+)"|!\[[^\]]*\]\(([^)\s]+)\)')


def prose(page: str) -> str:
    """The text without code blocks: a line such as "# comment" in one is no heading."""
    return re.sub(r"(?ms)^```.*?^```", "", (ROOT / page).read_text(encoding="utf-8"))


def anchors(page: str) -> set[str]:
    """The names GitHub gives the headings."""
    found = set()
    for heading in re.findall(r"(?m)^#{1,6} +(.+?) *$", prose(page)):
        found.add(re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-"))
    return found


def targets(pattern: re.Pattern[str]) -> Iterator[tuple[str, str]]:
    for page in PAGES:
        for match in pattern.finditer(prose(page)):
            yield page, next(group for group in match.groups() if group)


class TestThePagesForReaders(unittest.TestCase):
    def test_every_local_link_leads_to_a_file_and_a_heading(self) -> None:
        wrong = []
        for pattern in (MARKDOWN, HTML_LINK):
            for page, target in targets(pattern):
                if re.match(r"[a-z]+:", target):
                    continue
                name, _, anchor = target.partition("#")
                path = (ROOT / page).parent / name if name else ROOT / page
                if not path.is_file():
                    wrong.append(f"{page}: {target}")
                elif anchor and anchor not in anchors(path.resolve().relative_to(ROOT).as_posix()):
                    wrong.append(f"{page}: {target}")
        self.assertEqual(wrong, [])

    def test_every_picture_is_a_file_of_the_repository(self) -> None:
        found = list(targets(PICTURE))
        self.assertGreater(len(found), 10)
        wrong = [
            f"{page}: {target}"
            for page, target in found
            if re.match(r"([a-z]+:|//)", target) or not ((ROOT / page).parent / target).is_file()
        ]
        self.assertEqual(wrong, [])

    def test_no_picture_is_left_unused_and_no_drawing_loads_anything(self) -> None:
        readme = prose("README.md")
        for path in sorted((ROOT / "docs" / "img").iterdir()):
            self.assertIn(f'"docs/img/{path.name}"', readme)
            if path.suffix == ".svg":
                drawing = path.read_text(encoding="utf-8").replace(
                    'xmlns="http://www.w3.org/2000/svg"', ""
                )
                self.assertNotRegex(drawing, r"https?://|url\(|<script|<image", path.name)


# The lessons on YouTube: the words of the link, its address and how long the video is.
INSTALL_LESSON = "[Install Zevs on Windows](https://youtu.be/ZboXPKov52M) (4 minutes 22 seconds)."
FIRST_LESSON = "[Build your first strategy](https://youtu.be/N-UM-kSzGoI) (4 minutes 42 seconds)."
PREMIUM_LESSON = "[Zevs Premium](https://youtu.be/uo_24mQBm4w) (5 minutes 20 seconds)."


def section(heading: str) -> str:
    return prose("README.md").split(f"\n## {heading}\n")[1].split("\n## ")[0]


class TestTheVideoLessons(unittest.TestCase):
    def test_the_install_part_starts_with_its_lesson(self) -> None:
        part = section("Install")
        self.assertIn(f"Video: {INSTALL_LESSON}\n", part)
        self.assertLess(part.index(INSTALL_LESSON), part.index("**Windows: one setup file**"))

    def test_the_other_two_parts_have_their_lesson(self) -> None:
        first = section("Your first strategy")
        self.assertIn(f"Video: {FIRST_LESSON}\n", first)
        # the lesson builds another strategy than the steps of this page
        self.assertIn("It builds a simpler strategy", first)
        self.assertIn(f"Video: {PREMIUM_LESSON}\n", section("Premium version"))

    def test_the_special_cases_page_has_the_install_lesson_at_its_top(self) -> None:
        top = prose("docs/INSTALL.md").split("\n## ")[0]
        self.assertIn("](../README.md#install)", top)
        self.assertIn(f"Video: {INSTALL_LESSON}\n", top)


if __name__ == "__main__":
    unittest.main()
