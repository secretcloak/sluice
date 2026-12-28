"""Put the demo page together: uv run python site/build.py

The page runs Sluice's own rules in the visitor's browser. Python for the browser comes from
Pyodide and the fonts from Fontsource, both on npm. The other packages come from PyPI in the
versions of uv.lock. Every download is checked against a known hash, and the finished page loads
nothing from other sites.
"""

import hashlib
import io
import shutil
import tarfile
import tomllib
import zipfile
from base64 import b64decode
from pathlib import Path
from urllib.request import urlopen

HERE = Path(__file__).parent
ROOT = HERE.parent
NPM = "https://registry.npmjs.org"
PYODIDE = (
    f"{NPM}/pyodide/-/pyodide-314.0.8.tgz",
    "74Wq1kXOC+CCEzAfxuRAO701nAcCMLjf8NrwvWpu8S41dVMXwXmLQ05dYB+F4e46AdnGo0oq7YHSVUpHsoarLQ==",
)
PYODIDE_FILES = (
    "pyodide.mjs",
    "pyodide.asm.mjs",
    "pyodide.asm.wasm",
    "python_stdlib.zip",
    "pyodide-lock.json",
)
FONTS = {
    "sofia-sans": (
        f"{NPM}/@fontsource-variable/sofia-sans/-/sofia-sans-6.0.0.tgz",
        "7kKGeGHo5G6UldDBR0lgQ1DQKLRevh4ZfyMJetU85D+COhSg/ioyD6cNLg32lnohe5VHugK1Ib9+OQRsAskJGw==",
    ),
    "sofia-sans-extra-condensed": (
        f"{NPM}/@fontsource-variable/sofia-sans-extra-condensed/-/"
        "sofia-sans-extra-condensed-6.0.0.tgz",
        "y7pVt2T6WY1rlInl36y84j6AJqLE3q5SBMgb4PfnHIqnYDcvt7HNd7Z0qTFOV9CZSkIbejv10cBqhgcZC0B+DQ==",
    ),
}
# What the rules import, and the file of each package that runs in a browser.
PACKAGES = {
    "pydantic": "-py3-none-any.whl",
    "pydantic-core": "-cp314-cp314-pyemscripten_2026_0_wasm32.whl",
    "typing-extensions": "-py3-none-any.whl",
    "typing-inspection": "-py3-none-any.whl",
    "annotated-types": "-py3-none-any.whl",
    "pyyaml": ".tar.gz",
}
RULES = ("__init__", "config", "engine", "leaks", "marks", "text")


def fetch(url: str, algorithm: str, digest: bytes) -> io.BytesIO:
    with urlopen(url, timeout=60) as answer:
        data = answer.read()
    if hashlib.new(algorithm, data).digest() != digest:
        raise SystemExit(f"{url} is not the file that was expected")
    return io.BytesIO(data)


def from_npm(url: str, digest: str) -> tarfile.TarFile:
    return tarfile.open(fileobj=fetch(url, "sha512", b64decode(digest)))


def member(archive: tarfile.TarFile, name: str) -> bytes:
    file = archive.extractfile(name)
    if file is None:
        raise SystemExit(f"{archive.name} has no {name}")
    return file.read()


def python_packages() -> dict[str, bytes]:
    """Every Python file that the page needs, by its path in site-packages."""
    locked = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))["package"]
    found = {}
    for package in locked:
        if not (ending := PACKAGES.get(package["name"])):
            continue
        offered = [*package.get("wheels", []), package["sdist"]]
        file = next(file for file in offered if file["url"].endswith(ending))
        algorithm, _, digest = file["hash"].partition(":")
        data = fetch(file["url"], algorithm, bytes.fromhex(digest))
        if ending == ".tar.gz":  # PyYAML has no wheel for browsers, but its Python part is enough
            with tarfile.open(fileobj=data) as source:
                top = source.getnames()[0].split("/")[0]
                for name in source.getnames():
                    if name.startswith(f"{top}/lib/yaml/") and name.endswith(".py"):
                        found[name.removeprefix(f"{top}/lib/")] = member(source, name)
                found["yaml/LICENSE"] = member(source, f"{top}/LICENSE")
        else:
            with zipfile.ZipFile(data) as wheel:
                found |= {name: wheel.read(name) for name in wheel.namelist() if name[-1] != "/"}
    for name in RULES:
        found[f"sluice/{name}.py"] = (ROOT / "src/sluice" / f"{name}.py").read_bytes()
    found["judge.py"] = (HERE / "judge.py").read_bytes()
    return found


def build(target: Path) -> None:
    shutil.rmtree(target, ignore_errors=True)
    (target / "python").mkdir(parents=True)
    (target / "fonts").mkdir()
    for name in ("index.html", "style.css", "app.js", "worker.js", "attempts.json"):
        shutil.copy(HERE / name, target / name)
    with from_npm(*PYODIDE) as archive:
        for name in PYODIDE_FILES:
            (target / "python" / name).write_bytes(member(archive, f"package/{name}"))
    for name, source in FONTS.items():
        with from_npm(*source) as archive:
            font = member(archive, f"package/files/{name}-latin-wght-normal.woff2")
            (target / "fonts" / f"{name}.woff2").write_bytes(font)
            (target / "fonts" / f"{name}-LICENSE.txt").write_bytes(
                member(archive, "package/LICENSE")
            )
    with zipfile.ZipFile(target / "python/packages.zip", "w", zipfile.ZIP_DEFLATED) as packages:
        for name, data in sorted(python_packages().items()):
            packages.writestr(name, data)
    size = sum(file.stat().st_size for file in target.rglob("*") if file.is_file())
    print(f"{target}: {size / 1e6:.1f} MB")


if __name__ == "__main__":
    build(ROOT / "dist" / "site")
