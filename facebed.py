import argparse
import base64
import ctypes
import gzip
import hashlib
import json
import logging
import os
import queue
import re
import sys
import threading
import time
import traceback
from collections import Counter, OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from contextlib import contextmanager
from functools import wraps
from html import escape, unescape
from pathlib import Path
from typing import Self, Callable
from urllib.parse import quote as _quote_
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlparse

import crawleruseragents
from curl_cffi.curl import CURL_WRITEFUNC_ERROR
from curl_cffi.requests import Session as CffiSession
from curl_cffi.requests import Response as CffiResponse
from curl_cffi.requests import RequestsError
import yaml
from bottle import Bottle, request, response, static_file
from lxml import etree
from discord_webhook import DiscordWebhook, DiscordEmbed
from yattag import indent


DEFAULT_FACEBOOK_USER_AGENT = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36'
SHARE_HEAD_USER_AGENT = 'python-requests/2.32.3'
SHARE_BODY_USER_AGENT = 'Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)'
WWWFB = 'https://www.facebook.com'


class FacebedException(Exception):
    reason_code = 'facebed_error'


class NoDataException(FacebedException):
    def __init__(self, message: str, reason_code: str = 'no_data', upstream_response: CffiResponse | None = None):
        super().__init__(message)
        self.reason_code = reason_code
        self.upstream_response = upstream_response


class UnsupportedRouteException(FacebedException):
    def __init__(self, message: str, reason_code: str = 'unsupported_route'):
        super().__init__(message)
        self.reason_code = reason_code


class ParseException(FacebedException):
    reason_code = 'parser_error'

    def __init__(self, message: str, html: str = '', url: str = ''):
        super().__init__(message)
        self.html = html
        self.url = url


class UpstreamException(FacebedException):
    def __init__(self, message: str, upstream_response: CffiResponse | None = None):
        super().__init__(message)
        self.upstream_response = upstream_response
        self.status_code = getattr(upstream_response, 'status_code', None)
        self.reason_code = f'upstream_http_{self.status_code}' if self.status_code else 'upstream_transport_error'


class CFFI:
    impersonate: str = 'chrome146'
    timeout: tuple[float, float] = (3.0, 5.0)
    retry_within: float = 3.0
    retry_statuses: frozenset = frozenset({429, 500, 502, 503, 504})
    max_attempts: int = 2
    max_redirects: int = 10
    budget: float = 8.5
    post_block_marks: tuple[bytes, ...] = (b'CometSinglePostDialogContentQueryRelayPreloader', b'i18n_reaction_count')

    def __init__(self) -> None:
        self._local = threading.local()

    @contextmanager
    def request_scope(self, whole_page: bool = False):
        if getattr(self._local, 'session', None) is not None:
            yield
            return

        headers = {k: v for k, v in JsonParser.get_headers().items() if not k.startswith('sec-ch-')}
        headers['user-agent'] = DEFAULT_FACEBOOK_USER_AGENT
        self._local.session = CffiSession(impersonate=self.impersonate, default_headers=False,
                                          headers=headers, discard_cookies=True)
        self._local.cache = {}
        self._local.failures = {}
        self._local.last_response = None
        self._local.deadline = time.monotonic() + self.budget
        self._local.want_login_page = False
        self._local.whole_page = whole_page
        try:
            yield
        finally:
            session, self._local.session = self._local.session, None
            session.close()
            self._local.cache = self._local.failures = self._local.last_response = None

    @property
    def last_response(self) -> CffiResponse | None:
        return getattr(self._local, 'last_response', None)

    def prime(self, url: str, http_response: CffiResponse) -> None:
        if getattr(self._local, 'session', None) is not None:
            self._local.cache[url] = http_response

    def get(self, url: str, user_agent: str | None = None, bypass_cache: bool = False) -> CffiResponse:
        with self.request_scope():
            key = (url, user_agent) if user_agent else url
            cached = None if bypass_cache else self._local.cache.get(key)
            if cached is None:
                if key in self._local.failures and not bypass_cache:
                    raise self._local.failures[key]
                try:
                    cached = self._local.cache[key] = self._request('GET', url, user_agent)
                except UpstreamException as e:
                    self._local.failures[key] = e
                    raise
            self._local.last_response = cached
            return cached

    def parse(self, parser: Callable[[str], 'ParsedPost'], target: str) -> 'ParsedPost':
        try:
            post = parser(target)
            if post.author_name or not getattr(self.last_response, 'cut', False):
                return post
        except FALLBACK_ERRORS:
            if not getattr(self.last_response, 'cut', False):
                raise
        self._local.whole_page = True
        self._local.cache.clear()
        return parser(target)

    def login_page(self, url: str) -> bytes:
        with self.request_scope():
            self._local.want_login_page = True
            return self._request('GET', url, None).content

    def head(self, url: str, user_agent: str | None = None) -> CffiResponse:
        with self.request_scope():
            return self._request('HEAD', url, user_agent)

    def _request(self, method: str, url: str, user_agent: str | None) -> CffiResponse:
        headers = {'User-Agent': user_agent} if user_agent else None
        started = time.monotonic()
        for attempt in range(1, self.max_attempts + 1):
            try:
                result = self._follow(method, url, headers)
            except RequestsError as e:
                logging.warning(f'{method} failed ({attempt}/{self.max_attempts}) {url}: {e}')
                if attempt == self.max_attempts or time.monotonic() - started >= self.retry_within:
                    raise UpstreamException(f'cannot fetch {url}: {e}') from e
            else:
                if method == 'GET' or result.status_code not in self.retry_statuses or attempt == self.max_attempts:
                    return result
            time.sleep(0.25)

    def _send(self, method: str, url: str, **kwargs) -> CffiResponse:
        if method != 'GET' or self._local.whole_page:
            return self._local.session.request(method, url, **kwargs)
        body = bytearray()
        scanned = 0
        cut = False

        def receive(chunk: bytes) -> int:
            nonlocal scanned, cut
            body.extend(chunk)
            while (end := body.find(b'</script>', scanned)) >= 0:
                start, scanned = scanned, end + len(b'</script>')
                if all(body.find(mark, start, end) >= 0 for mark in self.post_block_marks):
                    del body[scanned:]
                    cut = True
                    return CURL_WRITEFUNC_ERROR
            return len(chunk)

        try:
            result = self._local.session.request(method, url, content_callback=receive, **kwargs)
        except RequestsError as e:
            if not cut:
                raise
            result = e.response
        result.content, result.cut = bytes(body), cut
        return result

    def _follow(self, method: str, url: str, headers: dict | None) -> CffiResponse:
        session = self._local.session
        history = []
        visited = {url}
        current = url
        browser_id = ''
        while True:
            session.cookies.clear()
            kwargs = {'headers': headers} if headers else {}
            if browser_id:
                kwargs['cookies'] = {'datr': browser_id}
            left = self._local.deadline - time.monotonic()
            if left < 0.3:
                raise UpstreamException(f'out of time for {current}')
            connect = min(self.timeout[0], left)
            timeout = (connect, min(self.timeout[1], left - connect))
            result = self._send(method, current, allow_redirects=False, timeout=timeout, **kwargs)
            session.cookies.clear()
            location = result.headers.get('Location')
            if not location or result.status_code not in {301, 302, 303, 307, 308}:
                result.history = history
                if history:
                    logging.info(f'{method} {url} -> {result.url} {result.status_code}')
                return result
            history.append(result)
            current = urljoin(str(result.url), location)
            if not headers and not browser_id and not self._local.want_login_page and Utils.is_auth_path(current):
                browser_id = result.cookies.get('datr') or ''
                if browser_id:
                    history, visited, current = [], {url}, url
                    continue
            if Utils.is_auth_path(current) and not self._local.want_login_page:
                result.url, result.history = current, history
                return result
            if not Utils.is_facebook_url(current) or current in visited or len(history) > self.max_redirects:
                raise UpstreamException(f'unsafe redirect for {url}', result)
            visited.add(current)


BASE_DIR = Path(__file__).resolve().parent
ASSETS_DIR = BASE_DIR / 'assets'

CONFIG_STR = '''
host: 0.0.0.0
port: 9812
timezone: 7
banned_users: []
notifier_webhook: ''
'''.strip()

config: dict = {}
default_config: dict = yaml.safe_load(CONFIG_STR)
app: Bottle = Bottle()
cffi = CFFI()
_share_pool = ThreadPoolExecutor(max_workers=4)


class ServiceMetrics:
    window_secs: int = 900
    min_samples: int = 20
    degraded_below: float = 0.5

    def __init__(self) -> None:
        self._started_at = time.monotonic()
        self._requests = 0
        self._errors = 0
        self._cache_hits = 0
        self._reports_dropped = 0
        self._failures: Counter = Counter()
        self._recent: deque = deque(maxlen=10_000)
        self._lock = threading.Lock()

    def record(self, reason: str = '', seconds: float = 0.0, cached: bool = False) -> None:
        with self._lock:
            self._requests += 1
            self._cache_hits += cached
            if reason:
                self._errors += 1
                self._failures[reason] += 1
            self._recent.append((time.monotonic(), reason, seconds))

    def report_dropped(self) -> None:
        with self._lock:
            self._reports_dropped += 1

    def snapshot(self) -> dict:
        with self._lock:
            now = time.monotonic()
            while self._recent and now - self._recent[0][0] > self.window_secs:
                self._recent.popleft()
            total = len(self._recent)
            failed = Counter(reason for _, reason, _ in self._recent if reason)
            times = sorted(seconds for _, _, seconds in self._recent)
            success = round(1 - sum(failed.values()) / total, 3) if total else None
            return {
                'status': 'degraded' if total >= self.min_samples and success < self.degraded_below else 'ok',
                'uptime_secs': int(now - self._started_at),
                'requests': self._requests,
                'errors': self._errors,
                'cache_hits': self._cache_hits,
                'failures': dict(self._failures.most_common()),
                'recent': {
                    'window_secs': self.window_secs,
                    'requests': total,
                    'success_rate': success,
                    'failures': dict(failed.most_common()),
                    'median_ms': round(times[total // 2] * 1000) if total else None,
                    'p95_ms': round(times[min(total - 1, int(total * 0.95))] * 1000) if total else None,
                },
                'reports_dropped': self._reports_dropped,
            }


service_metrics = ServiceMetrics()


def _readable_log_url(url: str) -> str:
    def decode(match):
        try:
            decoded = unquote(match[0], errors='strict')
        except UnicodeDecodeError:
            return match[0]
        return decoded if decoded.isprintable() else match[0]

    return re.sub(r'(?:%[0-9a-fA-F]{2})+', decode, url)


class ConsoleFormatter(logging.Formatter):
    def format(self, record):
        formatted = re.sub(r'https?://\S+', lambda m: _readable_log_url(m[0]), super().format(record), flags=re.IGNORECASE)
        return re.sub(r'https://(?:www\.)?(?:facebook|facebed)\.com(?![\w.@:-])/*', '/', formatted, flags=re.IGNORECASE)


_console_handler = logging.StreamHandler()
_console_handler.setFormatter(ConsoleFormatter('[%(levelname)s] [%(asctime)s] %(message)s', datefmt='%Y-%m-%d %H:%M:%S'))
logging.basicConfig(level=logging.INFO, handlers=[_console_handler])


def quote(s: str) -> str:
    return "".join([
        _quote_(char) if char in r"<>\"'#%{}[]|\\^~`" else char
        for char in s
    ])

def get_credit() -> str:
    return 'facebed by pi.kt'


FACEBOOK_REACTION_EMOJIS = {
    '1635855486666999': '👍',
    '1678524932434102': '❤️',
    '613557422527858': '🤗',
    '115940658764963': '😂',
    '478547315650144': '😮',
    '908563459236466': '😢',
    '444813342392137': '😡',
}
FACEBOOK_REACTION_NAME_IDS = dict(zip(
    ('like', 'love', 'care', 'haha', 'wow', 'sad', 'angry'), FACEBOOK_REACTION_EMOJIS
))


class Utils:
    @staticmethod
    def is_facebook_host(url: str) -> bool:
        hostname = (urlparse(url).hostname or '').lower()
        return hostname == 'facebook.com' or hostname.endswith('.facebook.com')

    @staticmethod
    def is_facebook_url(url: str) -> bool:
        parsed = urlparse(str(url))
        return (parsed.scheme == 'https' and parsed.username is None and parsed.password is None
                and Utils.is_facebook_host(str(url)))

    @staticmethod
    def is_safe_media_url(url: str) -> bool:
        parsed = urlparse(str(url))
        return bool(parsed.scheme == 'https' and parsed.hostname
                    and parsed.username is None and parsed.password is None)

    @staticmethod
    def to_path(url_or_path: str) -> str:
        value = str(url_or_path)
        if re.match(r'^(?:www\.|web\.|m\.|mbasic\.)?facebook\.com/', value, re.IGNORECASE):
            value = f'https://{value}'
        parsed = urlparse(value)
        if not parsed.netloc:
            return value.lstrip('/')
        if not Utils.is_facebook_host(value):
            return value
        return parsed.path.lstrip('/') + (f'?{parsed.query}' if parsed.query else '')

    @staticmethod
    def path_segments(url_or_path: str) -> list[str]:
        return [part for part in urlparse('/' + Utils.to_path(url_or_path).lstrip('/')).path.split('/') if part]

    @staticmethod
    def is_auth_path(url_or_path: str) -> bool:
        parts = Utils.path_segments(url_or_path)
        return bool(parts) and parts[0].lower().removesuffix('.php') in {'login', 'checkpoint', 'recover'}

    @staticmethod
    def is_share_path(url_or_path: str) -> bool:
        parts = Utils.path_segments(url_or_path)
        return bool(parts) and parts[0].lower() == 'share'

    @staticmethod
    def share_target(url: str) -> str:
        if urlparse(url).netloc and not Utils.is_facebook_url(url):
            return ''
        path = Utils.to_path(url)
        parts = [part.lower() for part in Utils.path_segments(path)]
        if not parts or parts[0] == 'share' or Utils.is_auth_path(path):
            return ''
        if parts[0] == 'groups' and (len(parts) <= 2 or parts[-1] == 'about'):
            return path if 'multi_permalinks=' in path else ''
        post_like = {'posts', 'permalink', 'reel', 'watch', 'videos', 'v', 'photos',
                     'story.php', 'permalink.php', 'photo.php', 'photo'}
        return path if post_like.intersection(parts) else ''

    @staticmethod
    def resolve_share_link(path: str) -> str:
        url = f'{WWWFB}/{path}'
        logging.info(f'resolving share link {url}')
        video_only = [part.lower() for part in Utils.path_segments(path)][:2] == ['share', 'v']

        def resolved(target: str, page: CffiResponse | None = None) -> str:
            target = normalize_request_path(target)
            if page is not None:
                cffi.prime(JsonParser.ensure_full_url(target), page)
            logging.info(f'resolved to {WWWFB}/{target}')
            return target

        try:
            head = cffi.head(url, SHARE_HEAD_USER_AGENT)
            target = Utils.share_target(str(head.url))
            if head.status_code < 400 and target:
                if not video_only or {'watch', 'reel', 'videos', 'posts', 'permalink', 'groups'}.intersection(Utils.path_segments(target)):
                    return resolved(target)
        except UpstreamException as e:
            logging.warning(f'share head failed: {e}')

        for user_agent in (SHARE_BODY_USER_AGENT, None):
            page = cffi.get(url, user_agent)
            if page.status_code in cffi.retry_statuses:
                page = cffi.get(url, user_agent, bypass_cache=True)
            html_parser = HtmlDoc(page.text)
            has_data = JsonParser.has_post_data(html_parser)

            if has_data:
                cffi.prime(url, page)
            declared = [html_parser.canonical, html_parser.metas.get('og:url', '')]
            for candidate in [*declared, str(page.url)]:
                target = Utils.share_target(JsonParser.ensure_full_url(candidate)) if candidate else ''
                if target:
                    return resolved(target, page if has_data else None)

            if has_data:
                return resolved(path)
            walled = Utils.is_auth_path(str(page.url)) or any(Utils.is_auth_path(c) for c in declared if c)
            if not walled:
                break

        if walled:
            raise NoDataException('login wall', 'login_wall', page)
        raise NoDataException('share link did not resolve', 'share_target_unresolved', page)

    @staticmethod
    def share_sharer(path: str) -> str:
        url = f'{WWWFB}/{path}'
        deadline = time.monotonic() + 4
        for attempt in range(2):
            try:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                with CffiSession(impersonate='chrome131_android', default_headers=True,
                                 headers={'accept-language': 'en-US,en;q=0.9'},
                                 discard_cookies=True) as session:
                    page = session.get(url, allow_redirects=True, timeout=left)
                label = BloksParser.sharer(page.text)
                if label:
                    return re.sub(r'^Shared by\s+', '', label, count=1, flags=re.IGNORECASE)
                if 'XWebLite' in page.text and 'sharer_top' not in page.text:
                    return ''
            except Exception as error:
                logging.debug(f'sharer lookup failed {url}: {error}')
        return ''

    @staticmethod
    def prettify(txt: str) -> str:
        return indent(txt, indentation ='    ', newline = '\n', indent_text = True)

    _reports: queue.Queue = queue.Queue(maxsize=10)
    _reporter: threading.Thread | None = None
    _reporter_lock = threading.Lock()

    @staticmethod
    def warn(msg: str = None, file_content: bytes = None, filename: str = None, embed: DiscordEmbed = None):
        wh = config.get('notifier_webhook', '')
        if not wh or not wh.startswith('https://discord.com/api/webhooks/'):
            return
        with Utils._reporter_lock:
            if Utils._reporter is None:
                Utils._reporter = threading.Thread(target=Utils._send_reports, daemon=True)
                Utils._reporter.start()
        try:
            Utils._reports.put_nowait((wh, msg, file_content, filename, embed))
        except queue.Full:
            service_metrics.report_dropped()
            logging.warning('report queue full')

    @staticmethod
    def _send_reports():
        while True:
            wh, msg, file_content, filename, embed = Utils._reports.get()
            try:
                if callable(file_content):
                    try:
                        file_content = file_content()
                    except FacebedException as e:
                        logging.warning(f"couldn't fetch attachment: {e}")
                        file_content = None
                webhook = DiscordWebhook(url=wh, content=msg, rate_limit_retry=True, timeout=30)
                if embed:
                    webhook.add_embed(embed)
                if file_content is not None and filename:
                    webhook.add_file(file=file_content, filename=filename)
                webhook.execute()
            except Exception:
                logging.warning(f"couldn't warn about {msg or embed}")
            finally:
                file_content = None
                Utils._reports.task_done()

    @staticmethod
    def timestamp_to_str(ts: int) -> str:
        if ts < 0:
            return ''
        dt = datetime.fromtimestamp(ts, timezone(timedelta(hours=config['timezone'])))
        tztext = dt.strftime('%z')[:3]
        return '⌚ ' + dt.strftime('%Y/%m/%d %H:%M:%S ') + f'UTC{tztext}'

    @staticmethod
    def human_format(num):
        if type(num) == int or re.match('^[0-9]+$', str(num)):
            num = int(num)
            num = float('{:.3g}'.format(num))
            magnitude = 0
            while abs(num) >= 1000:
                magnitude += 1
                num /= 1000.0
            return '{}{}'.format('{:f}'.format(num).rstrip('0').rstrip('.'), ['', 'K', 'M', 'B', 'T'][magnitude])
        else:
            return str(num)

    @staticmethod
    def parse_count(value) -> float:
        text = str(value).strip().upper().replace(',', '')
        multiplier = {'K': 1e3, 'M': 1e6, 'B': 1e9}.get(text[-1:], 1)
        try:
            return float(text if multiplier == 1 else text[:-1]) * multiplier
        except ValueError:
            return -1

    @staticmethod
    def get_top_reaction_ids(feedback: dict) -> tuple[str, ...]:
        top = feedback.get('top_reactions') if isinstance(feedback, dict) else None
        edges = top.get('edges') if isinstance(top, dict) else None
        counts = {}
        for edge in edges if isinstance(edges, list) else []:
            node = edge.get('node') if isinstance(edge, dict) else None
            if not isinstance(node, dict):
                continue
            reaction_id = str(node.get('id'))
            if reaction_id not in FACEBOOK_REACTION_EMOJIS:
                name = str(node.get('localized_name') or node.get('name') or '').casefold()
                reaction_id = FACEBOOK_REACTION_NAME_IDS.get(name)
            count = Utils.parse_count(edge.get('reaction_count') or edge.get('i18n_reaction_count'))
            if reaction_id and count > 0:
                counts.setdefault(reaction_id, count)
        ranked = tuple(sorted(counts, key=counts.get, reverse=True)[:2])
        return ranked if len(ranked) == 2 else ()

    @staticmethod
    def format_reactions_str(likes: str, cmts: str, shares: str, top_reaction_ids: tuple[str, ...] = ()) -> str:
        emojis = list(dict.fromkeys(FACEBOOK_REACTION_EMOJIS[i] for i in top_reaction_ids if i in FACEBOOK_REACTION_EMOJIS))
        prefix = ' '.join(emojis[:2]) if len(emojis) >= 2 else '❤️'
        likes_str = f'{prefix} {likes}' if likes != 'null' else ''
        cmts_str = f'💬 {cmts}' if cmts != 'null' else ''
        shares_str = f'🔁 {shares}' if shares != 'null' else ''
        return ' • '.join([x for x in [likes_str, cmts_str, shares_str] if x]).replace(',', '.')


class HtmlDoc:
    def __init__(self, html: str):
        self.json_blocks: list[dict] = []
        self.canonical: str = ''
        self.metas: dict[str, str] = {}
        self.has_login_form: bool = False
        try:
            root = etree.fromstring(html.encode('utf-8', 'replace'),
                                    etree.HTMLParser(encoding='utf-8', huge_tree=True))
        except etree.LxmlError:
            return
        if root is None:
            return
        for element in root.iter('script', 'link', 'meta', 'form'):
            if element.tag == 'script':
                if element.get('type') == 'application/json' and element.text:
                    try:
                        self.json_blocks.append(json.loads(element.text))
                    except json.JSONDecodeError:
                        pass
                    element.text = None
            elif element.tag == 'link':
                if element.get('rel') == 'canonical':
                    self.canonical = self.canonical or element.get('href', '')
            elif element.tag == 'meta':
                if element.get('property'):
                    self.metas.setdefault(element.get('property'), element.get('content', ''))
            elif '/login' in element.get('action', ''):
                self.has_login_form |= any(i.get('type') == 'password' for i in element.iter('input'))


class BloksParser:
    @staticmethod
    def _balanced(text: str, start: int) -> str:
        depth = 0
        quoted = False
        escaped = False
        for i in range(start, len(text)):
            char = text[i]
            if quoted:
                if escaped:
                    escaped = False
                elif char == '\\':
                    escaped = True
                elif char == '"':
                    quoted = False
            elif char == '"':
                quoted = True
            elif char == '{':
                depth += 1
            elif char == '}':
                depth -= 1
                if depth == 0:
                    return text[start:i + 1]
        return ''

    @staticmethod
    def _load(text: str) -> dict:
        text = re.sub(r'\\x([0-9a-fA-F]{2})', r'\\u00\1', text)
        converted = []
        i = 0
        while i < len(text):
            char = text[i]
            if char == '"':
                end = i + 1
                escaped = False
                while end < len(text):
                    if escaped:
                        escaped = False
                    elif text[end] == '\\':
                        escaped = True
                    elif text[end] == '"':
                        end += 1
                        break
                    end += 1
                converted.append(text[i:end])
                i = end
            elif char in '{,':
                converted.append(char)
                i += 1
                while i < len(text) and text[i].isspace():
                    converted.append(text[i])
                    i += 1
                if i < len(text) and text[i] not in '"{}[]':
                    end = i
                    while end < len(text) and text[end] not in ': \t\r\n{}[],"':
                        end += 1
                    if end < len(text) and text[end] == ':':
                        converted.append(json.dumps(text[i:end], ensure_ascii=False))
                        converted.append(':')
                        i = end + 1
            else:
                converted.append(char)
                i += 1
        return json.loads(''.join(converted))

    @staticmethod
    def payload(html: str) -> dict:
        marker = html.find('StartFBLOXWebBloks')
        start = html.find('payload:{', marker) if marker >= 0 else -1
        if start < 0:
            return {}
        raw = BloksParser._balanced(html, start + len('payload:'))
        if not raw:
            return {}
        try:
            return BloksParser._load(raw)
        except (TypeError, ValueError):
            return {}

    @staticmethod
    def _walk(value, path=()):
        if isinstance(value, dict):
            yield value, path
            for item in value.values():
                yield from BloksParser._walk(item, path + (value,))
        elif isinstance(value, list):
            for item in value:
                yield from BloksParser._walk(item, path)

    @staticmethod
    def _headers(value) -> list[str]:
        found = []
        if isinstance(value, dict):
            if value.get('-') == 'Header' and isinstance(value.get('0'), str):
                found.append(value['0'])
            for item in value.values():
                found.extend(BloksParser._headers(item))
        elif isinstance(value, list):
            for item in value:
                found.extend(BloksParser._headers(item))
        return found

    @staticmethod
    def sharer(html: str) -> str:
        for node, path in BloksParser._walk(BloksParser.payload(html)):
            raw = node.get('fblox.eng')
            if not isinstance(raw, str):
                continue
            try:
                metadata = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if metadata.get('component_type') != 'upsell_open_app' or metadata.get('upsell_name') != 'sharer_top':
                continue
            for ancestor in reversed(path):
                for header in BloksParser._headers(ancestor):
                    label = ' '.join(unescape(header).split())
                    if label:
                        return label[:200]
        return ''


class Jq:
    _memo = threading.local()

    @staticmethod
    @contextmanager
    def memo():
        Jq._memo.walks = {}
        try:
            yield
        finally:
            Jq._memo.walks = None

    @staticmethod
    def enumerate(obj: dict):
        walks = getattr(Jq._memo, 'walks', None)
        if walks is not None and id(obj) in walks:
            return walks[id(obj)][1]
        result = []

        def collect(value):
            if isinstance(value, dict):
                result.append(value)
                for v in value.values():
                    if isinstance(v, list):
                        collect(v)
                for v in value.values():
                    if isinstance(v, dict):
                        collect(v)
                for v in value.values():
                    if not isinstance(v, (dict, list)):
                        collect(v)
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        collect(item)
                for item in value:
                    if isinstance(item, list):
                        collect(item)
                for item in value:
                    if not isinstance(item, (dict, list)):
                        collect(item)

        collect(obj)
        if walks is not None:
            walks[id(obj)] = (obj, result)
        return result

    @staticmethod
    def iterate(obj: dict, key: str, first: bool = False):
        result = []
        for oo in Jq.enumerate(obj):
            if key in oo:
                if first:
                    return oo[key]
                else:
                    result.append(oo[key])
        return result

    @staticmethod
    def all(obj: dict, key: str) -> list[dict]:
        return Jq.iterate(obj, key, first=False)

    @staticmethod
    def first(obj: dict, key: str) -> dict:
        return Jq.iterate(obj, key, first=True)

    @staticmethod
    def has(obj: dict, *args: str) -> bool:
        for k in args:
            found = False
            for oo in Jq.enumerate(obj):
                if k in oo:
                    found = True
                    break
            if not found:
                return False
        return True




class Story:
    author_name: str
    text: str
    image_links: list[str]
    video_links: list[str]
    url: str

    author_id: int
    attached_story: Self

    def __init__(self, story_json: dict):
        if 'actors' in story_json or ('node_v2' not in story_json and ('comet_sections' in story_json or 'creation_story' in story_json or 'feedback' in story_json or 'attachments' in story_json)):
            node_v2 = story_json
        else:
            node_v2 = Jq.first(story_json, 'node_v2')
        if not isinstance(node_v2, dict):
            node_v2 = {}

        self.author_name = ''
        if 'actors' in story_json and story_json['actors'] and isinstance(story_json['actors'], list) and len(story_json['actors']) > 0 and 'name' in story_json['actors'][0]:
            self.author_name = story_json['actors'][0]['name']
        elif node_v2.get('actors') and isinstance(node_v2['actors'], list) and len(node_v2['actors']) > 0 and 'name' in node_v2['actors'][0]:
            self.author_name = node_v2['actors'][0]['name']
        elif node_v2.get('name') and isinstance(node_v2['name'], str) and len(node_v2['name']) > 2:
            self.author_name = node_v2['name']
        elif node_v2.get('short_name'):
            self.author_name = node_v2['short_name']
        elif story_json.get('name') and isinstance(story_json['name'], str) and len(story_json['name']) > 2:
            self.author_name = story_json['name']
        else:
            self.author_name = Jq.first(story_json, 'name') or Jq.first(story_json, 'localized_name') or ''

        self.text = ''
        if 'message' in story_json and story_json['message'] and 'text' in story_json['message']:
            self.text = story_json['message']['text']
        elif story_json.get('text') and isinstance(story_json['text'], str):
            self.text = story_json['text']
        else:
            self.text = Story.own_text(story_json)

        self.image_links = self.get_image_links_post_json(story_json)
        self.video_links = self.get_video_links(story_json)

        self.url = story_json.get('wwwURL') or node_v2.get('wwwURL') or story_json.get('url') or ''
        if not isinstance(self.url, str):
            self.url = ''

        self.author_id = ''
        if 'actors' in story_json and story_json['actors'] and isinstance(story_json['actors'], list) and len(story_json['actors']) > 0 and 'id' in story_json['actors'][0]:
            self.author_id = story_json['actors'][0]['id']
        elif node_v2.get('actors') and isinstance(node_v2['actors'], list) and len(node_v2['actors']) > 0 and 'id' in node_v2['actors'][0]:
            self.author_id = node_v2['actors'][0]['id']
        elif node_v2.get('id'):
            self.author_id = node_v2['id']
        else:
            self.author_id = Jq.first(story_json, 'id') or ''

        if 'attached_story' in story_json and story_json['attached_story'] and 'actors' in story_json['attached_story']:
            self.attached_story = Story(story_json['attached_story'])
            self.image_links.extend([x for x in self.attached_story.image_links if x not in self.image_links])
            self.video_links.extend([x for x in self.attached_story.video_links if x not in self.video_links])
        else:
            self.attached_story = None

    @staticmethod
    def own_text(value) -> str:
        if isinstance(value, dict):
            if isinstance(value.get('text'), str):
                return value['text']
            for key, item in value.items():
                if key != 'attached_story' and (found := Story.own_text(item)):
                    return found
        elif isinstance(value, list):
            for item in value:
                if found := Story.own_text(item):
                    return found
        return ''

    def get_text(self) -> str:
        text = self.text
        if self.attached_story:
            text += f'\n╰┈➤ {self.attached_story.author_name}\n{self.attached_story.text}'
        return text

    @staticmethod
    def get_video_links(post_json: dict) -> list[str]:
        video_links = []
        for attachment_set in Jq.all(post_json, 'attachment'):
            if not isinstance(attachment_set, dict):
                continue
            try:
                link = ReelsParser.get_video_link(None, user_node=attachment_set)
                if link not in video_links:
                    video_links.append(link)
            except FacebedException:
                pass

        return video_links

    @staticmethod
    def get_image_links_post_json(post_json: dict) -> list[str]:
        all_attachments = [a for a in Jq.all(post_json, 'attachment') if isinstance(a, dict)]
        for attachment_set in all_attachments:
            if any([k.endswith('subattachments') for k in attachment_set]):
                subsets = [v for k, v in attachment_set.items() if k.endswith('subattachments') and 'nodes' in v]
                max_imgage_count = max((len(it['nodes']) for it in subsets), default=0)
                subsets = [subset for subset in subsets if
                           len(subset['nodes']) == max_imgage_count and Jq.all(subset, 'viewer_image')]
                images = [x['uri'] for x in Jq.all(subsets[:1], 'viewer_image')]
                if images:
                    return images
            elif 'media' in attachment_set and not any(n.get('__typename') == 'Sticker' for n in Jq.enumerate(attachment_set)):
                simplet_set = [x['uri'] for x in Jq.all(attachment_set, 'photo_image')]
                if simplet_set:
                    return simplet_set
        one_img = Story.fallback_get_image_link(post_json)
        if one_img:
            return [one_img]
        return []

    @staticmethod
    def fallback_get_image_link(post_json: dict) -> str:
        for aa in Jq.all(post_json, 'comet_photo_attachment_resolution_renderer'):
            return aa['image']['uri']
        return ''

@dataclass
class ParsedPost:
    author_name: str
    text: str
    image_links: list[str]
    url: str
    date: int

    likes: str
    comments: str
    shares: str
    video_links: list[str]
    top_reaction_ids: tuple[str, ...] = ()

    def __post_init__(self):
        self.url = re.sub(r'^https://(?:web|m|mbasic)\.facebook\.com/', f'{WWWFB}/', self.url)


BANNED_URL = 'https://banned.facebook.com'


def banned(url: str) -> ParsedPost:
    Utils.warn(f'banned embed attempted "{url}"')
    return ParsedPost('Banned', 'This user is banned by the operators of this embed server',
                      [], BANNED_URL, -1,
                      'null', 'null', 'null', [])


class JsonParser:
    ID_FIELDS = frozenset({
        'id', 'video_id', 'videoid', 'post_id', 'postid', 'story_fbid', 'storyfbid',
        'story_id', 'storyid', 'fbid', 'legacy_fbid', 'top_level_post_id', 'mf_story_key', 'feedback_id',
    })
    URL_FIELDS = frozenset({'url', 'wwwurl', 'permalink', 'permalink_url', 'shareable_url', 'canonical_url'})
    DATA_KEYS = frozenset({
        'i18n_reaction_count', 'short_form_video_context', 'unified_reactors', 'preferred_body',
        'message_preferred_body', 'prefetch_uris_v2', 'browser_native_hd_url', 'browser_native_sd_url',
    })
    UNSUPPORTED_ROUTES = {
        'comet.fbweb.CometProfilePlusLoggedOutRoute': 'unsupported_profile_target',
        'comet.fbweb.CometProfileLoggedOutRoute': 'unsupported_profile_target',
        'comet.fbweb.CometMarketplaceHoistedPermalinkRoute': 'unsupported_marketplace_target',
        'comet.fbweb.CometProfileLegacyAlbumViewRoute': 'unsupported_media_set_target',
    }
    LOGIN_ROUTES = frozenset({
        'comet.fbweb.CometLoginRoute', 'comet.fbweb.CometLoginPageRoute',
        'comet.fbweb.CometCheckpointRoute', 'comet.fbweb.CometRecoveryRoute',
    })

    @staticmethod
    def get_headers() -> dict:
        return {
            'accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/jxl,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7',
            'accept-language': 'en-US,en;q=0.9',
            'cache-control': 'no-cache',
            'pragma': 'no-cache',
            'priority': 'u=0, i',
            'sec-fetch-dest': 'document',
            'sec-fetch-mode': 'navigate',
            'sec-fetch-site': 'none',
            'sec-fetch-user': '?1',
            'sec-gpc': '1',
            'upgrade-insecure-requests': '1',
            'user-agent': DEFAULT_FACEBOOK_USER_AGENT,
        }

    @staticmethod
    def get_routes(html_parser: HtmlDoc) -> list[dict]:
        routes = []
        for block in html_parser.json_blocks:
            info = Jq.first(block, 'initialRouteInfo')
            if isinstance(info, dict) and isinstance(info.get('route'), dict):
                routes.append(info['route'])
        return routes

    @staticmethod
    def ensure_full_url(u: str) -> str:
        path = Utils.to_path(u)
        return path if urlparse(path).netloc else f'{WWWFB}/{path}'

    @staticmethod
    def get_requested_ids(post_path: str) -> list[str]:
        parsed = urlparse(JsonParser.ensure_full_url(post_path))
        query = parse_qs(parsed.query)
        ids = [value for key in ('story_fbid', 'fbid', 'v', 'multi_permalinks', 'post_id')
               for value in query.get(key, [])]
        parts = [part for part in parsed.path.split('/') if part]
        lower = [part.lower() for part in parts]
        for marker in ('posts', 'videos', 'photos', 'reel', 'watch', 'v', 'permalink'):
            if marker not in lower or (marker == 'v' and 'share' in lower):
                continue
            rest = parts[lower.index(marker) + 1:]
            if rest:
                pfbid = next((part for part in rest if part.startswith('pfbid')), None)
                numbers = [part for part in rest if part.isdigit()]
                ids.append(pfbid or (numbers[-1] if numbers else rest[0]))
        return list(dict.fromkeys(i for i in ids if i and i != 'live'))

    @staticmethod
    def direct_ids(node: dict) -> set[str]:
        found = set()
        for key, item in node.items():
            if key.lower() in JsonParser.ID_FIELDS:
                found.update(str(v) for v in (item if isinstance(item, list) else [item])
                             if isinstance(v, (str, int)))
        return found

    @staticmethod
    def mentions(value, ids: set[str]) -> bool:
        if isinstance(value, dict):
            if ids & JsonParser.direct_ids(value):
                return True
            for key, item in value.items():
                if isinstance(item, (dict, list)):
                    if JsonParser.mentions(item, ids):
                        return True
                elif isinstance(item, str) and key.lower() in JsonParser.URL_FIELDS and ids.intersection(JsonParser.get_requested_ids(item)):
                    return True
        elif isinstance(value, list):
            return any(JsonParser.mentions(item, ids) for item in value)
        return False

    @staticmethod
    def pick(candidates: list, ids: set[str]) -> dict | None:
        candidates = [c for c in candidates if isinstance(c, dict)]
        if not ids:
            return candidates[0] if candidates else None
        return next((c for c in candidates if JsonParser.mentions(c, ids)), None)

    @staticmethod
    def get_target_ids(html_parser: HtmlDoc, post_path: str) -> set[str]:
        ids = set(JsonParser.get_requested_ids(post_path))
        page = cffi.last_response
        if page is not None and page.history:
            ids.update(JsonParser.get_requested_ids(str(page.url)))
        shared = Utils.path_segments(post_path) if Utils.is_share_path(post_path) else None
        if shared:
            if html_parser.canonical:
                ids.update(JsonParser.get_requested_ids(html_parser.canonical))
        for route in JsonParser.get_routes(html_parser):
            params = route.get('params') or {}
            found = set(JsonParser.get_requested_ids(str(route.get('url', ''))))
            found.update(str(params[k]) for k in ('story_token', 'story_fbid', 'fbid', 'video_id', 'v', 'post_id') if params.get(k))
            for view in ('rootView', 'hostableView'):
                props = (route.get(view) or {}).get('props') or {}
                found.update(str(props[k]) for k in ('storyID', 'videoID', 'postID') if props.get(k))
            if ids & found or (shared and Utils.path_segments(str(params.get('share_url', ''))) == shared):
                ids |= found
        return ids

    @staticmethod
    def has_post_data(html_parser: HtmlDoc) -> bool:
        return any(not JsonParser.DATA_KEYS.isdisjoint(node)
                   for block in html_parser.json_blocks for node in Jq.enumerate(block))

    @staticmethod
    def is_login_wall(html_parser: HtmlDoc, final_url: str) -> bool:
        if Utils.is_auth_path(final_url) or html_parser.has_login_form:
            return True
        return bool(re.search(r'/login\b', html_parser.canonical))

    @staticmethod
    def check_page_or_raise(html_parser: HtmlDoc, post_path: str, final_url: str = ''):
        routes = {str(route.get('canonicalRouteName', '')) for route in JsonParser.get_routes(html_parser)}
        for name, reason in JsonParser.UNSUPPORTED_ROUTES.items():
            if name in routes:
                raise UnsupportedRouteException(f'not a post ({reason})', reason)
        final_url = final_url or post_path
        if JsonParser.has_post_data(html_parser) and not Utils.is_auth_path(final_url):
            return

        if routes & JsonParser.LOGIN_ROUTES or JsonParser.is_login_wall(html_parser, final_url):
            reason = 'login_wall'
        elif 'comet.fbweb.CometVideoHomeVideoNotFoundRoute' in routes:
            reason = 'target_not_found'
        elif 'comet.fbweb.CometGroupAboutRoute' in routes:
            reason = 'private_group_post_unavailable'
        else:
            reason = 'no_data'
        raise NoDataException('no post data', reason)

    @staticmethod
    def is_preview_only(html_parser: HtmlDoc) -> bool:
        return (any(str(route.get('canonicalRouteName', '')).endswith('CometSinglePostRoute')
                    for route in JsonParser.get_routes(html_parser))
                and not JsonParser.has_post_data(html_parser))

    @staticmethod
    @contextmanager
    def fetch_page(post_path: str):
        url = JsonParser.ensure_full_url(post_path)
        if not Utils.is_facebook_url(url):
            raise UnsupportedRouteException('not a facebook url')
        with cffi.request_scope():
            page = cffi.get(url)
            html_parser = page.__dict__.get('doc') or HtmlDoc(page.text)
            if page.status_code >= 400 and not JsonParser.has_post_data(html_parser):
                if page.status_code in cffi.retry_statuses:
                    time.sleep(0.25)
                    page = cffi.get(url, bypass_cache=True)
                    html_parser = HtmlDoc(page.text)
                if page.status_code >= 400 and not JsonParser.has_post_data(html_parser):
                    if JsonParser.is_login_wall(html_parser, str(page.url)):
                        raise NoDataException('login wall', 'login_wall', page)
                    raise UpstreamException(f'HTTP {page.status_code} for {url}', page)
            started = time.monotonic()
            for _ in range(2):
                if time.monotonic() - started > 3.0 or not JsonParser.is_preview_only(html_parser):
                    break
                page.doc = html_parser
                try:
                    page = cffi.get(url, bypass_cache=True)
                except UpstreamException:
                    break
                html_parser = page.__dict__.get('doc') or HtmlDoc(page.text)
            page.doc = html_parser
            JsonParser.check_page_or_raise(html_parser, post_path, str(page.url))
            try:
                yield html_parser
            except ParseException as e:
                if not e.html:
                    e.html = page.text
                    e.url = url
                raise

    @staticmethod
    def get_post_node(html_parser: HtmlDoc, ids: set[str]) -> dict:
        blocks = html_parser.json_blocks
        candidate_blocks = [bloc for bloc in blocks
                            if Jq.has(bloc, 'i18n_reaction_count') or Jq.has(bloc, 'short_form_video_context')]
        if not candidate_blocks:
            candidate_blocks = [bloc for bloc in blocks if Jq.has(bloc, 'preferred_body') or Jq.has(bloc, 'comet_sections')]
        if not candidate_blocks:
            if any(route.get('canonicalRouteName') == 'comet.fbweb.CometGroupAboutRoute'
                   for route in JsonParser.get_routes(html_parser)):
                raise NoDataException('got group page instead of post',
                                      'private_group_post_unavailable')
            raise ParseException('cannot find post json')
        if ids:
            candidate_blocks = [bloc for bloc in candidate_blocks if JsonParser.mentions(bloc, ids)]
            if not candidate_blocks:
                raise NoDataException('cannot find requested post', 'target_payload_missing')

        def score_block(bloc: dict) -> int:
            score = 0
            if Jq.has(bloc, 'short_form_video_context'):
                score += 20
            if Jq.has(bloc, 'creation_story'):
                score += 10
            if Jq.has(bloc, 'comet_sections'):
                score += 5
            if Jq.has(bloc, 'group_hoisted_feed'):
                score += 8
            if Jq.has(bloc, 'video_home_www_related_videos_section') or Jq.has(bloc, 'video_home_www_loe_video_permalink_seo_info'):
                score -= 20
            node_v2 = Jq.first(bloc, 'node_v2')
            if isinstance(node_v2, dict):
                if 'actors' in node_v2 and node_v2['actors']:
                    score += 30
                if 'feedback' in node_v2 and isinstance(node_v2['feedback'], dict):
                    score += 15
                if 'comet_sections' in node_v2 or 'creation_story' in node_v2:
                    score += 10
            data_blob = Jq.first(bloc, 'data')
            if isinstance(data_blob, dict):
                if 'actors' in data_blob and data_blob['actors']:
                    score += 20
                if 'feedback' in data_blob and isinstance(data_blob['feedback'], dict):
                    score += 10
            if 'require' in bloc and not node_v2 and not data_blob:
                score -= 10
            return score

        for bloc in sorted(candidate_blocks, key=score_block, reverse=True):
            root = JsonParser.get_root_node(bloc, ids)
            if root:
                return root
        raise ParseException('Cannot process post')

    @staticmethod
    def get_root_node(post_json: dict, ids: set[str]) -> dict | None:
        def selected(key: str, source: dict = post_json):
            return JsonParser.pick(Jq.all(source, key), ids)

        def work_normal_post() -> dict:
            data_blob = selected('data')
            if not isinstance(data_blob, dict):
                short_form = selected('short_form_video_context')
                return {'creation_story': short_form} if short_form else {}
            if 'comet_ufi_summary_and_actions_renderer' in data_blob:
                return data_blob
            for key in ('node_v2', 'node'):
                node = data_blob.get(key)
                if isinstance(node, dict):
                    if 'comet_sections' in node or 'creation_story' in node:
                        return node
                    break
            short_form = selected('short_form_video_context', data_blob)
            return {'creation_story': short_form} if short_form else {}

        def work_group_post() -> dict:
            hoisted_feed = selected('group_hoisted_feed')
            if isinstance(hoisted_feed, dict):
                if 'comet_sections' in hoisted_feed or 'creation_story' in hoisted_feed:
                    return hoisted_feed
                node_v2 = selected('node_v2', hoisted_feed)
                if node_v2:
                    return node_v2
                for edge in hoisted_feed.get('edges') or []:
                    node = edge.get('node') if isinstance(edge, dict) else None
                    if isinstance(node, dict) and str(node.get('post_id')) in ids:
                        return node

            data_blob = selected('data')
            group = data_blob.get('group') if isinstance(data_blob, dict) else None
            if isinstance(group, dict):
                if 'comet_sections' in group or 'creation_story' in group:
                    return group
                return selected('node_v2', group)
            return {}

        methods: list[Callable[[], dict]] = [work_normal_post, work_group_post]
        for method in methods:
            ret = method()
            if ret:
                return ret

        data_blob = selected('data')
        if isinstance(data_blob, dict):
            if 'creation_story' in data_blob and 'feedback' in data_blob:
                return data_blob
            if isinstance(data_blob.get('node_v2'), dict):
                return data_blob['node_v2']
        return None

    @staticmethod
    def get_group_name(html_parser: HtmlDoc, ids: set[str]) -> str:
        candidates = [bloc for bloc in html_parser.json_blocks
                      if Jq.has(bloc, 'group_member_profiles', 'formatted_count_text')]
        selected = JsonParser.pick(candidates, ids)
        if selected:
            for group_object in Jq.all(selected, 'group'):
                if isinstance(group_object, dict) and 'name' in group_object:
                    return group_object['name']
        return ''

    @staticmethod
    def get_interaction_counts(post_json: dict) -> tuple[str, str, str, tuple[str, ...]]:
        assert post_json
        ufi = Jq.first(post_json, 'comet_ufi_summary_and_actions_renderer')
        if isinstance(ufi, dict) and isinstance(ufi.get('feedback'), dict):
            feedback = ufi['feedback']
        else:
            found = [fb for fb in Jq.all(post_json, 'feedback') if isinstance(fb, dict)]
            if found and found[0].get('i18n_reaction_count'):
                feedback = found[0]
            else:
                feedback = max(found, key=lambda fb: Utils.parse_count(fb.get('i18n_reaction_count', 0)),
                               default=post_json)

        def first(*keys: str):
            for key in keys:
                value = feedback.get(key) or Jq.first(feedback, key)
                if isinstance(value, dict):
                    value = value.get('count') or value.get('total_count')
                if value:
                    return value
            return None

        comments = first('total_comment_count')
        if not comments:
            instance = Jq.first(feedback, 'comment_rendering_instance')
            if isinstance(instance, dict) and isinstance(instance.get('comments'), dict):
                comments = instance['comments'].get('total_count')
        reactions = first('i18n_reaction_count', 'reaction_count') or '0'
        shares = first('i18n_share_count', 'share_count') or '0'
        return str(reactions), str(comments or '0'), str(shares), Utils.get_top_reaction_ids(feedback)

    @staticmethod
    def get_date(html_parser: HtmlDoc, node: dict, ids: set[str]) -> int:
        def read(value) -> int:
            try:
                return int(Jq.first(value, 'creation_time') or Jq.first(value, 'created_time'))
            except (ValueError, TypeError):
                return -1

        date = read(node)
        if date != -1:
            return date
        blocks = html_parser.json_blocks
        dated = [bloc for bloc in blocks if read(bloc) != -1]
        selected = JsonParser.pick(dated, ids)
        return read(selected) if selected else -1

    @staticmethod
    def process_post(post_path: str) -> ParsedPost:
        with JsonParser.fetch_page(post_path) as html_parser:
            ids = JsonParser.get_target_ids(html_parser, post_path)
            if Utils.is_share_path(post_path) and not ids:
                raise NoDataException('cannot identify share post',
                                      'target_payload_missing')
            post_json = JsonParser.get_post_node(html_parser, ids)
            likes, cmts, shares, top_reaction_ids = JsonParser.get_interaction_counts(post_json)
            post_date = JsonParser.get_date(html_parser, post_json, ids)

            story_dict = post_json
            if 'content' in post_json and isinstance(post_json['content'], dict) and 'story' in post_json['content']:
                story_dict = post_json['content']['story']
            elif 'creation_story' in post_json:
                story_dict = post_json['creation_story']
                if 'owner' in post_json and ('actors' not in story_dict or not story_dict['actors']):
                    story_dict = {**story_dict, 'actors': [post_json['owner']]}
            elif 'comet_sections' in post_json:
                sections = post_json['comet_sections']
                if isinstance(sections, dict) and 'content' in sections and isinstance(sections['content'], dict) and 'story' in sections['content']:
                    story_dict = sections['content']['story']

            story = Story(story_dict)
            visited = Utils.path_segments(post_path) + Utils.path_segments(str(getattr(cffi.last_response, 'url', '')))
            if not story.video_links and {'reel', 'watch', 'videos', 'v'}.intersection(visited):
                try:
                    story.video_links.append(ReelsParser.get_video_link(html_parser, ids))
                except FacebedException:
                    pass

            known = ids | JsonParser.direct_ids(post_json) | JsonParser.direct_ids(story_dict)
            post_url = next((
                url for url in (html_parser.canonical, story.url)
                if url and Utils.is_facebook_url(url) and known.intersection(JsonParser.get_requested_ids(url))
            ), JsonParser.ensure_full_url(post_path))
            post_url = re.sub(r'(/posts/)(?:[^?#]*/)?(\d+)/?(?:[?#].*)?$', r'\1\2', post_url)

            group_name = JsonParser.get_group_name(html_parser, ids)
            link_header = story.author_name + (f' • {group_name}' if group_name else '')

            if story.author_id in config['banned_users']:
                return banned(post_url)

            return ParsedPost(link_header, story.get_text().strip(), story.image_links, post_url, post_date,
                              likes, cmts, shares, story.video_links, top_reaction_ids)


class CommentParser:
    @staticmethod
    def get_target(post_path: str) -> tuple[str, str | None] | None:
        query = parse_qs(urlparse(post_path).query, keep_blank_values=True)
        if not {'comment_id', 'reply_comment_id'}.intersection(query):
            return None
        comment = query.get('comment_id', [])
        reply = query.get('reply_comment_id')
        if (len(comment) != 1 or not re.fullmatch(r'[0-9]+', comment[0]) or (reply is not None and (
                len(reply) != 1 or not re.fullmatch(r'[0-9]+', reply[0]) or reply[0] == comment[0]))):
            raise NoDataException('invalid comment id', 'invalid_comment_target')
        return comment[0], reply[0] if reply is not None else None

    @staticmethod
    def decode_id(node: dict) -> tuple[str, str] | None:
        encoded = str(node.get('id') or '')
        try:
            decoded = base64.b64decode(encoded + '=' * (-len(encoded) % 4), validate=True).decode('utf-8')
        except (ValueError, UnicodeDecodeError):
            return None
        match = re.fullmatch(r'comment:([0-9]+)_([0-9]+)', decoded)
        return (match[1], match[2]) if match else None

    @staticmethod
    def comment_id(node: dict) -> str | None:
        legacy_id = str(node.get('legacy_fbid') or '')
        decoded = CommentParser.decode_id(node)
        opaque_id = decoded[1] if decoded else None
        if legacy_id and opaque_id and legacy_id != opaque_id:
            return None
        return legacy_id if legacy_id.isdigit() else opaque_id

    @staticmethod
    def select_comment(blocks: list[dict], target: tuple[str, str | None], post_ids: set[str]) -> dict:
        comment_id, reply_id = target
        wanted_id = reply_id or comment_id

        def names_target(node: dict) -> bool:
            feedback = node.get('feedback')
            urls = [node.get('url'), feedback.get('url') if isinstance(feedback, dict) else None]
            for action in node.get('comment_action_links') or []:
                stamp = action.get('comment') if isinstance(action, dict) else None
                if isinstance(stamp, dict) and CommentParser.comment_id(stamp) == wanted_id:
                    urls.append(stamp.get('url'))
            decoded = CommentParser.decode_id(node)
            for url in urls:
                if not isinstance(url, str) or not Utils.is_facebook_url(url):
                    continue
                try:
                    if CommentParser.get_target(url) != target:
                        continue
                except NoDataException:
                    continue
                if post_ids.intersection(JsonParser.get_requested_ids(url)) or (decoded and decoded[0] in post_ids):
                    return True
            return False

        candidates = []
        for block in blocks:
            for node in Jq.enumerate(block):
                if (node.get('__typename') != 'Comment' or CommentParser.comment_id(node) != wanted_id
                        or not isinstance(node.get('author'), dict)
                        or not ('body' in node or 'preferred_body' in node)):
                    continue
                parent = node.get('comment_direct_parent')
                if reply_id and isinstance(parent, dict) and CommentParser.comment_id(parent) != comment_id:
                    continue
                if names_target(node):
                    candidates.append(node)
        if not candidates:
            raise NoDataException('cannot find requested comment', 'comment_payload_missing')
        return max(candidates, key=lambda node: (
            'attachments' in node, 'preferred_body' in node, isinstance(node.get('feedback'), dict), len(node),
        ))

    @staticmethod
    def get_media(comment: dict) -> tuple[list[str], list[str]]:
        images: list[str] = []
        videos: list[str] = []
        for wrapper in comment.get('attachments') or []:
            if not isinstance(wrapper, dict):
                continue
            renderer = wrapper.get('style_type_renderer')
            attachment = renderer.get('attachment') if isinstance(renderer, dict) else wrapper
            media = attachment.get('media') if isinstance(attachment, dict) else None
            if not isinstance(media, dict):
                continue
            video = ReelsParser.direct_video_url(media)
            if video:
                videos.append(video)
                continue
            for key in ('animated_image', 'sticker_image', 'image', 'photo_image', 'fallback_image'):
                image = media.get(key)
                link = image.get('uri') if isinstance(image, dict) else None
                if isinstance(link, str) and Utils.is_safe_media_url(link):
                    images.append(link)
                    break
        return list(dict.fromkeys(images)), list(dict.fromkeys(videos))

    @staticmethod
    def get_counts(comment: dict) -> tuple[str, str, tuple[str, ...]]:
        feedback = comment.get('feedback') or {}
        reactions = feedback.get('reaction_count')
        if isinstance(reactions, dict):
            reactions = reactions.get('count')
        if reactions is None:
            reactions = (feedback.get('reactors') or {}).get('count_reduced')
        if reactions is None:
            reactions = (feedback.get('unified_reactors') or {}).get('count')
        replies = feedback.get('replies_fields') or feedback.get('replies') or {}
        reply_count = replies.get('total_count', replies.get('count'))
        return (
            Utils.human_format(reactions) if reactions is not None else 'null',
            Utils.human_format(reply_count) if reply_count is not None else 'null',
            Utils.get_top_reaction_ids(feedback),
        )

    @staticmethod
    def process_post(post_path: str) -> ParsedPost:
        target = CommentParser.get_target(post_path)
        with JsonParser.fetch_page(post_path) as html_parser:
            post_ids = JsonParser.get_target_ids(html_parser, post_path)
            blocks = html_parser.json_blocks
            for block in blocks:
                for media in Jq.all(block, 'currMedia'):
                    if not isinstance(media, dict) or str(media.get('id')) not in post_ids:
                        continue
                    for key in ('container_story', 'creation_story'):
                        story = media.get(key)
                        if isinstance(story, dict) and story.get('post_id'):
                            post_ids = post_ids | {str(story['post_id'])}
            comment = CommentParser.select_comment(blocks, target, post_ids)
            author = comment['author']
            if not isinstance(author.get('name'), str) or not author['name']:
                raise ParseException('cannot find comment author')
            url = JsonParser.ensure_full_url(post_path)
            if author.get('id') in config['banned_users']:
                return banned(url)
            body = comment.get('body')
            if body is None:
                body = comment.get('preferred_body')
            text = body.get('text', '') if isinstance(body, dict) else ''
            images, videos = CommentParser.get_media(comment)
            if not isinstance(text, str) or not (text.strip() or images or videos):
                raise NoDataException('empty comment', 'comment_content_unavailable')
            reactions, replies, reaction_ids = CommentParser.get_counts(comment)
            timestamp = comment.get('created_time')
            if not isinstance(timestamp, int):
                raise ParseException('cannot find comment date')
            return ParsedPost(author['name'] + ' (💬)', text.strip(), images, url,
                              timestamp, reactions, replies, 'null', videos, reaction_ids)


class SinglePhotoParser:
    @staticmethod
    def blocks_with(html_parser: HtmlDoc, *keys: str) -> list[dict]:
        return [bloc for bloc in html_parser.json_blocks if Jq.has(bloc, *keys)]

    @staticmethod
    def require(node: dict | None, candidates: list, what: str) -> dict:
        if node is not None:
            return node
        if candidates:
            raise NoDataException(f'cannot find requested {what}', 'target_payload_missing')
        raise ParseException(f'Cannot process {what}')

    @staticmethod
    def process_post(post_path: str) -> ParsedPost:
        with JsonParser.fetch_page(post_path) as html_parser:
            ids = JsonParser.get_target_ids(html_parser, post_path)

            blocks = SinglePhotoParser.blocks_with(html_parser, 'message_preferred_body', 'container_story')
            data_nodes = [node for bloc in blocks for node in Jq.all(bloc, 'data') if isinstance(node, dict)]
            picked = JsonParser.pick(data_nodes, ids)
            if picked is None and len(data_nodes) == 1 and JsonParser.pick(blocks, ids):
                picked = data_nodes[0]
            content_node = SinglePhotoParser.require(picked, blocks, 'photo')

            related = set(ids)
            for source in (content_node, content_node.get('container_story'), content_node.get('creation_story')):
                if isinstance(source, dict):
                    related |= JsonParser.direct_ids(source)
            for value in list(related):
                try:
                    decoded = base64.b64decode(value + '=' * (-len(value) % 4), validate=True).decode('utf-8')
                except (ValueError, UnicodeDecodeError):
                    continue
                related.update(re.findall(r'\d+', decoded)[-1:])
            blocks = SinglePhotoParser.blocks_with(html_parser, 'comet_ufi_summary_and_actions_renderer')
            interaction_node = JsonParser.pick(blocks, related)
            if interaction_node:
                likes, cmts, shares, top_reaction_ids = JsonParser.get_interaction_counts(interaction_node)
            else:
                likes, cmts, shares, top_reaction_ids = '0', '0', '0', ()

            blocks = SinglePhotoParser.blocks_with(html_parser, 'prefetch_uris_v2')
            image_node = SinglePhotoParser.require(JsonParser.pick(blocks, ids), blocks, 'single image')
            image_url = str(Jq.first(image_node, 'prefetch_uris_v2')[0]['uri'])

            post_text = content_node['message']['text'] if content_node['message'] and 'text' in content_node['message'] else ''
            author = content_node['owner']
            url = JsonParser.ensure_full_url(post_path)
            if author.get('id') in config['banned_users']:
                return banned(url)
            return ParsedPost(author['name'], post_text.strip(), [image_url], url,
                              content_node['created_time'], likes, cmts, shares, [], top_reaction_ids)


class PhotocomParser:
    @staticmethod
    def process_post(post_path: str) -> ParsedPost:
        with JsonParser.fetch_page(post_path) as html_parser:
            ids = JsonParser.get_target_ids(html_parser, post_path)

            blocks = [bloc for bloc in SinglePhotoParser.blocks_with(html_parser, 'attached_comment')
                      if not Jq.has(bloc, 'unified_reactors')]
            results = [node for bloc in blocks for node in Jq.all(bloc, 'result')]
            content_node = SinglePhotoParser.require(JsonParser.pick(results, ids), blocks, 'photocom (cn)')

            blocks = SinglePhotoParser.blocks_with(html_parser, 'attached_comment', 'unified_reactors')
            media_node = SinglePhotoParser.require(JsonParser.pick(blocks, ids), blocks, 'photocom (media)')
            media = Jq.first(media_node, 'currMedia')
            feedback = media['attached_comment']['feedback']
            reactors = feedback.get('unified_reactors') or Jq.first(media_node, 'unified_reactors')

            owner = content_node['data']['owner']
            commenter = content_node['data']['attached_comment'].get('author') or {}
            if {str(owner.get('id')), str(commenter.get('id'))} & set(config['banned_users']):
                return banned(str(feedback['url']))

            body = content_node['data']['attached_comment']['preferred_body']
            op_name = content_node['data']['owner']['name'] + ' (💬)'
            return ParsedPost(op_name, '' if body is None else body['text'], [str(media['image']['uri'])],
                              str(feedback['url']), content_node['data']['created_time'],
                              Utils.human_format(reactors['count']), 'null', 'null', [],
                              Utils.get_top_reaction_ids(feedback))


class ReelsParser:
    VIDEO_KEYS = ('browser_native_hd_url', 'browser_native_sd_url')

    @staticmethod
    def direct_video_url(node: dict) -> str | None:
        for source in (node, node.get('videoDeliveryLegacyFields')):
            if isinstance(source, dict):
                for key in ReelsParser.VIDEO_KEYS:
                    value = source.get(key)
                    if isinstance(value, str) and Utils.is_safe_media_url(value):
                        return value
        return None

    @staticmethod
    def get_video_link(html_parser: HtmlDoc | None, ids: set[str] | None = None,
                       user_node: dict | None = None) -> str:
        if user_node is not None:
            for key in ReelsParser.VIDEO_KEYS:
                link = Jq.first(user_node, key)
                if link and Utils.is_safe_media_url(str(link)):
                    return str(link)
            raise ParseException('Invalid reels link (vn)')

        nodes = [node for block in html_parser.json_blocks
                 for node in Jq.enumerate(block) if ReelsParser.direct_video_url(node)]
        if ids:
            for node in nodes:
                legacy = node.get('videoDeliveryLegacyFields')
                if ids & (JsonParser.direct_ids(node) | JsonParser.direct_ids(legacy if isinstance(legacy, dict) else {})):
                    return ReelsParser.direct_video_url(node)
            raise NoDataException('cannot find requested video', 'target_video_payload_missing')
        if nodes:
            return ReelsParser.direct_video_url(nodes[0])
        raise ParseException('Invalid reels link (vn)')

    @staticmethod
    def get_content_node(html_parser: HtmlDoc, ids: set[str]) -> dict:
        candidates = [node for bloc in html_parser.json_blocks
                      for key in ('creation_story', 'short_form_video_context')
                      for node in Jq.all(bloc, key) if isinstance(node, dict)]
        node = JsonParser.pick(candidates, ids)
        if node is not None:
            return node
        if ids:
            raise NoDataException('cannot find requested video', 'target_video_payload_missing')
        raise ParseException('Invalid reels link (cn)')

    @staticmethod
    def get_reaction_counts(html_parser: HtmlDoc, is_ig: bool, ids: set[str]) -> tuple[str, str, str]:
        def walk(value, ours: bool):
            if isinstance(value, dict):
                own = JsonParser.direct_ids(value)
                if own:
                    ours = bool(own & ids)
                feedback = value.get('feedback')
                if isinstance(feedback, dict) and (ours or JsonParser.mentions(feedback, ids)):
                    yield feedback
                for item in value.values():
                    yield from walk(item, ours)
            elif isinstance(value, list):
                for item in value:
                    yield from walk(item, ours)

        found = [fb for bloc in html_parser.json_blocks
                 if Jq.has(bloc, 'unified_reactors') and JsonParser.mentions(bloc, ids)
                 for fb in walk(bloc, False)]
        if not found:
            raise ParseException('cannot find video reactions')

        def reactors(fb: dict) -> float:
            return Utils.parse_count((fb.get('unified_reactors') or {}).get('count', 0))

        main = max(found, key=reactors)
        same = [fb for fb in found if main.get('id') and fb.get('id') == main.get('id')]

        def value(*keys: str):
            return next((fb[key] for fb in [*same, *found] for key in keys if fb.get(key) is not None), 0)

        likes = (main.get('unified_reactors') or {}).get('count', 0)
        cmts = value('total_comment_count')
        if is_ig:
            cmts = (value('cross_universe_feedback_info') or {}).get('ig_comment_count') or cmts
        shares = value('share_count_reduced', 'share_count')
        return Utils.human_format(likes), Utils.human_format(cmts), Utils.human_format(shares)

    @staticmethod
    def process_post(post_path: str) -> ParsedPost:
        with JsonParser.fetch_page(post_path) as html_parser:
            ids = JsonParser.get_target_ids(html_parser, post_path)
            content_node = ReelsParser.get_content_node(html_parser, ids)
            video_link = ReelsParser.get_video_link(html_parser, ids)

            context = content_node.get('short_form_video_context') or {}
            owner_info = context.get('video_owner') or content_node.get('video_owner') or Jq.first(content_node, 'video_owner')
            is_ig = owner_info['__typename'].startswith('InstagramUser')
            op_name = ('📷 @' if is_ig else '') + owner_info['username' if is_ig else 'name']
            post_url = context.get('shareable_url') or JsonParser.ensure_full_url(post_path)

            post_date = content_node.get('creation_time') or JsonParser.get_date(html_parser, content_node, ids)
            post_text = '' if content_node.get('message') is None else content_node['message']['text']

            related = ids | JsonParser.direct_ids(content_node)
            video = content_node.get('video')
            if isinstance(video, dict):
                related |= JsonParser.direct_ids(video)
            likes, cmts, shares = ReelsParser.get_reaction_counts(html_parser, is_ig, related)

            if owner_info['id'] in config['banned_users']:
                return banned(post_url)

            return ParsedPost(op_name, post_text, [], post_url, post_date, likes, cmts, shares, [video_link])


class VideoWatchParser:
    @staticmethod
    def get_content_node(html_parser: HtmlDoc, ids: set[str]) -> dict:
        candidates = []
        for bloc in SinglePhotoParser.blocks_with(html_parser, 'comment_rendering_instance', 'video_view_count_renderer'):
            candidates.extend(result['data'] for result in Jq.all(bloc, 'result')
                              if isinstance(result, dict) and isinstance(result.get('data'), dict))
        node = JsonParser.pick(candidates, ids)
        if node is not None:
            return node
        generic = urlparse(html_parser.canonical).path.rstrip('/') == '/watch'
        if generic or (ids and candidates):
            raise NoDataException('got watch feed instead of video',
                                  'target_video_payload_missing')
        raise ParseException('Invalid watch link (cn)')

    @staticmethod
    def get_owner(html_parser: HtmlDoc, content_node: dict, ids: set[str]) -> dict:
        def named(node: dict) -> bool:
            return isinstance(node.get('owner'), dict) and bool(node['owner'].get('name'))

        if named(content_node):
            return content_node['owner']
        nodes = [node for root in (content_node, *html_parser.json_blocks)
                 for node in Jq.enumerate(root) if named(node)]
        node = next((n for n in Jq.enumerate(content_node) if named(n)), None) or JsonParser.pick(nodes, ids)
        if node:
            return node['owner']
        raise ParseException('Invalid watch link (opn)')

    @staticmethod
    def process_post(post_path: str) -> ParsedPost:
        with JsonParser.fetch_page(post_path) as html_parser:
            ids = JsonParser.get_target_ids(html_parser, post_path)
            content_node = VideoWatchParser.get_content_node(html_parser, ids)
            video_link = ReelsParser.get_video_link(html_parser, ids)

            title = content_node.get('title')
            post_text = title.get('text') or '' if isinstance(title, dict) else ''
            if not post_text:
                msg = Jq.first(content_node, 'message')
                if isinstance(msg, dict):
                    post_text = msg.get('text', '')

            feedback = content_node['feedback']
            owner = VideoWatchParser.get_owner(html_parser, content_node, ids)
            if str(owner.get('id')) in config['banned_users']:
                return banned(JsonParser.ensure_full_url(post_path))
            return ParsedPost(
                owner['name'], post_text, [],
                JsonParser.ensure_full_url(post_path), JsonParser.get_date(html_parser, content_node, ids),
                Utils.human_format(feedback['reaction_count']['count']),
                Utils.human_format(feedback['total_comment_count']), 'null', [video_link],
                Utils.get_top_reaction_ids(feedback))


def format_error_message_embed(original_url: str) -> str:
    return Utils.prettify(f'''<!DOCTYPE html>
<html lang="">
<head>
<meta charset="UTF-8" />
    <meta name="theme-color" content="#2c3048f" />
    <meta property="og:title" content="Log in or sign up to view"/>
    <meta property="og:description" content="See posts, photos and more on Facebook."/>
    <meta http-equiv="refresh" content="0;url={escape(quote(original_url))}"/>
</head>
</html>''')


def is_post_route(path: str) -> bool:
    username = '[a-zA-Z0-9-._]*'
    route = '/' + urlparse(path).path.lstrip('/')
    return bool(re.match(rf'/(?:groups/|permalink\.php|story\.php|photo|{username}/(?:posts|photos(?:/|$)))', route))


def media_hints(links: list[str]) -> dict[str, tuple[int, int, str]]:
    page = cffi.last_response
    if page is None or not links:
        return {}
    wanted, hints = set(links), {}
    names = {urlparse(link).path.rsplit('/', 1)[-1] for link in links} - {''}
    for raw in re.findall(r'<script type="application/json"[^>]*>(.*?)</script>', page.text, re.S):
        if not any(name in raw for name in names):
            continue
        try:
            block = json.loads(raw)
        except json.JSONDecodeError:
            continue
        for node in Jq.enumerate(block):
            width, height = node.get('width'), node.get('height')
            if not (type(width) is int and type(height) is int and width > 0 and height > 0):
                continue
            if isinstance(node.get('uri'), str) and node['uri'] in wanted:
                hints[node['uri']] = (width, height, '')
                continue
            thumb = node.get('preferred_thumbnail')
            image = thumb.get('image') if isinstance(thumb, dict) else None
            uri = image.get('uri') if isinstance(image, dict) else None
            if not isinstance(uri, str) or not Utils.is_safe_media_url(uri):
                continue
            for child in Jq.enumerate(node):
                for value in child.values():
                    if isinstance(value, str) and value in wanted:
                        hints[value] = (width, height, uri)
    return hints


def public_cdn(url: str) -> str:
    return re.sub(r'^https://(video|scontent)[.-][a-z0-9-]+\.fna\.fbcdn\.net/', r'https://\1.xx.fbcdn.net/', url)


def format_reel_post_embed(post: ParsedPost) -> str:
    def get_video_meta_tag(link: str) -> str:
        link = escape(link)
        return '\n'.join([
            f'<meta property="twitter:player:stream" content="{link}"/>',
            f'<meta property="og:video" content="{link}"/>',
            f'<meta property="og:video:secure_url" content="{link}"/>',
        ])

    video_meta_tags = '\n'.join([get_video_meta_tag(public_cdn(vu)) for vu in post.video_links])
    hints = media_hints(post.video_links)
    hint = next((hints[vu] for vu in post.video_links if vu in hints), None)
    if hint:
        width, height, thumbnail = hint
        video_meta_tags = '\n'.join([
            video_meta_tags,
            f'<meta property="og:video:width" content="{width}"/>',
            f'<meta property="og:video:height" content="{height}"/>',
            *([f'<meta property="og:image" content="{escape(public_cdn(thumbnail))}"/>'] if thumbnail else []),
        ])
    reaction_str = Utils.format_reactions_str(post.likes, post.comments, post.shares, post.top_reaction_ids)
    post_date = Utils.timestamp_to_str(post.date)
    url = escape(quote(post.url))

    return Utils.prettify(f'''<!DOCTYPE html>
        <html lang="">
        <head>
            <title>{get_credit()}</title>
            <meta charset="UTF-8"/>
            <meta property="og:title" content="{escape(post.author_name)}"/>
            <meta property="og:description" content="{escape(post.text[:1024])}"/>
            <meta property="og:site_name" content="{get_credit()}\n{post_date}\n{escape(reaction_str)}"/>
            <meta property="og:url" content="{url}"/>
            <meta property="og:video:type" content="video/mp4"/>
            <meta property="twitter:player:stream:content_type" content="video/mp4"/>

            {video_meta_tags}

            <link rel="canonical" href="{url}"/>
            <meta http-equiv="refresh" content="0;url={url}"/>
            <meta name="twitter:card" content="player"/>
            <meta name="theme-color" content="#0866ff"/>
        </head>
        </html>''')


def format_full_post_embed(post: ParsedPost) -> str:
    if post.video_links:
        return format_reel_post_embed(post)
    image_counter = '\ncontains 4+ images' if len(post.image_links) > 4 else ''
    hints = media_hints(post.image_links[:4])
    image_meta_tags = '\n'.join([
        f'<meta property="og:image" content="{escape(public_cdn(iu))}"/>'
        + (f'\n<meta property="og:image:width" content="{hints[iu][0]}"/>'
           f'\n<meta property="og:image:height" content="{hints[iu][1]}"/>' if iu in hints else '')
        for iu in post.image_links[:4]
    ])
    post_date = Utils.timestamp_to_str(post.date)
    reaction_str = Utils.format_reactions_str(post.likes, post.comments, post.shares, post.top_reaction_ids)
    url = escape(quote(post.url))

    return Utils.prettify(f'''<!DOCTYPE html>
        <html lang="">
        <head>
            <title>{get_credit()}</title>
            <meta charset="UTF-8"/>
            <meta property="og:title" content="{escape(post.author_name)}"/>
            <meta property="og:description" content="{escape(post.text[:1024])}"/>
            <meta property="og:site_name" content="{get_credit()}\n{post_date}\n{escape(reaction_str)}{image_counter}"/>
            <meta property="og:url" content="{url}"/>
            {image_meta_tags}
            <link rel="canonical" href="{url}"/>
            <meta http-equiv="refresh" content="0;url={url}"/>
            <meta name="twitter:card" content="summary_large_image"/>
            <meta name="theme-color" content="#0866ff"/>
        </head>
        </html>''')


def format_redirect_page(url: str) -> str:
    script_url = json.dumps(url).replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')
    return Utils.prettify(f'''<!DOCTYPE HTML>
<html lang="en-US">
    <head>
        <meta charset="UTF-8">
        <meta http-equiv="refresh" content="0; url={escape(quote(url))}">
        <script type="text/javascript">
            window.location.href = {script_url}
        </script>
        <title>redirecting...</title>
    </head>
    <body>
    </body>
</html>''')


def normalize_request_path(path: str) -> str:
    parsed = urlparse(path)
    route = parsed.path.strip('/')
    query = parse_qs(parsed.query, keep_blank_values=True)

    def post_page(owner: str, post_id: str) -> str:
        comment_query = {key: query[key] for key in ('comment_id', 'reply_comment_id') if key in query}
        return parsed._replace(path=f'/{owner}/posts/{post_id}',
                               query=urlencode(comment_query, doseq=True)).geturl().lstrip('/')

    share = re.match(r'share/(?:[a-z]/)?[A-Za-z0-9_-]{6,}', route)
    if share and share[0] != route:
        return parsed._replace(path=share[0]).geturl()
    if route == 'story.php':
        owners = query.get('id', [])
        stories = query.get('story_fbid', [])
        if (len(owners) == len(stories) == 1 and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.]*', owners[0])
                and re.fullmatch(r'(?:[0-9]+|pfbid[A-Za-z0-9]+)', stories[0])):
            return post_page(owners[0], stories[0])
    if route == 'watch' and len(query.get('v', [])) == 1:
        video_id = re.fullmatch(r'(?:([0-9]+)[ \t\r\n\f\v/]+|/([0-9]+)/)', query['v'][0])
        if video_id:
            query['v'] = [video_id[1] or video_id[2]]
            return parsed._replace(query=urlencode(query, doseq=True)).geturl()
    if re.fullmatch(r'groups/[^/]+', route) and len(query.get('multi_permalinks', [])) == 1:
        post_id = re.fullmatch(r'([0-9]+)(?:\\|seen)?', query['multi_permalinks'][0])
        if post_id:
            return post_page(route, post_id[1])
    return path


FALLBACK_ERRORS = (NoDataException, ParseException, UpstreamException,
                   KeyError, TypeError, IndexError, ValueError, AttributeError)


def dispatch_post(path: str, share_path: str | None = None) -> ParsedPost:
    parsed = urlparse(path)
    route = parsed.path.lstrip('/')
    video = None
    if CommentParser.get_target(path) is not None:
        chain = [(CommentParser.process_post, path)]
    elif video := re.search(r'(?:^|/)(?:videos/(?:[^/]+/)*?|v/)(\d+)(?:/|$)', route, re.IGNORECASE):
        reel_path = f'reel/{video[1]}' + (f'?{parsed.query}' if parsed.query else '')
        chain = [(ReelsParser.process_post, reel_path), (JsonParser.process_post, path),
                 (VideoWatchParser.process_post, path)]
    elif re.match(r'reel/[^/]', route, re.IGNORECASE):
        chain = [(ReelsParser.process_post, path), (JsonParser.process_post, path)]
    elif re.match(r'photo(?:\.php)?/?$', route, re.IGNORECASE):
        chain = [(SinglePhotoParser.process_post, path), (JsonParser.process_post, path)]
    elif re.match(r'watch(?:/|$)', route, re.IGNORECASE):
        chain = [(VideoWatchParser.process_post, path), (JsonParser.process_post, path)]
    elif is_post_route(path):
        chain = [(JsonParser.process_post, path)]
    else:
        raise UnsupportedRouteException('unsupported route')
    if '3' in parse_qs(parsed.query).get('type', []) and chain[0][0] != CommentParser.process_post:
        chain.insert(0, (PhotocomParser.process_post, path))
    if share_path not in (None, path) and chain[0][0] != CommentParser.process_post:
        chain.append((JsonParser.process_post, share_path))
        if chain[0][0] == ReelsParser.process_post:
            chain.insert(1, (ReelsParser.process_post, share_path))

    errors = []
    partial = None
    for parser, target in chain:
        try:
            post = cffi.parse(parser, target)
        except FALLBACK_ERRORS as e:
            if not isinstance(e, FacebedException):
                cause, e = e, ParseException(f'{type(e).__name__}: {e}')
                e.__cause__ = cause
            errors.append(e)
            continue
        if post.url == BANNED_URL:
            return post
        if not post.author_name or (video and not post.video_links):
            partial = partial or post
            continue
        return post
    if partial:
        return partial
    raise (next((e for e in errors if isinstance(e, NoDataException) and e.reason_code != 'no_data'), None)
           or next((e for e in errors if isinstance(e, ParseException) and e.html), None)
           or errors[0])


def handle_facebook_path(path: str) -> ParsedPost:
    target = CommentParser.get_target(path)
    path = normalize_request_path(path)
    share_path = path if Utils.is_share_path(path) else None
    share_future = _share_pool.submit(Utils.share_sharer, share_path) if share_path else None
    try:
        if share_path:
            path = Utils.resolve_share_link(path)
            if target is not None:
                if CommentParser.get_target(path) not in (None, target):
                    raise NoDataException('share link changed the comment', 'comment_identity_mismatch')
                parsed = urlparse(path)
                query = parse_qs(parsed.query, keep_blank_values=True)
                query['comment_id'] = [target[0]]
                if target[1] is not None:
                    query['reply_comment_id'] = [target[1]]
                path = parsed._replace(query=urlencode(query, doseq=True)).geturl()
        post = dispatch_post(path, share_path)
        if share_future:
            sharer = share_future.result()
            if sharer:
                logging.info(f'{WWWFB}/{share_path} SharedBy {sharer}')
        return post
    finally:
        if share_future and not share_future.done():
            share_future.cancel()


def preview_tags_post(path: str, page: CffiResponse | None) -> ParsedPost | None:
    if page is None or config['banned_users'] or CommentParser.get_target(path):
        return None
    soup = HtmlDoc(page.text)
    if not any(str(route.get('canonicalRouteName', '')).endswith('CometSinglePostRoute')
               for route in JsonParser.get_routes(soup)):
        return None

    url, title, text, image = (soup.metas.get(f'og:{name}', '') for name in ('url', 'title', 'description', 'image'))
    requested = set(JsonParser.get_requested_ids(normalize_request_path(path)))
    if Utils.is_share_path(path):
        requested = JsonParser.get_target_ids(soup, Utils.to_path(str(page.url)))
    if not (title and (text or image) and Utils.is_facebook_url(url)
            and requested & set(JsonParser.get_requested_ids(url))):
        return None
    images = [image] if image and Utils.is_safe_media_url(image) else []
    return ParsedPost(title, text, images, url, -1, 'null', 'null', 'null', [])


def report_payload(path: str, page: CffiResponse | None) -> tuple[bytes | Callable[[], bytes], str]:
    if page is None:
        return b'', ''
    if page.status_code in (301, 302, 303, 307, 308) and Utils.is_auth_path(str(page.url)):
        url = str(page.url)
        return lambda: cffi.login_page(url), report_filename(path, url.encode())
    return page.content, report_filename(path, page.content)


def report_page(title: str, color: str, path: str, detail: str,
                page_bytes: bytes | Callable[[], bytes] = b'', filename: str = ''):
    url = JsonParser.ensure_full_url(path)
    embed = DiscordEmbed(title=title, color=color,
                         description=f'🔗 [`/{path.lstrip("/")}`]({url})\n{detail}'[:4000])
    embed.set_timestamp()
    if callable(page_bytes):
        embed.add_embed_field(name='Attached Payload', value=f'`{filename}`', inline=True)
    elif page_bytes and filename:
        if len(page_bytes) > 7 * 1024 * 1024:
            page_bytes, filename = gzip.compress(page_bytes), f'{filename}.gz'
        embed.add_embed_field(name='Attached Payload', value=f'`{filename}`', inline=True)
        embed.add_embed_field(name='Response Size', value=f'{len(page_bytes)} bytes', inline=True)
    Utils.warn(file_content=page_bytes or None, filename=filename, embed=embed)


def report_filename(path: str, content: bytes) -> str:
    return f'{re.sub(r"[^a-zA-Z0-9]", "_", path)[:60]}_{hashlib.sha256(content).hexdigest()[:12]}.html'


def report_failure(path: str, error: Exception):
    reason = getattr(error, 'reason_code', 'internal_error')
    logging.warning(f'{reason} on {WWWFB}/{path}: {" ".join(str(error).split())}')
    if isinstance(error, NoDataException):
        page = error.upstream_response or cffi.last_response
        detail = f'🚧 `{error.reason_code}` {error}'
        if page is not None:
            detail += f'\nHTTP `{page.status_code}` from {page.url}'
        report_page('Facebook content unavailable or restricted', 'ED4245', path, detail,
                    *report_payload(path, page))
    elif isinstance(error, ParseException):
        logging.error(f'parser bug on /{path}\n{"".join(traceback.format_exception(error))}')
        content = error.html.encode('utf-8') or getattr(cffi.last_response, 'content', b'')
        report_page('embed failure', 'FF0000', path, f'🚩 {error}', content, report_filename(path, content))
    elif not isinstance(error, FacebedException):
        logging.error(f'something broke on /{path}\n{traceback.format_exc()}')


@app.route('/healthz')
def healthz():
    response.content_type = 'application/json'
    response.headers['Cache-Control'] = 'no-store'
    with _embed_cache_lock:
        cache_entries = len(_embed_cache)
    return json.dumps({**service_metrics.snapshot(), 'cache_entries': cache_entries,
                       'reports_queued': Utils._reports.qsize()})


EMBED_CACHE_SECONDS = 900
EMBED_CACHE_ENTRIES = 2000
_embed_cache: OrderedDict = OrderedDict()
_embed_cache_lock = threading.Lock()


def cached_embed(key: str) -> tuple[str, str] | None:
    with _embed_cache_lock:
        entry = _embed_cache.get(key)
        if entry is None or entry[0] < time.monotonic():
            _embed_cache.pop(key, None)
            return None
        return entry[1], entry[2]


def store_embed(key: str, html: str, title: str) -> None:
    with _embed_cache_lock:
        _embed_cache[key] = (time.monotonic() + EMBED_CACHE_SECONDS, html, title)
        _embed_cache.move_to_end(key)
        while len(_embed_cache) > EMBED_CACHE_ENTRIES:
            _embed_cache.popitem(last=False)


@app.route('/<path:path>')
def index(path: str):
    dump_requested = bool(re.search(r'(?:^|/)dump/?$', path, re.IGNORECASE))
    path = re.sub(r'(?:^|/)dump/?$', '', path, flags=re.IGNORECASE).rstrip('/')
    if request.query_string:
        path = f'{path}?{request.query_string}'

    response.headers['Vary'] = 'User-Agent'
    response.headers['Cache-Control'] = 'no-store'
    if not crawleruseragents.is_crawler(request.headers.get('User-Agent', ''), case_sensitive=False):
        response.status = 302
        response.headers['Location'] = f'{WWWFB}/{path}'
        return format_redirect_page(f'{WWWFB}/{path}')

    cached = None if dump_requested else cached_embed(path)
    if cached:
        result, request.environ['facebed.post_title'] = cached
        response.headers['Cache-Control'] = 'public, max-age=900'
        service_metrics.record(cached=True)
        return result

    started = time.perf_counter()
    failure = None
    with cffi.request_scope(whole_page=dump_requested), Jq.memo():
        try:
            post = handle_facebook_path(path)
            result = format_full_post_embed(post)
            response.headers['Cache-Control'] = 'public, max-age=900'
            request.environ['facebed.post_title'] = post.author_name
            failure = ''
        except UnsupportedRouteException as e:
            report_failure(path, e)
            result = format_error_message_embed(f'{WWWFB}/{path}')
        except Exception as e:
            failure = getattr(e, 'reason_code', 'internal_error')
            report_failure(path, e)
            result = format_error_message_embed(f'{WWWFB}/{path}')
            if isinstance(e, NoDataException):
                try:
                    post = preview_tags_post(path, e.upstream_response or cffi.last_response)
                    if post:
                        result = format_full_post_embed(post)
                        response.headers['Cache-Control'] = 'public, max-age=900'
                        request.environ['facebed.post_title'] = post.author_name
                        failure = ''
                except Exception:
                    logging.warning(f"couldn't preview /{path}\n{traceback.format_exc()}")

        if failure is not None:
            service_metrics.record(failure, time.perf_counter() - started)

        if not dump_requested and response.headers['Cache-Control'].startswith('public'):
            store_embed(path, result, request.environ.get('facebed.post_title', ''))
        if dump_requested:
            response.headers['Cache-Control'] = 'no-store'
            page = cffi.last_response
            if page is not None:
                report_page('manual dump report', '3498DB', path,
                            f'📋 Manual dump requested by user\nHTTP `{page.status_code}` from {page.url}',
                            *report_payload(path, page))
    return result


@app.route('/favicon.ico')
def favicon():
    return static_file('favicon.ico', root=str(ASSETS_DIR))


@app.route('/banner.png')
def banner():
    return static_file('banner.png', root=str(ASSETS_DIR))


@app.route('/')
def root():
    return (ASSETS_DIR / 'index.html').read_text(encoding='utf-8').replace('{|CREDIT|}', get_credit())


def log_to_logger(fn):
    @wraps(fn)
    def _log_to_logger(*argsz, **kwargs):
        started = time.perf_counter()
        actual_response = fn(*argsz, **kwargs)
        title = ' '.join(unescape(request.environ.get('facebed.post_title', '')).split())
        logging.info('%s %s %s %s %.2fs%s', request.remote_addr, request.method, request.url,
                     response.status, time.perf_counter() - started, f' {title}' if title else '')
        return actual_response

    return _log_to_logger


def limit_memory_arenas():
    try:
        ctypes.CDLL(None).mallopt(-8, 2)
    except (OSError, AttributeError):
        pass


def main():
    global config

    parser = argparse.ArgumentParser(description='Facebook embed server')
    parser.add_argument('-c', '--config', type=str, help='config yaml file path')
    args = parser.parse_args()

    if args.config:
        if not os.path.isfile(args.config):
            logging.error(f'config file {args.config} not found or is not a file')
            exit(1)
        if not os.access(args.config, os.R_OK):
            logging.error(f'config file {args.config} not readable')
            exit(1)

        with open(args.config, 'r', encoding='utf-8') as f:
            config = yaml.safe_load(f)
        for dk in default_config:
            if dk not in config:
                config[dk] = default_config[dk]
        for k in config:
            if k not in default_config or type(config[k]) != type(default_config[k]):
                logging.error(f'invalid config entry {k}')
                exit(1)
    else:
        config = default_config

    config['banned_users'] = [str(user_id) for user_id in config['banned_users']]

    if config['timezone'] < -12 or config['timezone'] > 14:
        logging.critical('invalid timezone offset')
        exit(1)

    if sys.version_info.minor < 12:
        logging.error('python 3.12+ required, see https://docs.python.org/3.12/whatsnew/3.12.html#pep-701-syntactic-formalization-of-f-strings')
        exit(1)

    logging.info(f'listening on {config["host"]}:{config["port"]}')
    app.install(log_to_logger)
    limit_memory_arenas()
    app.run(host=config['host'], port=config['port'], quiet=True, server='waitress', threads=16,
            clear_untrusted_proxy_headers=False)


if __name__ == '__main__':
    main()
