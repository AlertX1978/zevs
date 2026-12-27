"""
Puts the licence texts of the Rust crates compiled into the engine into one folder per crate (build stage of the
Dockerfile beside this file): every LICENSE*, LICENCE*, COPYING*, NOTICE* and UNLICENSE* of the crate's sources.
A crate that ships no text gets the standard text of the licence its Cargo.toml names; a licence this file does
not know stops the build.

Usage: python3 crate_licenses.py CARGO_HOME OUTPUT_FOLDER
"""

from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path

import tomllib

NAMED = re.compile(r"(?i)^(licen[cs]es?|copying|notice|unlicense)([-_.].*)?$")
CODE = {".rs", ".py", ".c", ".h", ".go", ".js"}
COMMON = Path("/usr/share/common-licenses")

MIT = """MIT License

Copyright (c) {authors}

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated
documentation files (the "Software"), to deal in the Software without restriction, including without limitation
the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and
to permit persons to whom the Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all copies or substantial portions of
the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO
THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF
CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS
IN THE SOFTWARE.
"""

BSD_3 = """BSD 3-Clause License

Copyright (c) {authors}

Redistribution and use in source and binary forms, with or without modification, are permitted provided that the
following conditions are met:

1. Redistributions of source code must retain the above copyright notice, this list of conditions and the
   following disclaimer.
2. Redistributions in binary form must reproduce the above copyright notice, this list of conditions and the
   following disclaimer in the documentation and/or other materials provided with the distribution.
3. Neither the name of the copyright holder nor the names of its contributors may be used to endorse or promote
   products derived from this software without specific prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS" AND ANY EXPRESS OR IMPLIED
WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR
PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT,
INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY
THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING
IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
"""

# this licence allows its address in place of its text
BLUE_OAK = "Blue Oak Model License 1.0.0: <https://blueoakcouncil.org/license/1.0.0>\n\nCopyright (c) {authors}\n"


def standard_text(licence: str, authors: str) -> str:
    for name in ("Apache-2.0", "MPL-2.0", "CC0-1.0"):
        if name in licence:
            return (COMMON / name).read_text(encoding="utf-8")
    for name, text in (("MIT", MIT), ("BSD-3-Clause", BSD_3), ("BlueOak-1.0.0", BLUE_OAK)):
        if name in licence:
            return text.format(authors=authors)
    raise SystemExit(f"no standard text for the licence {licence!r}")


def crates(cargo_home: Path) -> list[Path]:
    registry = [p for p in cargo_home.glob("registry/src/*/*") if p.is_dir()]
    git = [p.parent for p in cargo_home.glob("git/checkouts/*/*/Cargo.toml")]
    return sorted(registry + git)


def copy_texts(crate: Path, target: Path) -> bool:
    found = False
    for path in sorted(crate.rglob("*")):
        if not path.is_file() or path.suffix.lower() in CODE:
            continue
        parts = path.relative_to(crate).parts
        if any(NAMED.match(part) for part in parts):
            out = target.joinpath(*parts)
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, out)
            found = True
    return found


def main(cargo_home: Path, output: Path) -> None:
    for crate in crates(cargo_home):
        target = output / (crate.name if "registry" in crate.parts else crate.parent.name)
        if copy_texts(crate, target):
            continue
        package = tomllib.loads((crate / "Cargo.toml").read_text(encoding="utf-8")).get(
            "package", {}
        )
        authors = package.get("authors")
        authors = ", ".join(authors) if isinstance(authors, list) and authors else None
        text = standard_text(str(package.get("license")), authors or f"the authors of {crate.name}")
        target.mkdir(parents=True, exist_ok=True)
        (target / "LICENSE").write_text(text, encoding="utf-8")
    print(f"{len(list(output.iterdir()))} crates in {output}")


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
