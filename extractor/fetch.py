"""HTTP fetching: one shared session, per-domain politeness, size caps, and
guards that stop a public deployment being used to reach private networks."""
import ipaddress
import os
import re
import socket
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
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
MAX_REDIRECTS = 5


class FetchError(Exception):
    pass


def allowed_domains():
    """Optional allow-list from ALLOWED_DOMAINS, e.g. 'columbia.edu,nyp.org'."""
    raw = os.environ.get('ALLOWED_DOMAINS', '')
    return [d.strip().lower().lstrip('.') for d in raw.split(',') if d.strip()]


def _is_public_ip(value):
    ip = ipaddress.ip_address(value)
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified)


def _assert_public_socket(sock):
    try:
        peer = sock.getpeername()[0]
    except OSError:
        return
    if not _is_public_ip(peer):
        sock.close()
        raise FetchError('connected to a non-public address')


class _GuardedHTTPConnection(HTTPConnection):
    # Checked right after the TCP connect, before TLS or any request bytes,
    # so DNS rebinding between check_url_allowed and the connect cannot land
    # a request on an internal host.
    def _new_conn(self):
        sock = super()._new_conn()
        _assert_public_socket(sock)
        return sock


class _GuardedHTTPSConnection(HTTPSConnection):
    def _new_conn(self):
        sock = super()._new_conn()
        _assert_public_socket(sock)
        return sock


class _GuardedHTTPPool(HTTPConnectionPool):
    ConnectionCls = _GuardedHTTPConnection


class _GuardedHTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _GuardedHTTPSConnection


class _GuardedAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {'http': _GuardedHTTPPool,
                                                   'https': _GuardedHTTPSPool}


def decode_body(body, resp):
    """Decode with the declared charset; without one, try UTF-8 then cp1252.
    (requests' apparent_encoding cannot run on an already-streamed body.)"""
    declared = resp.encoding if 'charset' in resp.headers.get('Content-Type', '').lower() else None
    if declared:
        try:
            return body.decode(declared, errors='replace')
        except LookupError:
            pass
    meta = re.search(rb'<meta[^>]+charset=["\']?([\w-]+)', body[:4096], re.I)
    if meta:
        try:
            return body.decode(meta.group(1).decode('ascii'), errors='replace')
        except LookupError:
            pass
    try:
        return body.decode('utf-8')
    except UnicodeDecodeError:
        return body.decode('cp1252', errors='replace')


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
        if not _is_public_ip(info[4][0]):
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
        self.session = session or self._make_session(guarded=check_urls)
        self.per_domain = max(1, int(per_domain))
        self.check_urls = check_urls
        self._sems = defaultdict(lambda: threading.Semaphore(self.per_domain))
        self._sems_lock = threading.Lock()

    @staticmethod
    def _make_session(guarded=True):
        s = requests.Session()
        # 429 is handled by hand (see _get) so a long Retry-After cannot stall
        # a worker thread for an hour.
        retry = Retry(total=3, backoff_factor=0.5,
                      status_forcelist=(500, 502, 503, 504),
                      allowed_methods=frozenset(['GET', 'HEAD']))
        adapter_cls = _GuardedAdapter if guarded else HTTPAdapter
        adapter = adapter_cls(max_retries=retry, pool_maxsize=20)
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
        for attempt in range(RATE_LIMIT_RETRIES + 1):
            with self._sem(url):
                resp = self._open(url, timeout)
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

    def _open(self, url, timeout):
        """GET following redirects by hand, so every hop passes the URL guard
        (requests would otherwise follow a public URL into a private one)."""
        for _hop in range(MAX_REDIRECTS + 1):
            if self.check_urls:
                check_url_allowed(url)
            try:
                resp = self.session.get(url, timeout=timeout, stream=True, allow_redirects=False)
            except requests.exceptions.ConnectionError as e:
                # The connect-time guard surfaces wrapped in urllib3/requests errors.
                if 'non-public address' in str(e):
                    raise FetchError('connected to a non-public address') from e
                raise
            if not resp.is_redirect:
                return resp
            url = urljoin(resp.url or url, resp.headers['Location'])
            resp.close()
        raise FetchError(f"more than {MAX_REDIRECTS} redirects")

    def get_page(self, url):
        resp, body = self._get(url, timeout=(5, 20), max_bytes=MAX_PAGE_BYTES)
        ctype = resp.headers.get('Content-Type', '')
        if ctype and 'html' not in ctype.lower():
            raise FetchError(f"not an HTML page ({ctype.split(';')[0]})")
        return PageResponse(url=url, final_url=resp.url, status=resp.status_code,
                            content_type=ctype, text=decode_body(body, resp))

    def get_image(self, url):
        resp, body = self._get(url, timeout=(5, 20), max_bytes=MAX_IMAGE_BYTES)
        return body, resp.headers.get('Content-Type', '')

    def get_text(self, url):
        """Fetch any text document (used for sitemaps)."""
        resp, body = self._get(url, timeout=(5, 20), max_bytes=MAX_PAGE_BYTES)
        return decode_body(body, resp)
