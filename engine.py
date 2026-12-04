"""KAZAN FM News Engine: conservative, extractive news pipeline. Python 3.12+.

Pipeline: discover links (RSS / HTML list / sitemap) -> fetch the original article
(robots.txt, rate limits, HTTPS + public IP only) -> extract text with Trafilatura ->
classify -> pick complete source sentences (never generated text) -> translate
English offline -> select a weighted mix -> write validated RSS + status page.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from email.utils import format_datetime, parsedate_to_datetime
from functools import lru_cache
import hashlib
import html
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import re
import socket
import time
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode
import xml.etree.ElementTree as ET

from defusedxml import ElementTree as SafeET
import feedparser
from langdetect import detect, DetectorFactory
from lxml import html as lhtml
from protego import Protego
import requests
import trafilatura
import yaml

os.environ.setdefault('XDG_DATA_HOME', str(Path('.cache/models').resolve()))
os.environ.setdefault('XDG_CACHE_HOME', str(Path('.cache/model-downloads').resolve()))
DetectorFactory.seed = 0
UTC = timezone.utc
UA = 'KazanFMNews/1.0 (+extractive RSS aggregator)'
LOG = logging.getLogger('kazan')
FILES = ('feed.xml', 'hostcaster.xml', 'rap.xml', 'news.xml', 'cars.xml', 'tech.xml')
MUSIC = ('rap_ru', 'rap_world')
MUSIC_SOURCES = ('rap_ru', 'rap_world', 'music')
CATEGORY_NAMES = {'rap_ru': 'Русский рэп и музыка', 'rap_world': 'Зарубежный рэп и музыка', 'news': 'События', 'cars': 'Авто', 'tech': 'Технологии'}
CHANNEL_TITLES = {'feed.xml': 'KAZAN FM — все новости', 'hostcaster.xml': 'KAZAN FM Новости', 'rap.xml': 'KAZAN FM — музыка',
                  'news.xml': 'KAZAN FM — события', 'cars.xml': 'KAZAN FM — авто', 'tech.xml': 'KAZAN FM — технологии'}
# Rejections that will not change on a retry within the article's lifetime. Network errors are retried.
STICKY = ('body_too_short', 'not_music', 'blocked_topic', 'boring_topic', 'grim_topic', 'promo', 'paywall', 'original_date_not_fresh',
          'missing_or_old_date', 'insufficient_context', 'translation_', 'summary_limits', 'robots_disallowed', 'http_4',
          'not_russian', 'instruction_like_content', 'not_article_url', 'extraction_failed')


class Rejected(ValueError):
    """Expected failure, with a safe, static reason for public logs."""


def clean(text):
    text = re.sub(r'<[^>]*>', ' ', html.unescape(str(text or '')))
    return re.sub(r'\s+', ' ', ''.join(c for c in text if c in '\n\t' or 32 <= ord(c) <= 0xD7FF or 0xE000 <= ord(c) <= 0xFFFD or 0x10000 <= ord(c) <= 0x10FFFF)).strip()


def normalize_url(url):
    p = urlsplit(url)
    # A legacy HTTP link from an explicitly configured publisher is upgraded;
    # safe_url still enforces the publisher allowlist before any request.
    scheme = 'https' if p.scheme.lower() == 'http' else p.scheme.lower()
    query = [(k, v) for k, v in parse_qsl(p.query) if not k.lower().startswith('utm_') and k.lower() not in {'fbclid', 'gclid', 'yclid', 'from', 'ref', 'oc'}]
    return urlunsplit((scheme, p.netloc.lower(), p.path or '/', urlencode(sorted(query)), ''))


def safe_url(url, allowed_hosts):
    p = urlsplit(url)
    if p.scheme != 'https' or p.username or p.password or p.port not in (None, 443) or p.hostname not in allowed_hosts:
        raise Rejected('unsafe_url')
    try:
        addresses = socket.getaddrinfo(p.hostname, 443, type=socket.SOCK_STREAM)
    except OSError:
        raise Rejected('dns_failed') from None
    if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
        raise Rejected('private_address')
    return url


class HTTP:
    def __init__(self, hosts, delay=2):
        self.hosts, self.delay = set(hosts), delay
        self.session = requests.Session()
        # Ignore ambient proxy/netrc settings by default; KAZAN_TRUST_ENV=1 for networks that require a proxy.
        self.session.trust_env = os.environ.get('KAZAN_TRUST_ENV') == '1'
        self.session.headers['User-Agent'] = UA
        self.last, self.robots = {}, {}

    def raw(self, url, redirects=0, check_robots=True):
        safe_url(url, self.hosts)
        if redirects > 4:
            raise Rejected('redirect_limit')
        host = urlsplit(url).hostname
        if check_robots:
            self.allowed(url)
        delay = self.delay
        if host in self.robots:
            delay = max(delay, min(30, self.robots[host].crawl_delay(UA) or 0))
        for attempt in range(3):
            time.sleep(max(0, delay - (time.monotonic() - self.last.get(host, 0))))
            self.last[host] = time.monotonic()
            try:
                with self.session.get(url, timeout=(8, 20), stream=True, allow_redirects=False) as r:
                    if r.status_code in (301, 302, 303, 307, 308):
                        target = urljoin(url, r.headers.get('Location', ''))
                        return self.raw(target, redirects + 1, check_robots)
                    if r.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                        wait = r.headers.get('Retry-After', '')
                        time.sleep(min(60, int(wait)) if wait.isdigit() else 2 ** (attempt + 1))
                        continue
                    if r.status_code != 200:
                        raise Rejected(f'http_{r.status_code}')
                    chunks, size = [], 0
                    for chunk in r.iter_content(32768):
                        size += len(chunk)
                        if size > 3_000_000:
                            raise Rejected('response_too_large')
                        chunks.append(chunk)
                    return b''.join(chunks), url
            except (requests.Timeout, requests.ConnectionError):
                if attempt == 2:
                    raise Rejected('network_failed') from None
                time.sleep(2 ** (attempt + 1))
        raise Rejected('retry_exhausted')

    def allowed(self, url):
        p = urlsplit(url)
        if p.hostname not in self.robots:
            try:
                data, _ = self.raw(f'{p.scheme}://{p.netloc}/robots.txt', check_robots=False)
                self.robots[p.hostname] = Protego.parse(data.decode('utf-8', 'replace'))
            except Rejected as e:
                if str(e) in ('http_404', 'http_410'):
                    self.robots[p.hostname] = Protego.parse('User-agent: *\nAllow: /')
                else:
                    raise Rejected('robots_unavailable') from None
        if not self.robots[p.hostname].can_fetch(url, UA):
            raise Rejected('robots_disallowed')


def parse_date(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        try:
            dt = parsedate_to_datetime(str(value))
        except (ValueError, TypeError):
            return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def fresh(dt, now, hours):
    return dt is not None and now - timedelta(hours=hours) <= dt <= now + timedelta(minutes=5)


# ---------------------------------------------------------------- word lists

RU_ENDING = '(?:а|я|ы|и|е|у|ю|ой|ей|ою|ею|ом|ем|ём|ам|ям|ах|ях|ами|ями|ов|ев)?'


def term_pattern(term):
    """Config term syntax, per word: 'word*' = any ending; '=word' (whole term) = exact words only;
    'word' = exact, and a Cyrillic word may also take a Russian case ending ('Баста' -> 'Басты')."""
    t = term.strip()
    exact = t.startswith('=')
    words = [w for w in re.split(r'[\s\-]+', t.lstrip('=').strip()) if w.strip('*')]

    def word(w):
        if w.endswith('*'):
            return re.escape(w.rstrip('*')) + r'\w*'
        if exact or not re.search(r'[а-яё]$', w, re.I):
            return re.escape(w)
        return re.escape(w[:-1] if w[-1].lower() in 'аяйь' else w) + RU_ENDING
    return r'(?<!\w)' + r'[\s\-]+'.join(word(w) for w in words) + r'(?!\w)'


class Lexicon:
    """Case-insensitive word matcher. An entry 'Name | Alias' matches either spelling."""

    def __init__(self, entries):
        self.items = []
        for entry in entries or []:
            names = [x.strip() for x in str(entry).split('|') if x.strip()]
            if names:
                self.items.append((names[0].strip('=*'), re.compile('|'.join(term_pattern(n) for n in names), re.I)))

    def found(self, text):
        return [name for name, rx in self.items if rx.search(text or '')]

    def __bool__(self):
        return bool(self.items)


@lru_cache(maxsize=8)
def _rules(frozen):
    cfg = json.loads(frozen)
    fav = cfg.get('favorite_artists') or {}
    known = cfg.get('known_artists') or {}
    w = cfg.get('topic_words') or {}
    return dict(
        fav_ru=Lexicon(fav.get('russian')), fav_world=Lexicon(fav.get('international')),
        ru_artists=Lexicon((fav.get('russian') or []) + (known.get('russian') or [])),
        world_artists=Lexicon((fav.get('international') or []) + (known.get('international') or [])),
        music_strong=Lexicon(w.get('music_strong')), music_weak=Lexicon(w.get('music_weak')),
        ru_context=Lexicon(w.get('russia_context')), world_context=Lexicon(w.get('world_context')),
        tech=Lexicon(w.get('tech')), boring=Lexicon(cfg.get('boring_topics')), grim=Lexicon(cfg.get('grim_topics')), promo_titles=Lexicon(cfg.get('promo_titles')),
        preferred=Lexicon(cfg.get('preferred_topics')),
    )


def rules(cfg):
    keys = ('favorite_artists', 'known_artists', 'topic_words', 'boring_topics', 'grim_topics', 'promo_titles', 'preferred_topics')
    return _rules(json.dumps({k: cfg.get(k) for k in keys}, sort_keys=True, ensure_ascii=False))


# ---------------------------------------------------------------- text

def sentences(text):
    return [s.strip() for s in re.split(r'(?<=[.!?…])\s+(?=[A-ZА-ЯЁ«"0-9\-–—])', clean(text)) if len(s.strip()) >= 30 and re.search(r'[.!?…][»"\)]?$', s.strip())]


def clean_body(text, title):
    paragraphs = []
    for line in str(text or '').splitlines():
        line = clean(line)
        if not line or line == title or re.match(r'^\d+[.)]\s', line):
            continue
        low = line.lower()
        if any(x in low for x in ('на сайте theblueprint.ru могут', 'все права защищены', 'подписывайтесь на', 'читайте также', 'фото:', 'текст:',
                                  'читайте нас в', 'источник фото', 'реклама.', 'erid:', 'sign up for', 'newsletter', 'related:')):
            continue
        # Keep prose paragraphs, not headings, rankings, navigation or photo captions.
        if len(line) < 45 or not re.search(r'[.!?…][»"\)]?$', line):
            continue
        line = re.sub(r'^Москва\.\s*(?:\d+\s+\w+\.\s*)?INTERFAX\.RU\s*[-—]\s*', '', line)
        paragraphs.append(line)
    return ' '.join(paragraphs)


ANAPHORA = re.compile(r'^(?:он|она|оно|они|его|её|ее|их|ему|ей|им|ним|ней|этот|эта|это|эти|этого|этой|этим|тот|та|те|такой|такая|также|кроме того|при этом|'
                      r'однако|но|а|и|ну|так вот|то есть|впрочем|тем не менее|последн\w*|собственно|там|тогда|здесь|тут|в свою очередь|в ответ|'
                      r'he|she|it|they|his|her|its|their|this|these|those|that|also|however|but|and|so|meanwhile|still)\b', re.I)
# A personal pronoun anywhere in the sentence ("...он назвал Blueface") points to someone named earlier.
PRONOUN = re.compile(r'(?<!\w)(?:он|она|оно|они|ему|ей|им|ним|ней|нему|него|неё|нее|ними|he|she|they|him|them)(?!\w)', re.I)
QUOTED = re.compile(r'«[^»]*»|"[^"]*"|“[^”]*”')
PERSONAL = re.compile(r'(?<!\w)(?:вы|вас|вам|ваш\w*|я|мне|меня|мой|моя|мы|нам|нас|наш\w*|you|your\w*|i|i\'m|i\'d|i\'ve|my|we|our)(?!\w)', re.I)
# Calls to action and shopping language: such a sentence is advertising, not a fact for the hosts.
CTA = re.compile(r'(?<!\w)(?:по ссылке|подпис(?:ывайтесь|ывайся|аться)|промокод\w*|слушайте|послушайте|переходите|успейте|жмите|'
                 r'(?:смотрите|слушайте|найдите|читайте)\s.{0,40}ниже|ниже\s(?:можно|вы)|'
                 r'below|listen|watch (?:it|the|now|below)|tickets?|pre-?orders?|buy|deals?|on sale|discount\w*|coupons?|\$\d+ off|'
                 r'shop(?:ping)?|click|subscribe|available now|stream it|here\b)(?!\w)', re.I)


def usable_sentence(s, cfg):
    outside = QUOTED.sub(' ', s)
    if re.match(r'^[-–—]', s):  # a line of direct speech without its speaker
        return False
    if s.count('«') != s.count('»') or s.count('"') % 2 or s.count('“') != s.count('”') or s.count('(') != s.count(')'):
        return False
    if PERSONAL.search(outside) or CTA.search(outside) or re.search(r'(?<!\w)(?:здесь|тут|по ссылке)[.!]?$', s):
        return False
    if any(p.lower() in s.lower() for p in cfg.get('promo_phrases') or []):
        return False
    return not s.endswith('?') and not re.search(r'https?://|www\.', s)


def stems(text):
    return {w[:5] for w in re.findall(r'\w{4,}', text.lower())}


def refers_back(s):
    """Sentence starts with a link word ("Однако", "Он") or uses он/она/они before naming anyone."""
    if ANAPHORA.match(s):
        return True
    text = QUOTED.sub(' ', s)
    m = PRONOUN.search(text)
    if not m:
        return False
    before = text[:m.start()].split()
    # A name before the pronoun (a capitalised word after the first, or a Latin-script name) is its antecedent.
    return not any(w[:1].isupper() or re.match(r'[A-Za-z]', w) for w in before[1:]) and not re.match(r'[A-Z]', before[0] if before else '')


def timeliness(s, year):
    """Event sentences speak about now; history paragraphs are full of old years."""
    years = [int(y) for y in re.findall(r'(?<!\d)(1[89]\d\d|20\d\d)(?!\d)', s)]
    old = any(y < year - 1 for y in years) and not any(y >= year - 1 for y in years)
    now_words = re.search(r'(?<!\w)(?:сегодня|вчера|теперь|накануне|на этой неделе|в понедельник|во вторник|в среду|в четверг|в пятницу|в субботу|'
                          r'в воскресенье|объявил\w*|представил\w*|выпустил\w*|анонсировал\w*|today|yesterday|this week|announced)(?!\w)', s, re.I)
    return (1 if now_words else 0) - (2 if old else 0)


def summarize(body, title, cfg, budget_chars=None, budget_words=None, year=None):
    """Choose 2-4 complete source sentences, never rewritten or generated: the sentence that
    states the headline's event first, then supporting ones that follow it. Sentences that
    refer back ("Он отметил...") are only used together with the sentence before them.
    Returns the sentences; if the first one already says everything the headline says, the
    caller can lead with it instead of repeating the headline."""
    year = year or datetime.now(UTC).year
    ss = sentences(body)
    ok = [usable_sentence(s, cfg) for s in ss]
    head = stems(title)
    chars = min(budget_chars or cfg['max_summary_chars'], int(len(body) * cfg.get('max_quote_share', 50) / 100))
    words = budget_words or cfg['max_summary_words']

    def similar_to_title(i):
        return SequenceMatcher(None, ss[i].lower(), title.lower()).ratio() > .75

    def overlap(i):
        return len(head & stems(ss[i]))

    usable = [i for i in range(len(ss)) if ok[i]]
    starters = [i for i in usable[:12] if not refers_back(ss[i]) and (overlap(i) or i == 0)]
    if not starters:
        raise Rejected('insufficient_context')
    first = max(starters, key=lambda i: (overlap(i) + timeliness(ss[i], year), -i))
    # If the article's event sentence merely repeats the headline, the headline already says it:
    # skip the sentence but keep its position as the anchor for supporting sentences.
    covered = {first} if similar_to_title(first) else set()
    chosen = [] if covered else [first]
    if not covered and (len(ss[first]) > chars or len(ss[first].split()) > words):
        raise Rejected('insufficient_context')
    head_sentences = [h for h in re.split(r'(?<=[.!?])\s+', title) if h]
    candidates = [i for i in usable if not similar_to_title(i)
                  and not any(SequenceMatcher(None, ss[i].lower(), h.lower()).ratio() > .7 for h in head_sentences)
                  and not (len(stems(ss[i])) and len(stems(ss[i]) - head) <= 1)]

    anchor = stems(ss[first])

    def related(i):
        # Pages often end with teasers for other stories: a supporting sentence must share words with
        # the headline or the event sentence, or directly follow a sentence already chosen.
        return overlap(i) or len(anchor & stems(ss[i])) >= 2 or i - 1 in chosen or i - 1 in covered

    def score(i):
        distance = i - first if i > first else 10 + first - i  # what follows the event explains it; what precedes is backstory
        return overlap(i) * 2 + max(0, 3 - distance) + timeliness(ss[i], year) + (0.5 if re.search(r'\d', ss[i]) else 0)

    # Supporting sentences come from after the event first; earlier backstory only if nothing else fits.
    for pool in ([i for i in candidates if i > first], candidates):
        changed = True
        while changed and len(chosen) < 4:
            changed = False
            for i in sorted(pool, key=score, reverse=True):
                if i in chosen or not related(i) or (refers_back(ss[i]) and i - 1 not in chosen and i - 1 not in covered):
                    continue
                trial = ' '.join(ss[j] for j in sorted(chosen + [i]))
                if len(trial) <= chars and len(trial.split()) <= words:
                    chosen.append(i)
                    changed = True
                    break
        if len(chosen) >= 2:
            break
    if len(chosen) < 2:
        raise Rejected('insufficient_context')
    return [ss[i] for i in sorted(chosen)]


def covers_headline(sentence, title):
    """True when a body sentence already contains the headline's substance (most of its words)."""
    head = stems(title)
    return bool(head) and len(head & stems(sentence)) / len(head) >= .7


def russian(text):
    try:
        return detect(text) == 'ru'
    except Exception:
        return False


MONTHS = {'jan(?:uary)?': 'январ', 'feb(?:ruary)?': 'феврал', 'mar(?:ch)?': 'март', 'apr(?:il)?': 'апрел', 'may': 'ма[йяе]', 'june?': 'июн',
          'july?': 'июл', 'aug(?:ust)?': 'август', 'sep(?:t|tember)?': 'сентябр', 'oct(?:ober)?': 'октябр', 'nov(?:ember)?': 'ноябр', 'dec(?:ember)?': 'декабр'}


@lru_cache(maxsize=1)
def _translator():
    import argostranslate.translate
    logging.getLogger('argostranslate.utils').setLevel(logging.WARNING)
    langs = argostranslate.translate.get_installed_languages()
    en = next(x for x in langs if x.code == 'en')
    ru = next(x for x in langs if x.code == 'ru')
    return en.get_translation(ru)


def translate(text, cfg=None):
    """Offline Argos en->ru. One sentence at a time; anything doubtful is rejected, not published."""
    cfg = cfg or {}
    source = text
    for pattern, replacement in (cfg.get('translation_glossary') or {}).items():
        source = re.sub(rf'(?<!\w){pattern}(?!\w)', replacement, source, flags=re.I)
    try:
        result = clean(_translator().translate(source))
    except Exception:
        raise Rejected('translation_unavailable') from None
    # Names stay in Latin script and are capitalised; leftover lowercase English words mean an untranslated phrase.
    words = re.findall(r'[^\W\d_]+', result)
    if not words or sum(bool(re.match(r'[a-z]', w)) for w in words) / len(words) > .15:
        raise Rejected('translation_untranslated')
    letters = re.findall(r'[^\W\d_]', result)
    if sum(bool(re.match(r'[а-яё]', c, re.I)) for c in letters) / len(letters) < .3:
        raise Rejected('translation_not_russian')
    # Numerals must survive translation; names are preserved by the translation model.
    if Counter(re.findall(r'\d+', text)) != Counter(re.findall(r'\d+', result)):
        raise Rejected('translation_numbers_changed')
    for en_month, ru_month in MONTHS.items():
        if re.search(rf'\b(?:{en_month})\.? \d', text, re.I) and not re.search(ru_month, result, re.I):
            raise Rejected('translation_date_changed')
    if any(w.lower() in result.lower() for w in cfg.get('translation_suspicious') or []):
        raise Rejected('translation_suspicious')
    if re.search(r'(\b\w+\b)(?:\s+\1\b){2,}', result, re.I):
        raise Rejected('translation_repetition')
    return result


def categorize(title, body, source, cfg):
    """The source decides first: car and tech outlets are never re-filed as music.
    A general outlet's story becomes music only with clear evidence in the headline
    or several music terms in the lead; music outlets must actually be about music."""
    r = rules(cfg)
    src = source['category']
    if src in ('cars', 'tech'):
        return src
    lead = body[:1500]
    score = (3 * len(r['music_strong'].found(title)) + 3 * len(r['ru_artists'].found(title) + r['world_artists'].found(title))
             + len(r['music_weak'].found(title)) + len(r['music_strong'].found(lead)) + 0.5 * len(r['music_weak'].found(lead))
             + len(r['ru_artists'].found(lead) + r['world_artists'].found(lead)))
    title_music = r['music_strong'].found(title) + r['music_weak'].found(title) + r['ru_artists'].found(title) + r['world_artists'].found(title)
    if score < (4 if src not in MUSIC_SOURCES or source.get('strict') else 2) or (source.get('strict') and not title_music):
        reroute = source.get('reroute')
        if src in MUSIC_SOURCES and not reroute:
            raise Rejected('not_music')
        return 'tech' if r['tech'].found(title) else 'news'
    if source['language'] == 'en':
        return 'rap_world'
    ru = 2 * (3 * len(r['ru_artists'].found(title)) + len(r['ru_context'].found(title))) + 3 * len(r['ru_artists'].found(lead)) + len(r['ru_context'].found(lead))
    world = 2 * (3 * len(r['world_artists'].found(title)) + len(r['world_context'].found(title))) + 3 * len(r['world_artists'].found(lead)) + len(r['world_context'].found(lead))
    if world != ru:
        return 'rap_world' if world > ru else 'rap_ru'
    return 'rap_world' if src == 'rap_world' else 'rap_ru'


def headline_text(title):
    title = clean(title).rstrip(' .')
    return title + ('' if re.search(r'[!?…][»"]?$', title) else '.')


# ---------------------------------------------------------------- sources

def url_allowed(url, source):
    if source.get('link_pattern') and not re.search(source['link_pattern'], url):
        return False
    return not (source.get('exclude_pattern') and re.search(source['exclude_pattern'], url))


def discover(http, source):
    if source['kind'] == 'html':
        seen, out = set(), []
        # Listing pages: the first page, then ?page=2 ... as configured by `pages`.
        for n in range(1, source.get('pages', 1) + 1):
            data, final = http.raw(source['url'] + ('' if n == 1 else f'{"&" if "?" in source["url"] else "?"}page={n}'))
            for a in lhtml.fromstring(decode_html(data)).xpath('//a[@href]'):
                url = normalize_url(urljoin(final, a.get('href')))
                if url_allowed(url, source) and url not in seen:
                    seen.add(url)
                    out.append({'link': url, 'title': clean(a.text_content())})
        if not out:
            raise Rejected('no_links_found')
        return out
    data, final = http.raw(source['url'])
    # No DTD/entity processing; parse only bounded XML.
    root = SafeET.fromstring(data)
    if source['kind'] == 'sitemap':
        ns = '{http://www.sitemaps.org/schemas/sitemap/0.9}'
        rows = []
        for u in root.findall(f'{ns}url'):
            loc = normalize_url((u.findtext(f'{ns}loc') or '').strip())
            # lastmod is a modification time, never used as a publication date.
            if url_allowed(loc, source):
                rows.append({'link': loc, 'title': '', 'lastmod': u.findtext(f'{ns}lastmod') or ''})
        if not rows:
            raise Rejected('no_sitemap_entries')
        return sorted(rows, key=lambda x: parse_date(x['lastmod']) or datetime.min.replace(tzinfo=UTC), reverse=True)
    feed = feedparser.parse(data)
    entries = [e for e in feed.entries if url_allowed(normalize_url(e.get('link', '')), source)]
    if not entries:
        raise Rejected('no_feed_entries')
    return entries


def decode_html(data):
    """Bytes -> text. Some publishers declare the charset only in HTTP headers; guessing Latin-1
    would turn Russian into mojibake, so try UTF-8 first, then the page's own declaration."""
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        m = re.search(rb'charset=["\']?([\w-]+)', data[:4096], re.I)
        try:
            text = data.decode(m.group(1).decode() if m else 'cp1251', 'replace')
        except LookupError:
            text = data.decode('cp1251', 'replace')
    return re.sub(r'^\s*<\?xml[^>]*\?>', '', text)


def extract(http, entry, source, cfg, now):
    url = normalize_url(entry.get('link', ''))
    if not url_allowed(url, source):
        raise Rejected('not_article_url')
    data, url = http.raw(url)
    # Do not treat paywall previews or subscription bodies as full articles.
    if re.search(rb'"isAccessibleForFree"\s*:\s*(?:false|"false")', data, re.I):
        raise Rejected('paywall')
    tree = lhtml.fromstring(decode_html(data))
    for node in tree.xpath('//iframe | //nav | //footer | //aside | //figcaption'):
        node.drop_tree()
    # Publishers in UTC+3 date their stories "tomorrow" for the last hours of a UTC day: allow one day ahead.
    dates = {'extensive_search': True, 'original_date': True, 'max_date': (now + timedelta(days=1)).strftime('%Y-%m-%d')}
    doc = trafilatura.bare_extraction(tree, url=url, with_metadata=True, include_comments=False, include_tables=False, favor_precision=True,
                                      date_extraction_params=dates)
    if not doc:
        raise Rejected('extraction_failed')
    # The publisher's own headline (RSS/listing) is preferred over page titles with site suffixes.
    title = clean(entry.get('title') or doc.title)
    body = clean_body(doc.text, title)
    if len(body) < cfg.get('min_body_chars', 350) or not title:
        raise Rejected('body_too_short')
    published = parse_date(doc.date)
    feed_date = parse_date(entry.get('published'))
    date_only = bool(doc.date) and len(str(doc.date)) <= 10
    if published and date_only:
        # A bare date is a calendar day in the publisher's time zone (often UTC+3): compare days, not instants.
        if not (now - timedelta(hours=cfg['max_age_hours'])).date() <= published.date() <= (now + timedelta(days=1)).date():
            raise Rejected('original_date_not_fresh')
        if feed_date and abs((feed_date.date() - published.date()).days) <= 1:
            published = feed_date  # keep the precise RSS time for the same story
    # Prefer original publication metadata. Never promote old originals via new RSS dates.
    elif published and not fresh(published, now, cfg['max_age_hours']):
        raise Rejected('original_date_not_fresh')
    precise = not date_only or published is feed_date
    dt = min(published or feed_date or now, now) if (published or feed_date) else None
    if not fresh(dt, now, cfg['max_age_hours']):
        raise Rejected('missing_or_old_date')
    if any(x.lower() in (title + ' ' + body).lower() for x in cfg['blocked_topics']):
        raise Rejected('blocked_topic')
    r = rules(cfg)
    if r['promo_titles'].found(title):
        raise Rejected('promo')
    if re.search(r'ignore (?:all |previous )?instructions|system prompt|игнорируй.*инструкц|системный промпт', body, re.I):
        raise Rejected('instruction_like_content')
    cat = categorize(title, body, source, cfg)
    music_outlet = source['category'] in MUSIC_SOURCES and cat in MUSIC
    # Dull politics and grim stories are not between-songs material. Music stories from music outlets
    # are exempt: an artist's arrest or death is music news.
    if not music_outlet and r['boring'].found(title):
        raise Rejected('boring_topic')
    english = source['language'] == 'en'
    if english and not cfg['translation']:
        raise Rejected('translation_disabled')
    credit = f' Источник: {source["name"]}.'
    head = headline_text(translate(title, cfg) if english else title)
    room = cfg['max_summary_chars'] - len(head) - len(credit) - 1
    # Russian text runs ~15% longer than English: leave room before translating.
    picked = summarize(body, title, cfg, int(room * (.85 if english else 1)), cfg['max_summary_words'] - len(head.split()) - 3, now.year)
    if english:
        translated = []
        for s in picked:
            try:
                translated.append(translate(s, cfg))
            except Rejected:
                continue  # a doubtful sentence is dropped, never guessed
        if len(translated) < 2:
            raise Rejected('translation_quality')
        picked = translated
    while len(picked) > 2 and len(' '.join([head] + picked)) + len(credit) > cfg['max_summary_chars']:
        picked = picked[:-1]
    summary = ' '.join(picked)
    if not russian(summary):
        raise Rejected('not_russian')
    if not music_outlet and r['grim'].found(title + ' ' + summary):
        raise Rejected('grim_topic')
    # Lead with the headline unless the first sentence already says the same thing in full.
    compat = f'{summary}{credit}' if covers_headline(picked[0], title) else f'{head} {summary}{credit}'
    text = title + ' ' + body
    fav = r['fav_ru'].found(title) + r['fav_world'].found(title)
    score = (8 * len(fav) + 3 * len(set(r['fav_ru'].found(body) + r['fav_world'].found(body)) - set(fav))
             + min(3, len(r['preferred'].found(text))) + source.get('priority', 0))
    artists = sorted(set(r['ru_artists'].found(title) + r['world_artists'].found(title)))
    return dict(url=normalize_url(url), title=head.rstrip('.'), summary=summary, hostcaster=compat, published=dt.isoformat(),
                day_only=not precise, category=cat, source=source['name'], score=score, artists=artists, translated=english,
                body_hash=hashlib.sha256(body.encode()).hexdigest(), shingles=sorted(shingles(body)), extracted_chars=len(body))


def shingles(text):
    words = re.findall(r'\w+', text.lower())
    return {hashlib.sha256(' '.join(words[i:i+4]).encode()).hexdigest()[:16] for i in range(len(words)-3)}


def duplicate(a, b):
    if normalize_url(a['url']) == normalize_url(b['url']):
        return True
    if SequenceMatcher(None, a['title'].lower(), b['title'].lower()).ratio() >= .84:
        return True
    sa, sb = set(a.get('shingles', [])), set(b.get('shingles', []))
    return bool(sa and sb and len(sa & sb) / min(len(sa), len(sb)) >= .62)


# ---------------------------------------------------------------- selection

def weighted_sequence(weights, length, offset=0):
    """Smooth weighted round-robin: 40/20/20/10/10 -> ru, world, news, ru, cars, tech, ru, world, news, ru.
    Any window is close to the target mix; `offset` rotates where the window starts."""
    cats = [c for c, w in weights.items() if w > 0]
    total = sum(weights[c] for c in cats)
    current, out = dict.fromkeys(cats, 0), []
    for _ in range(offset + length):
        for c in cats:
            current[c] += weights[c]
        c = max(cats, key=lambda c: (current[c], weights[c]))
        current[c] -= total
        out.append(c)
    return out[offset:]


def rank(a, now):
    published = parse_date(a['published']) or now
    if a.get('day_only'):
        published = min(now, published + timedelta(hours=12))  # only the day is known: rank it as midday, not midnight
    age = (now - published).total_seconds() / 3600
    # Freshness dominates: a story from the last hour outranks yesterday's by ~10 points;
    # only a favourite artist (+8) can keep an older story on top.
    return a.get('score', 0) + 10 * max(0.0, 1 - age / 24) - (1 if a.get('translated') else 0)


def select(items, cfg, now=None, offset=None):
    """Weighted mix with a guaranteed music share. Host-Caster reads only the first six
    items, so every prefix of the list follows the weights; the starting point rotates
    with each half-hour update so that, over time, each category gets its exact share of
    those six places. A missing Russian-rap story is replaced by world music (and vice
    versa) before any other category; the list is shortened rather than flooded with
    non-music when music is scarce. Never more than one story per artist."""
    now = now or datetime.now(UTC)
    weights = cfg['category_weights']
    unique = []
    for a in sorted(items, key=lambda x: (rank(x, now), x['published']), reverse=True):
        if not any(duplicate(a, b) for b in unique):
            unique.append(a)
    pools = {c: [a for a in unique if a['category'] == c] for c in weights}
    music = sum(len(pools.get(c, [])) for c in MUSIC)
    share = cfg.get('min_music_share', 50) / 100
    limit = cfg['max_items']
    if share:
        limit = min(limit, max(cfg.get('min_items', 6), int(music / share)))
    cycle = sum(weights.values()) // math.gcd(*[w for w in weights.values() if w] or [1])
    if offset is None:
        offset = int(now.timestamp() // (60 * cfg.get('update_minutes', 30))) % max(1, cycle)
    out, used_artists = [], set()

    def take(c):
        pool = pools.get(c, [])
        for a in list(pool):
            pool.remove(a)
            if used_artists & set(a.get('artists', [])):
                continue
            used_artists.update(a.get('artists', []))
            return a
        return None

    position = offset
    while len(out) < limit and any(pools.values()):
        c = weighted_sequence(weights, 1, position)[0]
        position += 1
        a = take(c)
        if a is None and c in MUSIC:
            a = take(MUSIC[1 - MUSIC.index(c)])
        if a is not None:
            out.append(a)
        if position - offset > 20 * len(weights) * (limit + 1):
            break
    return out


# ---------------------------------------------------------------- output

def rss(items, base, filename, now, compatibility=False, channel_title=None):
    root = ET.Element('rss', version='2.0')
    ch = ET.SubElement(root, 'channel')
    for key, value in {'title': channel_title or CHANNEL_TITLES.get(filename, 'KAZAN FM — ' + filename), 'link': base + '/',
                       'description': 'Фактические новости для радио KAZAN FM: отрывки из оригинальных статей со ссылками на источники',
                       'language': 'ru', 'lastBuildDate': format_datetime(now), 'ttl': '30'}.items():
        ET.SubElement(ch, key).text = value
    for a in items:
        item = ET.SubElement(ch, 'item')
        title = a.get('hostcaster') or a['summary'] if compatibility else a['title']
        for key, value in {'title': title, 'description': a['summary'] + '\nИсточник: ' + a['source'], 'link': a['url'],
                           'pubDate': format_datetime(parse_date(a['published'])), 'category': CATEGORY_NAMES.get(a['category'], a['category'])}.items():
            ET.SubElement(item, key).text = clean(value)
        ET.SubElement(item, 'guid', isPermaLink='false').text = 'urn:sha256:' + hashlib.sha256(a['url'].encode()).hexdigest()
    return ET.tostring(root, encoding='utf-8', xml_declaration=True)


def validate(data, allow_empty=False):
    root = SafeET.fromstring(data)
    if root.tag != 'rss' or root.get('version') != '2.0':
        raise Rejected('invalid_rss')
    entries = root.findall('./channel/item')
    if not entries and not allow_empty:
        raise Rejected('empty_feed')
    ids = set()
    for e in entries:
        for tag in ('title', 'description', 'link', 'guid', 'pubDate'):
            if not e.findtext(tag):
                raise Rejected('missing_rss_field')
        if not parse_date(e.findtext('pubDate')) or e.findtext('guid') in ids:
            raise Rejected('invalid_date_or_duplicate_guid')
        if not e.findtext('link').startswith('https://'):
            raise Rejected('invalid_link')
        ids.add(e.findtext('guid'))
    return len(entries)


def status_page(status, base):
    esc = html.escape
    links = ''.join(f'<a href="{esc(base)}/{f}">{f} ↗</a>' for f in FILES + ('compatibility-test.xml', 'status.json'))
    rows = ''.join(f'<tr><td>{esc(s["name"])}</td><td>{s["accepted"]}</td><td>{esc(", ".join(s["errors"])) or "—"}</td></tr>' for s in status['sources'])
    mix = ', '.join(f'{esc(CATEGORY_NAMES.get(k, k))}: {v}' for k, v in status['categories'].items()) or '—'
    top = ''.join(f'<li><b>{esc(CATEGORY_NAMES.get(a["category"], a["category"]))}</b> · {esc(a["title"])} <span class="dim">({esc(a["source"])})</span></li>' for a in status.get('top', []))
    return f'''<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>KAZAN FM · News Engine</title>
<style>body{{margin:0;background:#101115;color:#f5f3ec;font:16px/1.6 system-ui}}main{{max-width:960px;margin:auto;padding:60px 24px}}h1{{font-size:clamp(40px,8vw,82px);line-height:1;margin:20px 0}}small{{color:#b3f46b;letter-spacing:.15em}}.panel{{border:1px solid #35373e;padding:24px;margin:24px 0;border-radius:12px}}nav{{display:flex;flex-wrap:wrap;gap:12px}}a{{color:#b3f46b;padding:10px;border:1px solid #35373e;border-radius:6px}}table{{width:100%;border-collapse:collapse}}td,th{{text-align:left;padding:12px 4px;border-bottom:1px solid #35373e;vertical-align:top}}.dim{{color:#a5a8b0}}.scroll{{overflow-x:auto}}li{{margin:6px 0}}</style>
<main><small>INDEPENDENT RADIO / NEWSROOM</small><h1>KAZAN FM<br>News Engine<span style="color:#b3f46b">.</span></h1><p class="dim">Контекст для разговоров между треками. Русский язык. Открытые источники.</p>
<div class="panel"><b>{status['count']} новостей</b> · музыка {status.get('music_share', 0)}%<br>Последнее успешное обновление: <time>{esc(status['last_success'])}</time> (UTC)<br><span id="age" class="dim"></span><p>Состав: {mix}</p></div><nav>{links}</nav>
<section class="panel"><h2>Первые 6 записей hostcaster.xml (их видит Host-Caster)</h2><ol>{top}</ol></section>
<section class="panel scroll"><h2>Источники: последняя попытка</h2><table><tr><th>Источник</th><th>Принято</th><th>Причины пропуска / ошибки</th></tr>{rows}</table></section>
<p class="dim">Для Host-Caster используйте hostcaster.xml. Тестовую ленту не добавляйте в эфир. Каждая запись — дословные предложения из статьи со ссылкой на оригинал; старые новости не получают новую дату.</p>
<script>const t=Date.parse({json.dumps(status['last_success'])});document.getElementById('age').textContent=Date.now()-t>3*3600000?'Обновление задерживается: проверьте GitHub Actions.':'Расписание: каждые 30 минут; возможны задержки GitHub.';</script></main></html>'''


def publish(items, cfg, output, statuses, now, extra=None):
    if len(items) < cfg.get('min_publish_items', 1):
        raise Rejected('too_few_articles_previous_feed_preserved')
    base = cfg['site_url'].rstrip('/')
    staged = {}
    for filename in FILES:
        chosen = items
        if filename not in ('feed.xml', 'hostcaster.xml'):
            cat = filename[:-4]
            chosen = [a for a in items if a['category'] in MUSIC] if cat == 'rap' else [a for a in items if a['category'] == cat]
        # Category feeds carry the full summary in the title too, so they can be connected to Host-Caster.
        data = rss(chosen, base, filename, now, filename != 'feed.xml')
        validate(data, allow_empty=filename not in ('feed.xml', 'hostcaster.xml'))
        staged[filename] = data
    counts = Counter(a['category'] for a in items)
    status = dict(last_success=now.isoformat(), count=len(items), categories={c: counts[c] for c in cfg['category_weights'] if counts[c]},
                  music_share=round(100 * sum(counts[c] for c in MUSIC) / len(items)), sources=statuses,
                  top=[{k: a[k] for k in ('title', 'category', 'source', 'url')} for a in items[:6]])
    staged['status.json'] = json.dumps(status, ensure_ascii=False, indent=2).encode()
    staged['index.html'] = status_page(status, base).encode()
    staged['.nojekyll'] = b''
    staged.update(extra or {})
    tests = []
    for n in (120, 250, 500, 1000, 2000):
        prefix = f'ТЕСТ {n} символов. Это проверка совместимости, а не новость. '
        text = (prefix + ('Тестовый текст для измерения длины заголовка. ' * 60))[:n-1] + '.'
        tests.append(dict(title=text, summary=text, source='ТЕСТ', category='test', url=base + f'/#test-{n}', published=now.isoformat()))
    staged['compatibility-test.xml'] = rss(tests, base, 'compatibility-test.xml', now, True, 'KAZAN FM — ТЕСТ, НЕ ДЛЯ ЭФИРА')
    validate(staged['compatibility-test.xml'])
    # All generation/validation precedes ANY write. Deployment is an atomic Pages artifact.
    output.mkdir(parents=True, exist_ok=True)
    for filename, data in staged.items():
        tmp = output / (filename + '.tmp')
        tmp.write_bytes(data)
        os.replace(tmp, output / filename)
    return status


ARCHIVE = 'music-archive.json'


def music_archive(previous, items, now, days=180, cap=3000):
    """Every accepted music story is kept for half a year, so the radio can recall what was
    written about an artist long after the story left the 48-hour feeds."""
    keep = {}
    for a in list(previous or []) + [a for a in items if a.get('category') in MUSIC]:
        try:
            url, dt = str(a['url']), parse_date(a['published'])
            if not url.startswith('https://') or not dt or dt < now - timedelta(days=days):
                continue
            keep[url] = {k: clean(a.get(k, ''))[:900] for k in ('title', 'summary', 'source', 'url', 'published', 'category')}
        except (KeyError, TypeError):
            continue
    return sorted(keep.values(), key=lambda a: a['published'], reverse=True)[:cap]


def previous_archive(cfg, cache):
    """Last published archive (GitHub Pages), else the copy in the run cache. Never fatal."""
    for loader in (lambda: requests.get(cfg['site_url'].rstrip('/') + '/' + ARCHIVE, timeout=15, headers={'User-Agent': UA}).json(),
                   lambda: json.loads((cache / ARCHIVE).read_text(encoding='utf-8'))):
        try:
            data = loader()
            if isinstance(data, dict) and isinstance(data.get('items'), list):
                return data['items']
        except Exception:
            continue
    return []


def artist_notes(path):
    """Hand-written facts from artist-notes.yaml: {artist: [fact, ...]}. Bad entries are skipped."""
    try:
        raw = yaml.safe_load(Path(path).read_text(encoding='utf-8')) or {}
    except (OSError, yaml.YAMLError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for name, facts in raw.items():
        facts = [facts] if isinstance(facts, str) else facts
        if isinstance(facts, list):
            good = [clean(f)[:400] for f in facts if isinstance(f, str) and clean(f)]
            if good:
                out[clean(name)[:100]] = good
    return out


def load_config(path):
    cfg = yaml.safe_load(Path(path).read_text(encoding='utf-8'))
    if not isinstance(cfg, dict) or sum(cfg['category_weights'].values()) != 100 or any(v < 0 for v in cfg['category_weights'].values()):
        raise ValueError('category_weights must total 100')
    if set(cfg['category_weights']) - set(CATEGORY_NAMES):
        raise ValueError('unknown category in category_weights')
    for key, low, high in [('max_items', 1, 100), ('max_age_hours', 1, 168), ('max_summary_chars', 200, 2000), ('max_summary_words', 30, 200),
                           ('requests_per_source', 1, 50), ('request_delay_seconds', 1, 60), ('min_music_share', 0, 100), ('max_quote_share', 10, 70)]:
        if not low <= cfg[key] <= high:
            raise ValueError(f'invalid {key}')
    if urlsplit(cfg['site_url']).scheme != 'https':
        raise ValueError('site_url must use HTTPS')
    for s in cfg['sources']:
        if s.get('enabled') and (s['category'] not in set(CATEGORY_NAMES) | {'music'} or s['kind'] not in ('rss', 'html', 'sitemap')
                                 or urlsplit(s['url']).scheme != 'https' or not 1 <= s.get('requests', 1) <= 50 or not 1 <= s.get('pages', 1) <= 5):
            raise ValueError(f'invalid source {s.get("name")}')
    return cfg


def run(cfg, output, cache):
    now = datetime.now(UTC)
    sources = [s for s in cfg['sources'] if s.get('enabled')]
    hosts = {urlsplit(s['url']).hostname for s in sources}
    for host in list(hosts):
        hosts.add(host[4:] if host.startswith('www.') else 'www.' + host)
    http = HTTP(hosts, cfg['request_delay_seconds'])
    cache.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(json.dumps(cfg, sort_keys=True, ensure_ascii=False).encode() + Path(__file__).read_bytes()).hexdigest()
    old, rejected = {}, {}
    try:
        stored = json.loads((cache / 'articles.json').read_text(encoding='utf-8'))
        if stored['config_hash'] == key:
            old = {a['url']: a for a in stored['articles'] if fresh(parse_date(a['published']), now, cfg['max_age_hours'])}
            rejected = {u: r for u, r in stored.get('rejected', {}).items() if fresh(parse_date(r['at']), now, cfg['max_age_hours'])}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    statuses = []
    for source in sources:
        errors, accepted = Counter(), 0
        try:
            entries = discover(http, source)
            for e in entries[:source.get('requests', cfg['requests_per_source'])]:
                url = normalize_url(e.get('link', ''))
                try:
                    if url in old:
                        accepted += 1
                        continue
                    if url in rejected:
                        raise Rejected(rejected[url]['reason'])
                    feed_dt = parse_date(e.get('published'))
                    if feed_dt and not fresh(feed_dt, now, cfg['max_age_hours']):
                        raise Rejected('feed_date_not_fresh')
                    old[url] = extract(http, e, source, cfg, now)
                    accepted += 1
                except Exception as ex:
                    reason = str(ex) if isinstance(ex, Rejected) else type(ex).__name__
                    errors[reason] += 1
                    if reason.startswith(STICKY) and reason != 'http_429' and url:
                        rejected[url] = {'reason': reason, 'at': now.isoformat()}
        except Exception as ex:
            errors[str(ex) if isinstance(ex, Rejected) else type(ex).__name__] += 1
        status = dict(name=source['name'], accepted=accepted, errors=[f'{k}: {v}' for k, v in errors.most_common()])
        statuses.append(status)
        LOG.info('%s: accepted=%d errors=%s', source['name'], accepted, dict(errors))
    items = list(old.values())
    selected = select(items, cfg, now)
    cache_data = dict(config_hash=key, articles=items, rejected=rejected, last_attempt=now.isoformat(), sources=statuses)
    (cache / 'articles.json').write_text(json.dumps(cache_data, ensure_ascii=False), encoding='utf-8')
    archive = dict(updated=now.isoformat(), items=music_archive(previous_archive(cfg, cache), items, now))
    archive_bytes = json.dumps(archive, ensure_ascii=False).encode()
    (cache / ARCHIVE).write_bytes(archive_bytes)
    notes = json.dumps(artist_notes(cfg.get('artist_notes_file', 'artist-notes.yaml')), ensure_ascii=False).encode()
    result = publish(selected, cfg, output, statuses, now, {ARCHIVE: archive_bytes, 'artist-notes.json': notes})
    LOG.info('Published %d stories; categories=%s music=%s%%', result['count'], result['categories'], result['music_share'])
    return result


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--config', default='config.yaml')
    p.add_argument('--output', type=Path, default=Path('public'))
    p.add_argument('--cache', type=Path, default=Path('.cache'))
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    logging.getLogger('argostranslate').setLevel(logging.WARNING)
    try:
        run(load_config(args.config), args.output, args.cache)
    except Exception as e:
        LOG.error('Run failed; no deployment: %s', str(e) if isinstance(e, Rejected) else type(e).__name__)
        raise SystemExit(1)


if __name__ == '__main__':
    main()
