"""
Patch D73: nothing the owner reads in the API (messages, notes, view fields) names a docker command, a compose
profile or the .env file for candle recording or the forecaster. The sources of the API are read as text; a text that
is only a comment or a docstring is held to the same rule so that it cannot come back by accident.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

API = Path(__file__).resolve().parents[1]
SOURCES = sorted(p for p in API.rglob("*.py") if "tests" not in p.parts)

LATER = "left for a later patch: an owner-facing instruction outside D73 (the engine, the legacy mode, a folder)"
CODE = "a code comment or docstring about the Docker setup, not text the owner reads"
NETWORK = "describes the Docker network in an error text, names no command"
FULL_DISK = "names the Docker Desktop app, no command: the sure way to end a strategy when nothing can be written"
# Exact file plus exact line. D73 does not rewrite the LATER entries; the later patch only has to shrink this list.
ALLOWED_LINES: dict[tuple[str, str], str] = {
    (
        "_shared.py",
        "key store). The Docker build copies them next to this file as `_node_<name>.py`; when running from",
    ): CODE,
    (
        "deployments.py",
        "The API has no Docker socket and no exchange keys. A deployment is a manifest published",
    ): CODE,
    (
        "deployments.py",
        '+ " (an old setting). Recreate the demo node so that it is paper only, then "',
    ): LATER,
    (
        "deployments.py",
        'where = f"set {KEY_VARS[req.environment]} in .env and recreate the node"',
    ): LATER,
    (
        "deployments.py",
        '"and can open new positions. To end it now, stop Zevs in Docker Desktop first, then close the "',
    ): FULL_DISK,
    (
        "deployments.py",
        '"and it can open a new position. To end it now, stop Zevs in Docker Desktop first, then close the "',
    ): FULL_DISK,
    (
        "forecaster_client.py",
        "Patch D73: an answer of a forecaster from before the patch names a docker command when the model",
    ): CODE,
    (
        "forecaster_client.py",
        'if "docker compose" in text.lower() or "forecaster-download" in text.lower():',
    ): "recognises an OLD forecaster's command text in order to remove it",
    (
        "main.py",
        '"mode): two nodes must never trade one exchange account. Recreate the demo node so it is "',
    ): LATER,
    ("main.py", '"Demo and recreate the demo node first. Nothing was deployed.",'): LATER,
    (
        "manifest.py",
        "place it exists: `_node_manifest.py` next to this file (copied there by the Docker build), the",
    ): CODE,
}


class TestNoCommandsInOwnerText(unittest.TestCase):
    def test_there_are_sources_to_read(self) -> None:
        self.assertGreater(len(SOURCES), 40)

    def test_no_source_of_the_api_names_a_docker_command_or_a_compose_profile(self) -> None:
        bad = []
        for path in SOURCES:
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                lowered = line.lower()
                if path.name == "forecaster_client.py" and "text.lower()" in line:
                    continue  # `plain_detail` recognises such a text in order to REMOVE it
                if (
                    "docker compose" in lowered
                    or "--profile" in lowered
                    or "forecaster-download" in lowered
                ):
                    bad.append(f"{path.name}:{n}: {line.strip()[:100]}")
        self.assertEqual(bad, [])

    def test_the_words_docker_and_recreate_the_are_only_where_they_are_listed(self) -> None:
        """
        Widened rule (round 2): no line of the API sources has the word `docker ` or `recreate the` unless that
        exact line (file and whole stripped line) is in `ALLOWED_LINES`. A new text in an allowlisted file is
        caught: the exemption is for the listed lines only.
        """
        found = set()
        for path in SOURCES:
            rel = path.relative_to(API).as_posix()
            for line in path.read_text(encoding="utf-8").splitlines():
                lowered = line.lower()
                if "docker " in lowered or "recreate the" in lowered:
                    found.add((rel, line.strip()))
        unlisted = sorted(found - set(ALLOWED_LINES))
        self.assertEqual(unlisted, [])
        # the list only ever shrinks: an entry whose line is gone must be deleted from it
        self.assertEqual(sorted(set(ALLOWED_LINES) - found), [])

    def test_the_allowlist_has_a_reason_for_every_entry_and_no_command(self) -> None:
        for (rel, line), reason in ALLOWED_LINES.items():
            self.assertTrue(reason, (rel, line))
            if (
                "recognises" not in reason
            ):  # the one line that recognises an old forecaster's command text
                self.assertNotIn("docker compose", line.lower(), (rel, line))
            self.assertNotIn("--profile", line, (rel, line))

    def test_no_source_tells_the_owner_to_set_a_record_line_in_the_env_file(self) -> None:
        bad = []
        for path in SOURCES:
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                if re.search(r"RECORD_(BARS|BAR_SPEC|SECOND_BARS)", line) and ".env" in line:
                    bad.append(f"{path.name}:{n}")
                if re.search(r"(set|Set|switch).{0,40}RECORD_(BARS|SECOND_BARS)=", line):
                    bad.append(f"{path.name}:{n}")
        self.assertEqual(bad, [])

    def test_the_two_messages_that_used_to_name_a_command_say_it_starts_with_the_lab(self) -> None:
        from platform_api import chart_forecast, forecast_prep

        err = chart_forecast.unavailable({"message": "refused"})
        self.assertIn("starts with the lab by itself", err.message)
        self.assertNotIn("docker", err.message)
        self.assertNotIn("docker", chart_forecast.START_COMMAND)
        self.assertEqual(forecast_prep.__name__, "platform_api.forecast_prep")


if __name__ == "__main__":
    unittest.main()
