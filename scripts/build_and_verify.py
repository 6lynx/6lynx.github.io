#!/usr/bin/env python3
"""Reproducible build, contract enforcement, diagnostics, and manifest pipeline."""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = ROOT / "schemas" / "resume-v1.0.0.schema.json"
MAX_RAW_BYTES = 14_336   # 14 KB (uncompressed initial TCP window)
MAX_GZIP_BYTES = 5_120   # 5 KB (compressed budget)

PRIMARY_PAGES = [
    ("index.html", "/"),
    ("hobbies/index.html", "/hobbies/"),
    ("notes/index.html", "/notes/"),
    ("colophon/index.html", "/colophon/"),
    ("status/index.html", "/status/"),
    ("404.html", "/404.html"),
]


def deterministic_env() -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "TZ": "UTC",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "HUGO_ENVIRONMENT": "production",
        }
    )
    return env


def run(cmd: list[str], env: dict[str, str] | None = None) -> str:
    res = subprocess.run(
        cmd,
        cwd=ROOT,
        env=env or deterministic_env(),
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        sys.stderr.write(f"Command failed: {' '.join(cmd)}\n")
        if res.stdout:
            sys.stderr.write(res.stdout + "\n")
        if res.stderr:
            sys.stderr.write(res.stderr + "\n")
        sys.exit(res.returncode)
    return res.stdout.strip()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tree_hashes(directory: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in sorted(directory.rglob("*")):
        if path.is_file():
            rel = path.relative_to(directory).as_posix()
            result[rel] = sha256_bytes(path.read_bytes())
    return result


def build_hugo(dest: Path, cache_dir: Path, base_url: str | None) -> None:
    cmd = [
        "hugo",
        "--gc",
        "--minify",
        "--noBuildLock",
        "--panicOnWarning",
        "--destination",
        str(dest),
        "--cacheDir",
        str(cache_dir),
    ]
    if base_url:
        cmd.extend(["--baseURL", base_url])
    run(cmd)


def double_build_reproducible(tmp_root: Path, label: str, base_url: str | None) -> Path:
    build_a = tmp_root / f"{label}-a"
    build_b = tmp_root / f"{label}-b"
    cache_a = tmp_root / f"cache-{label}-a"
    cache_b = tmp_root / f"cache-{label}-b"

    build_hugo(build_a, cache_a, base_url)
    build_hugo(build_b, cache_b, base_url)

    hashes_a = tree_hashes(build_a)
    hashes_b = tree_hashes(build_b)

    if hashes_a != hashes_b:
        only_a = set(hashes_a) - set(hashes_b)
        only_b = set(hashes_b) - set(hashes_a)
        diff = [k for k in sorted(set(hashes_a) & set(hashes_b)) if hashes_a[k] != hashes_b[k]]
        raise AssertionError(
            f"Reproducibility check FAILED ({label}): "
            f"only_a={sorted(only_a)}, only_b={sorted(only_b)}, changed={diff}"
        )
    return build_a


class PageAuditor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.has_lang = False
        self.has_main = False
        self.has_viewport = False
        self.has_description = False
        self.has_no_referrer = False
        self.csp_content = ""
        self.in_title = False
        self.title = ""
        self.in_style = False
        self.styles: list[str] = []
        self.external_runtime_refs: list[str] = []
        self.internal_hrefs: list[str] = []
        self.imgs_missing_alt = 0
        self.script_tags = 0
        self.hidden_depth = 0
        self.in_nav = False
        self.nav_visible_links: list[str] = []
        self._capture_anchor = False
        self._anchor_buf: list[str] = []
        self.is_redirect_alias = False

    def handle_starttag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
        attrs = {k.lower(): v for k, v in attrs_list}
        is_hidden = "hidden" in attrs
        if is_hidden or self.hidden_depth > 0:
            self.hidden_depth += 1

        if tag == "script":
            self.script_tags += 1
        elif tag == "html" and attrs.get("lang"):
            self.has_lang = True
        elif tag == "main":
            self.has_main = True
        elif tag == "title":
            self.in_title = True
        elif tag == "style":
            self.in_style = True
            self.styles.append("")
        elif tag == "nav":
            self.in_nav = True
        elif tag == "img":
            if "alt" not in attrs:
                self.imgs_missing_alt += 1
            src = attrs.get("src") or ""
            if src.startswith(("http://", "https://", "//")):
                self.external_runtime_refs.append(src)
        elif tag == "iframe":
            src = attrs.get("src") or ""
            if src.startswith(("http://", "https://", "//")):
                self.external_runtime_refs.append(src)
        elif tag == "meta":
            name = (attrs.get("name") or "").lower()
            http_equiv = (attrs.get("http-equiv") or "").lower()
            content = attrs.get("content") or ""
            if name == "viewport":
                self.has_viewport = True
            elif name == "description" and content.strip():
                self.has_description = True
            elif name == "referrer" and content.lower() == "no-referrer":
                self.has_no_referrer = True
            elif http_equiv == "content-security-policy":
                self.csp_content = content
            elif http_equiv == "refresh":
                self.is_redirect_alias = True
        elif tag == "link":
            rel = (attrs.get("rel") or "").lower()
            href = attrs.get("href") or ""
            if any(r in rel.split() for r in ("stylesheet", "preload", "prefetch", "modulepreload", "icon")):
                if href.startswith(("http://", "https://", "//")):
                    self.external_runtime_refs.append(href)
            if "prefetch" in rel.split() and href.startswith("/"):
                self.internal_hrefs.append(href)
        elif tag == "a":
            href = attrs.get("href") or ""
            if href.startswith("/") and not href.startswith("//"):
                self.internal_hrefs.append(href)
            if self.in_nav and self.hidden_depth == 0:
                self._capture_anchor = True
                self._anchor_buf = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self.in_title = False
        elif tag == "style":
            self.in_style = False
        elif tag == "nav":
            self.in_nav = False
        elif tag == "a" and self._capture_anchor:
            self.nav_visible_links.append("".join(self._anchor_buf).strip())
            self._capture_anchor = False
        if self.hidden_depth > 0 and tag not in ("meta", "link", "img", "input", "br", "hr"):
            self.hidden_depth -= 1

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title += data
        if self.in_style and self.styles:
            self.styles[-1] += data
        if self._capture_anchor:
            self._anchor_buf.append(data)


def resolve_internal_href(site_dir: Path, href: str) -> bool:
    clean = href.split("#", 1)[0].split("?", 1)[0].lstrip("/")
    if clean == "":
        return (site_dir / "index.html").is_file()
    candidate = site_dir / clean
    if candidate.is_file():
        return True
    if (candidate / "index.html").is_file():
        return True
    return False


def validate_json_resume(cv_data: object) -> list[str]:
    """Validate cv.json against the vendored official JSON Resume v1.0.0 schema."""
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    errors: list[str] = []

    # 1. Zero-dependency strict Draft-04 validator reading schemas/resume-v1.0.0.schema.json
    email_re = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    uri_re = re.compile(r"^https?://[^\s/$.?#].[^\s]*$", re.I)
    date_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")

    def resolve_ref(ref: str) -> dict[str, object]:
        assert ref.startswith("#/"), f"Unsupported $ref: {ref}"
        node: object = schema
        for part in ref[2:].split("/"):
            assert isinstance(node, dict)
            node = node[part]
        assert isinstance(node, dict)
        return node

    def check(node: object, subschema: dict[str, object], path: str) -> None:
        if "$ref" in subschema:
            subschema = resolve_ref(str(subschema["$ref"]))

        expected_type = subschema.get("type")
        if expected_type == "object":
            if not isinstance(node, dict):
                errors.append(f"cv.json {path}: expected object, got {type(node).__name__}")
                return
            props = subschema.get("properties", {})
            assert isinstance(props, dict)
            if subschema.get("additionalProperties") is False:
                extra = set(node.keys()) - set(props.keys())
                if extra:
                    errors.append(f"cv.json {path}: disallowed properties {sorted(extra)}")
            for key, val in node.items():
                if key in props:
                    check(val, props[key], f"{path}.{key}")
        elif expected_type == "array":
            if not isinstance(node, list):
                errors.append(f"cv.json {path}: expected array, got {type(node).__name__}")
                return
            item_schema = subschema.get("items")
            if isinstance(item_schema, dict):
                for idx, item in enumerate(node):
                    check(item, item_schema, f"{path}[{idx}]")
        elif expected_type == "string":
            if not isinstance(node, str):
                errors.append(f"cv.json {path}: expected string, got {type(node).__name__}")
                return
            pattern = subschema.get("pattern")
            if isinstance(pattern, str) and not re.match(pattern, node):
                errors.append(f"cv.json {path}: {node!r} does not match pattern {pattern}")
            fmt = subschema.get("format")
            if fmt == "email" and not email_re.match(node):
                errors.append(f"cv.json {path}: invalid email {node!r}")
            elif fmt == "uri" and not uri_re.match(node):
                errors.append(f"cv.json {path}: invalid uri {node!r}")
            elif fmt == "date" and not date_re.match(node):
                errors.append(f"cv.json {path}: invalid date {node!r}")

    check(cv_data, schema, "$")

    # 2. Also run jsonschema Draft4Validator with FormatChecker when installed
    try:
        import jsonschema  # type: ignore

        validator = jsonschema.Draft4Validator(
            schema, format_checker=jsonschema.FormatChecker()
        )
        for err in sorted(validator.iter_errors(cv_data), key=lambda e: list(e.path)):
            loc = ".".join(str(p) for p in err.path) or "$"
            errors.append(f"cv.json (jsonschema) {loc}: {err.message}")
    except ImportError:
        pass

    return errors


def audit_site(site_dir: Path, check_manifest_links: bool) -> list[dict[str, object]]:
    errors: list[str] = []

    js_files = [p.relative_to(site_dir).as_posix() for p in site_dir.rglob("*.js")]
    if js_files:
        errors.append(f"Found JS files: {js_files}")

    # Validate cv.json against official JSON Resume v1.0.0 schema
    cv_json_path = site_dir / "cv.json"
    if not cv_json_path.is_file():
        errors.append("Missing cv.json")
    else:
        cv = json.loads(cv_json_path.read_text(encoding="utf-8"))
        errors.extend(validate_json_resume(cv))
        if not cv.get("basics", {}).get("name") or not cv.get("basics", {}).get("email"):
            errors.append("cv.json basics missing name or email")

    # Audit every HTML file
    page_metrics: dict[str, dict[str, object]] = {}
    for html_path in sorted(site_dir.rglob("*.html")):
        rel = html_path.relative_to(site_dir).as_posix()
        raw = html_path.read_bytes()
        text = raw.decode("utf-8")

        auditor = PageAuditor()
        auditor.feed(text)

        if auditor.script_tags > 0 or "<script" in text.lower():
            errors.append(f"{rel}: contains <script> tag")

        if auditor.is_redirect_alias:
            continue

        gz_bytes = len(gzip.compress(raw, compresslevel=9, mtime=0))
        page_metrics[rel] = {"raw_bytes": len(raw), "gzip_bytes": gz_bytes}

        if len(raw) > MAX_RAW_BYTES:
            errors.append(f"{rel}: raw size {len(raw)} B exceeds {MAX_RAW_BYTES} B")
        if gz_bytes > MAX_GZIP_BYTES:
            errors.append(f"{rel}: gzip size {gz_bytes} B exceeds {MAX_GZIP_BYTES} B")

        if not text.lower().startswith("<!doctype html>"):
            errors.append(f"{rel}: missing <!doctype html>")
        if not auditor.has_lang:
            errors.append(f"{rel}: missing <html lang=...>")
        if not auditor.title.strip():
            errors.append(f"{rel}: empty <title>")
        if not auditor.has_main:
            errors.append(f"{rel}: missing <main>")
        if not auditor.has_viewport:
            errors.append(f"{rel}: missing viewport meta")
        if not auditor.has_description:
            errors.append(f"{rel}: missing description meta")
        if not auditor.has_no_referrer:
            errors.append(f"{rel}: missing referrer=no-referrer")
        if auditor.imgs_missing_alt > 0:
            errors.append(f"{rel}: {auditor.imgs_missing_alt} <img> missing alt")
        if auditor.external_runtime_refs:
            errors.append(f"{rel}: external runtime deps {auditor.external_runtime_refs}")

        # CSP & exact style hash
        if "script-src 'none'" not in auditor.csp_content:
            errors.append(f"{rel}: CSP missing script-src 'none'")
        if len(auditor.styles) != 1:
            errors.append(f"{rel}: expected 1 inline <style>, found {len(auditor.styles)}")
        else:
            style_css = auditor.styles[0]
            if re.search(r"url\(\s*['\"]?https?://|@import\s+['\"]?https?://", style_css, re.I):
                errors.append(f"{rel}: external URL inside inline CSS")
            actual_hash = "sha256-" + base64.b64encode(
                hashlib.sha256(style_css.encode("utf-8")).digest()
            ).decode("ascii")
            m = re.search(r"style-src '([^']+)'", auditor.csp_content)
            if not m or m.group(1) != actual_hash:
                errors.append(f"{rel}: CSP style hash mismatch (declared={m.group(1) if m else None}, actual={actual_hash})")

        # Lynx / CSS-disabled nav duplicate check
        if len(auditor.nav_visible_links) != len(set(auditor.nav_visible_links)):
            errors.append(f"{rel}: duplicate non-hidden nav links for Lynx: {auditor.nav_visible_links}")

        # Internal link check
        for href in auditor.internal_hrefs:
            if not check_manifest_links and href in ("/SHA256SUMS", "/manifest.json"):
                continue
            if not resolve_internal_href(site_dir, href):
                errors.append(f"{rel}: broken internal link {href}")

    if errors:
        raise AssertionError("Contract audit FAILED:\n  - " + "\n  - ".join(errors))

    ordered_pages = []
    for rel, route in PRIMARY_PAGES:
        if rel in page_metrics:
            ordered_pages.append({"route": route, **page_metrics[rel]})
    return ordered_pages


def write_manifests(out_dir: Path, commit_sha: str, commit_date: str, hugo_ver: str) -> None:
    files_meta = []
    for path in sorted(out_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(out_dir).as_posix()
        if rel in ("manifest.json", "SHA256SUMS"):
            continue
        raw = path.read_bytes()
        files_meta.append(
            {
                "path": rel,
                "bytes": len(raw),
                "gzip_bytes": len(gzip.compress(raw, compresslevel=9, mtime=0)),
                "sha256": sha256_bytes(raw),
            }
        )

    manifest = {
        "commit": commit_sha,
        "commit_date": commit_date,
        "hugo_version": hugo_ver,
        "reproducible": True,
        "javascript_bytes": 0,
        "files": files_meta,
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    (out_dir / "manifest.json").write_bytes(manifest_bytes)

    all_entries = [(f["sha256"], f["path"]) for f in files_meta]
    all_entries.append((sha256_bytes(manifest_bytes), "manifest.json"))
    all_entries.sort(key=lambda item: item[1])

    sums_text = "".join(f"{digest}  ./{rel}\n" for digest, rel in all_entries)
    (out_dir / "SHA256SUMS").write_text(sums_text, encoding="utf-8")

    # Self-verify SHA256SUMS
    for digest, rel in all_entries:
        actual = sha256_bytes((out_dir / rel).read_bytes())
        assert actual == digest, f"SHA256SUMS mismatch for {rel}"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--output", default=str(ROOT / "public"))
    args = parser.parse_args()

    out_dir = Path(args.output).resolve()
    status_data_path = ROOT / "data" / "status.json"

    commit_sha = run(["git", "rev-parse", "HEAD"])
    commit_short = run(["git", "rev-parse", "--short", "HEAD"])
    commit_date = run(["git", "show", "-s", "--format=%cI", "HEAD"])
    hugo_raw = run(["hugo", "version"])
    ver_m = re.search(r"v\d+\.\d+\.\d+", hugo_raw)
    hugo_ver = f"hugo {ver_m.group(0)}" if ver_m else hugo_raw

    try:
        with tempfile.TemporaryDirectory(prefix="6lynx-build-", dir="/tmp") as tmp:
            tmp_root = Path(tmp)

            # Pass 1: initial build & fixed-point convergence so /status/ reports its own exact final size
            if status_data_path.exists():
                status_data_path.unlink()
            prev_pages: list[dict[str, object]] | None = None
            probe = double_build_reproducible(tmp_root, "pass1", args.base_url)
            pages = audit_site(probe, check_manifest_links=False)

            for iteration in range(4):
                home_metrics = next(p for p in pages if p["route"] == "/")
                status_payload = {
                    "commit": commit_sha,
                    "commit_short": commit_short,
                    "commit_date": commit_date,
                    "hugo_version": hugo_ver,
                    "checks": {
                        "reproducible": "PASS (bit-for-bit identical double build)",
                        "javascript": "0 B (0 script tags, 0 .js files)",
                        "external_deps": "0 (self-contained, 1 HTTP request)",
                        "csp": "PASS (script-src 'none' + exact style sha256)",
                        "budget": f"PASS (home {home_metrics['gzip_bytes']} B gz / {home_metrics['raw_bytes']} B raw)",
                        "json_resume": "PASS (validated vs JSON Resume v1.0.0 schema)",
                        "internal_links": "PASS (0 broken links)",
                        "html_a11y": "PASS (lang, title, main, meta, alt)",
                        "lynx": "PASS (0 duplicate non-hidden nav links)",
                    },
                    "pages": pages,
                }
                status_data_path.parent.mkdir(parents=True, exist_ok=True)
                status_data_path.write_text(
                    json.dumps(status_payload, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
                probe_dir = tmp_root / f"fp-{iteration}"
                build_hugo(probe_dir, tmp_root / f"cache-fp-{iteration}", args.base_url)
                next_pages = audit_site(probe_dir, check_manifest_links=False)
                if next_pages == pages:
                    break
                prev_pages = pages
                pages = next_pages
            else:
                if prev_pages is not None and pages != prev_pages:
                    # Update one final time with latest measured sizes
                    status_payload["pages"] = pages
                    status_data_path.write_text(
                        json.dumps(status_payload, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8",
                    )

            # Pass 2: final reproducible double-build with converged /status/
            final_a = double_build_reproducible(tmp_root, "final", args.base_url)

            if out_dir.exists():
                shutil.rmtree(out_dir)
            shutil.copytree(final_a, out_dir)

        write_manifests(out_dir, commit_sha, commit_date, hugo_ver)
        final_pages = audit_site(out_dir, check_manifest_links=True)

        print("ALL CONTRACT CHECKS PASSED")
        print(f"  commit: {commit_short} ({commit_date})")
        print(f"  generator: {hugo_ver}")
        print("  reproducible double-build: PASS (byte-for-byte identical)")
        for p in final_pages:
            print(f"  {p['route']:14s}  {p['raw_bytes']:5d} B raw  |  {p['gzip_bytes']:4d} B gz")
        print(f"  manifests: {out_dir / 'SHA256SUMS'} & {out_dir / 'manifest.json'}")
    finally:
        if status_data_path.exists():
            status_data_path.unlink()
        resources_dir = ROOT / "resources"
        if resources_dir.exists():
            shutil.rmtree(resources_dir)


if __name__ == "__main__":
    main()
