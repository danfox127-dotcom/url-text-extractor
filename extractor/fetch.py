"""HTTP fetching: one shared session, per-domain politeness, size caps, and
guards that stop a public deployment being used to reach private networks."""
import ipaddress
import os
import socket
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/119.0.0.0 Safari/537.36 CUIMC-Web-Extractor'
)

MAX_PAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGE_BYTES = int(os.environ.get('MAX_IMAGE_MB', '25')) * 1024 * 1024
# Longest we will honour a server's Retry-After before giving up on a URL.
MAX_RETRY_AFTER = 30
RATE_LIMIT_RETRIES = 2


class FetchError(Exception):
    pass


def allowed_domains():
    """Optional allow-list from ALLOWED_DOMAINS, e.g. 'columbia.edu,nyp.org'."""
    raw = os.environ.get('ALLOWED_DOMAINS', '')
    return [d.strip().lower().lstrip('.') for d in raw.split(',') if d.strip()]


def check_url_allowed(url, domains=None, resolve=True):
    """Raise FetchError unless url is http(s), on an allowed domain, and does
    not resolve to a private, loopback or link-local address."""
    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https'):
        raise FetchError(f"unsupported scheme: {parsed.scheme or 'none'}")
    host = (parsed.hostname or '').lower()
    if not host:
        raise FetchError('URL has no host')

    domains = allowed_domains() if domains is None else domains
    if domains and not any(host == d or host.endswith('.' + d) for d in domains):
        raise FetchError(f"{host} is not in the allowed domains ({', '.join(domains)})")

    if not resolve:
        return
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as e:
        raise FetchError(f"cannot resolve {host}: {e}") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise FetchError(f"{host} resolves to a non-public address")


@dataclass
class PageResponse:
    url: str
    final_url: str
    status: int
    content_type: str
    text: str


def _retry_after_seconds(resp, attempt):
    value = resp.headers.get('Retry-After', '')
    try:
        secs = float(value)
    except ValueError:
        secs = 5 * (attempt + 1)
    return max(0.0, min(secs, MAX_RETRY_AFTER))


class Fetcher:
    """Wraps a requests session. One instance is shared by a whole run.

    per_domain limits how many requests hit the same host at once; a crawl
    export is usually one site, so this is the effective concurrency.
    """

    def __init__(self, per_domain=3, session=None, check_urls=True):
        self.session = session or self._make_session()
        self.per_domain = max(1, int(per_domain))
        self.check_urls = check_urls
        self._sems = defaultdict(lambda: threading.Semaphore(self.per_domain))
        self._sems_lock = threading.Lock()

    @staticmethod
    def _make_session():
        s = requests.Session()
        # 429 is handled by hand (see _get) so a long Retry-After cannot stall
        # a worker thread for an hour.
        retry = Retry(total=3, backoff_factor=0.5,
                      status_forcelist=(500, 502, 503, 504),
                      allowed_methods=frozenset(['GET', 'HEAD']))
        adapter = HTTPAdapter(max_retries=retry, pool_maxsize=20)
        s.mount('https://', adapter)
        s.mount('http://', adapter)
        s.headers.update({'User-Agent': USER_AGENT})
        return s

    def _sem(self, url):
        host = urlparse(url).netloc.lower()
        with self._sems_lock:
            return self._sems[host]

    def _get(self, url, timeout, max_bytes):
        """GET with per-domain limiting, 429 handling and a size cap.
        Returns (response, body_bytes)."""
        if self.check_urls:
            check_url_allowed(url)
        for attempt in range(RATE_LIMIT_RETRIES + 1):
            with self._sem(url):
                resp = self.session.get(url, timeout=timeout, stream=True)
                try:
                    if resp.status_code == 429:
                        wait = _retry_after_seconds(resp, attempt)
                    else:
                        resp.raise_for_status()
                        declared = resp.headers.get('Content-Length')
                        if declared and declared.isdigit() and int(declared) > max_bytes:
                            raise FetchError(f"too large ({int(declared) // 1024} KB)")
                        body = bytearray()
                        for chunk in resp.iter_content(64 * 1024):
                            body.extend(chunk)
                            if len(body) > max_bytes:
                                raise FetchError(f"too large (over {max_bytes // 1024} KB)")
                        return resp, bytes(body)
                finally:
                    resp.close()
            if attempt < RATE_LIMIT_RETRIES:
                time.sleep(wait)
        raise FetchError('rate limited (HTTP 429) — try fewer requests per site')

    def get_page(self, url):
        resp, body = self._get(url, timeout=(5, 20), max_bytes=MAX_PAGE_BYTES)
        if self.check_urls and resp.url != url:
            check_url_allowed(resp.url)
        ctype = resp.headers.get('Content-Type', '')
        if ctype and 'html' not in ctype.lower():
            raise FetchError(f"not an HTML page ({ctype.split(';')[0]})")
        encoding = resp.encoding
        if not encoding or encoding.lower() == 'iso-8859-1':
            # requests defaults text/* to latin-1 when no charset is sent;
            # sniffing the body is almost always more accurate.
            encoding = resp.apparent_encoding or 'utf-8'
        text = body.decode(encoding, errors='replace')
        return PageResponse(url=url, final_url=resp.url, status=resp.status_code,
                            content_type=ctype, text=text)

    def get_image(self, url):
        resp, body = self._get(url, timeout=(5, 20), max_bytes=MAX_IMAGE_BYTES)
        return body, resp.headers.get('Content-Type', '')

    def get_text(self, url):
        """Fetch any text document (used for sitemaps)."""
        resp, body = self._get(url, timeout=(5, 20), max_bytes=MAX_PAGE_BYTES)
        return body.decode(resp.encoding or 'utf-8', errors='replace')
