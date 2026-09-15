"""Tests for the pure naming helpers. Run with: python tests/test_naming.py"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from naming import url_slug, dedupe_slugs, batch_zip_name, clean_page_title

failures = []


def check(label, actual, expected):
    if actual != expected:
        failures.append(f"{label}\n     expected: {expected!r}\n     actual:   {actual!r}")
    else:
        print(f"  ok  {label}")


# --- url_slug: basic path flattening ---
check("nested path",
      url_slug("https://www.cuimc.columbia.edu/research/labs/smith-lab"),
      "research-labs-smith-lab")

check("trailing slash is ignored",
      url_slug("https://www.cuimc.columbia.edu/research/labs/smith-lab/"),
      "research-labs-smith-lab")

check(".html suffix is stripped",
      url_slug("https://www.cuimc.columbia.edu/patient-care/cardiology.html"),
      "patient-care-cardiology")

check(".php suffix is stripped",
      url_slug("https://example.org/about/team.php"),
      "about-team")

check(".aspx suffix is stripped",
      url_slug("https://example.org/About/Team.aspx"),
      "about-team")

check("mixed case is lowered",
      url_slug("https://example.org/Research/Smith-Lab"),
      "research-smith-lab")

check("underscores and spaces normalize to dashes",
      url_slug("https://example.org/our_team/jane%20doe"),
      "our-team-jane-doe")

check("punctuation runs collapse to a single dash",
      url_slug("https://example.org/news/2024//big---story!!"),
      "news-2024-big-story")

# --- url_slug: homepage and edge cases ---
check("homepage falls back to the domain",
      url_slug("https://www.cuimc.columbia.edu/"),
      "cuimc-columbia-edu-home")

check("homepage with no trailing slash",
      url_slug("https://cuimc.columbia.edu"),
      "cuimc-columbia-edu-home")

check("empty string is still usable",
      url_slug(""),
      "page")

# --- url_slug: query strings disambiguate otherwise-identical paths ---
check("query string is appended",
      url_slug("https://example.org/search?q=cardio&page=2"),
      "search-q-cardio-page-2")

check("fragment is discarded",
      url_slug("https://example.org/research/labs#contact"),
      "research-labs")

# --- url_slug: truncation stays unique ---
long_a = "https://example.org/" + "/".join(["verylongsegment"] * 12) + "/alpha"
long_b = "https://example.org/" + "/".join(["verylongsegment"] * 12) + "/beta"
slug_a, slug_b = url_slug(long_a), url_slug(long_b)
check("long slug is truncated to <= 78 chars", len(slug_a) <= 78, True)
check("truncated slugs remain distinct", slug_a != slug_b, True)
check("truncation is deterministic", url_slug(long_a), slug_a)
check("truncated slug has no trailing dash", slug_a.endswith('-'), False)

# --- dedupe_slugs ---
check("distinct slugs are untouched",
      dedupe_slugs(["alpha", "beta", "gamma"]),
      ["alpha", "beta", "gamma"])

check("duplicates get numeric suffixes in order",
      dedupe_slugs(["alpha", "alpha", "beta", "alpha"]),
      ["alpha", "alpha-2", "beta", "alpha-3"])

check("suffix collision does not produce a duplicate",
      dedupe_slugs(["alpha", "alpha-2", "alpha"]),
      ["alpha", "alpha-2", "alpha-3"])

# --- batch_zip_name ---
check("zip name carries domain, stamp and count",
      batch_zip_name(["https://www.cuimc.columbia.edu/a", "https://www.cuimc.columbia.edu/b"],
                     stamp="20260915-1432"),
      "cuimc-columbia-edu_20260915-1432_2pages.zip")

check("single page is not pluralized",
      batch_zip_name(["https://example.org/a"], stamp="20260915-1432"),
      "example-org_20260915-1432_1page.zip")

check("mixed domains are labelled as a mixed batch",
      batch_zip_name(["https://example.org/a", "https://other.org/b"], stamp="20260915-1432"),
      "mixed_20260915-1432_2pages.zip")

check("empty batch still yields a valid name",
      batch_zip_name([], stamp="20260915-1432"),
      "extract_20260915-1432_0pages.zip")

# --- clean_page_title ---
check("pipe-separated site name is stripped",
      clean_page_title("Smith Lab | Columbia University Irving Medical Center"),
      "Smith Lab")

check("dash-separated site name is stripped",
      clean_page_title("Smith Lab - CUIMC"),
      "Smith Lab")

check("en-dash separated site name is stripped",
      clean_page_title("Smith Lab – CUIMC"),
      "Smith Lab")

check("title without a separator is left alone",
      clean_page_title("Smith Lab"),
      "Smith Lab")

check("hyphenated page name is preserved",
      clean_page_title("Smith-Lab"),
      "Smith-Lab")

check("only the last separator segment is dropped",
      clean_page_title("Labs | Smith Lab | CUIMC"),
      "Labs | Smith Lab")

check("whitespace is collapsed",
      clean_page_title("  Smith   Lab  \n "),
      "Smith Lab")

check("empty title is falsy, not an exception",
      clean_page_title(""),
      "")

check("a title that is only the site name survives",
      clean_page_title("| CUIMC"),
      "CUIMC")

print()
if failures:
    print(f"FAILED: {len(failures)} check(s)")
    for f in failures:
        print(f"  x  {f}")
    sys.exit(1)
print("All naming checks passed.")
