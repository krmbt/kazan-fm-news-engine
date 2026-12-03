"""KAZAN FM: conservative, extractive news pipeline. Python 3.12+."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from email.utils import format_datetime, parsedate_to_datetime
import hashlib
import html
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import shutil
import socket
import tempfile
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
    query = [(k, v) for k, v in parse_qsl(p.query) if not k.lower().startswith('utm_') and k.lower() not in {'fbclid','gclid','yclid','from','ref','oc'}]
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
        self.session.trust_env = False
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
            delay = max(delay, self.robots[host].crawl_delay(UA) or 0)
        for attempt in range(3):
            time.sleep(max(0, delay - (time.monotonic() - self.last.get(host, 0))))
            self.last[host] = time.monotonic()
            try:
                with self.session.get(url, timeout=(8, 20), stream=True, allow_redirects=False) as r:
                    if r.status_code in (301, 302, 303, 307, 308):
                        target = urljoin(url, r.headers.get('Location', ''))
                        return self.raw(target, redirects + 1, check_robots)
                    if r.status_code in (429, 500, 502, 503, 504):
                        if attempt < 2:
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


def sentences(text):
    return [s.strip() for s in re.split(r'(?<=[.!?…])\s+(?=[A-ZА-ЯЁ«"0-9])', clean(text)) if len(s.strip()) >= 30 and re.search(r'[.!?…][»"\)]?$', s.strip())]


def clean_body(text, title):
    paragraphs = []
    for line in str(text or '').splitlines():
        line = clean(line)
        if not line or line == title or re.match(r'^\d+[.)]\s', line):
            continue
        if any(x in line.lower() for x in ('на сайте theblueprint.ru могут','все права защищены','подписывайтесь на','читайте также','фото:','текст:')):
            continue
        # Keep prose paragraphs, not headings, rankings, navigation or photo captions.
        if len(line) < 45 or not re.search(r'[.!?…][»"\)]?$', line):
            continue
        line = re.sub(r'^Москва\.\s*(?:\d+\s+\w+\.\s*)?INTERFAX\.RU\s*[-—]\s*', '', line)
        paragraphs.append(line)
    return ' '.join(paragraphs)


def summarize(body, title, cfg):
    # Preserve complete source sentences, ordering and attribution; never generate facts.
    ss = sentences(body)
    terms = set(re.findall(r'\w{4,}', title.lower()))
    ranked = sorted(range(len(ss)), key=lambda i: (i < 2, len(terms & set(re.findall(r'\w{4,}', ss[i].lower()))), -i), reverse=True)
    chosen = []
    # Limit quotation proportion as well as total length. Short articles are skipped.
    budget = min(cfg['max_summary_chars'], int(len(body) * 0.45))
    for i in ranked:
        trial = ' '.join(ss[j] for j in sorted(chosen + [i]))
        if len(trial) <= budget and len(trial.split()) <= cfg['max_summary_words']:
            chosen.append(i)
        if len(chosen) == 5:
            break
    if len(chosen) < 2 or 0 not in chosen:
        raise Rejected('insufficient_context')
    return ' '.join(ss[i] for i in sorted(chosen))


def russian(text):
    try:
        return detect(text) == 'ru'
    except Exception:
        return False


def translate(text):
    try:
        import argostranslate.translate
        logging.getLogger('argostranslate.utils').setLevel(logging.WARNING)
        langs = argostranslate.translate.get_installed_languages()
        en = next(x for x in langs if x.code == 'en')
        ru = next(x for x in langs if x.code == 'ru')
        result = en.get_translation(ru).translate(text)
        if not russian(result):
            raise Rejected('translation_not_russian')
        # Numerals must survive translation; names are preserved by the translation model.
        if Counter(re.findall(r'\d+', text)) != Counter(re.findall(r'\d+', result)):
            raise Rejected('translation_numbers_changed')
        return clean(result)
    except Rejected:
        raise
    except Exception:
        raise Rejected('translation_unavailable') from None


def category(title, body, source, cfg):
    text = (title + ' ' + body[:1200]).lower()
    music = any(x.lower() in text for x in cfg['music_keywords'] + cfg['favorite_artists'])
    if music:
        world = source['language'] == 'en' or any(x.lower() in text for x in cfg['international_artists'] + cfg['international_keywords'])
        return 'rap_world' if world else 'rap_ru'
    if source['category'].startswith('rap'):
        raise Rejected('not_music')
    return source['category']


def discover(http, source):
    data, final = http.raw(source['url'])
    if source['kind'] == 'html':
        doc = lhtml.fromstring(data)
        seen, out = set(), []
        for a in doc.xpath('//a[@href]'):
            url = normalize_url(urljoin(final, a.get('href')))
            if re.match(source['link_pattern'], url) and url not in seen:
                seen.add(url)
                out.append({'link': url, 'title': clean(a.text_content())})
        return out
    # No DTD/entity processing; parse only bounded XML.
    SafeET.fromstring(data)
    feed = feedparser.parse(data)
    if not feed.entries:
        raise Rejected('no_feed_entries')
    return feed.entries


def extract(http, entry, source, cfg, now):
    url = normalize_url(entry.get('link', ''))
    data, url = http.raw(url)
    # Do not treat paywall previews or subscription bodies as full articles.
    if re.search(rb'"isAccessibleForFree"\s*:\s*(?:false|"false")', data, re.I):
        raise Rejected('paywall')
    tree = lhtml.fromstring(data)
    for node in tree.xpath('//iframe | //nav | //footer | //aside'):
        node.drop_tree()
    doc = trafilatura.bare_extraction(tree, url=url, with_metadata=True, include_comments=False, include_tables=False, favor_precision=True)
    if not doc:
        raise Rejected('extraction_failed')
    title = clean(doc.title or entry.get('title'))
    body = clean_body(doc.text, title)
    if len(body) < 450 or not title:
        raise Rejected('body_too_short')
    published = parse_date(doc.date)
    feed_date = parse_date(entry.get('published'))
    # Prefer original publication metadata. Never promote old originals via new RSS dates.
    if published and not fresh(published, now, cfg['max_age_hours']):
        raise Rejected('original_date_not_fresh')
    dt = published or feed_date
    if published and feed_date and published.date() == feed_date.date():
        dt = feed_date  # Preserve precise RSS time when article metadata is date-only.
    if not fresh(dt, now, cfg['max_age_hours']):
        raise Rejected('missing_or_old_date')
    if any(x.lower() in (title + ' ' + body).lower() for x in cfg['blocked_topics']):
        raise Rejected('blocked_topic')
    if re.search(r'ignore (?:all |previous )?instructions|system prompt|игнорируй.*инструкц|системный промпт', body, re.I):
        raise Rejected('instruction_like_content')
    cat = category(title, body, source, cfg)
    summary = summarize(body, title, cfg)
    if source['language'] == 'en':
        if not cfg['translation']:
            raise Rejected('translation_disabled')
        title, summary = translate(title), translate(summary)
    if not russian(summary):
        raise Rejected('not_russian')
    if len(summary) > cfg['max_summary_chars'] or len(summary.split()) > cfg['max_summary_words'] or len(sentences(summary)) < 2:
        raise Rejected('summary_limits')
    score = sum(5 for x in cfg['favorite_artists'] if x.lower() in body.lower()) + sum(1 for x in cfg['preferred_topics'] if x.lower() in (title + ' ' + body).lower())
    return dict(url=normalize_url(url), title=title, summary=summary, published=dt.isoformat(), category=cat, source=source['name'], score=score, body_hash=hashlib.sha256(body.encode()).hexdigest(), shingles=sorted(shingles(body)), extracted_chars=len(body))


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


def select(items, cfg):
    unique = []
    for a in sorted(items, key=lambda x: (x['score'], x['published']), reverse=True):
        if not any(duplicate(a, b) for b in unique):
            unique.append(a)
    pools = {c: [a for a in unique if a['category'] == c] for c in cfg['category_weights']}
    music_weight = sum(w for c,w in cfg['category_weights'].items() if c.startswith('rap'))
    music_count = sum(len(v) for c,v in pools.items() if c.startswith('rap'))
    limit = cfg['max_items']
    if music_weight:
        limit = min(limit, int(music_count * 100 / music_weight))
    out, counts = [], Counter()
    # Weighted deficit scheduling gives a balanced PREFIX (Host-Caster only takes six).
    while len(out) < limit and any(pools.values()):
        available = [c for c in pools if pools[c] and cfg['category_weights'][c] > 0]
        if not available:
            break
        c = max(available, key=lambda c: cfg['category_weights'][c] * (len(out) + 1) / 100 - counts[c])
        out.append(pools[c].pop(0))
        counts[c] += 1
    return out


def rss(items, base, name, now, compatibility=False):
    root = ET.Element('rss', version='2.0')
    ch = ET.SubElement(root, 'channel')
    for key, value in {'title': 'KAZAN FM — ' + name, 'link': base + '/', 'description': 'Фактические новости для радио KAZAN FM', 'language': 'ru', 'lastBuildDate': format_datetime(now), 'ttl': '30'}.items():
        ET.SubElement(ch, key).text = value
    for a in items:
        item = ET.SubElement(ch, 'item')
        for key, value in {'title': a['summary'] if compatibility else a['title'], 'description': a['summary'] + '\nИсточник: ' + a['source'], 'link': a['url'], 'pubDate': format_datetime(parse_date(a['published'])), 'category': a['category']}.items():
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
        for tag in ('title','description','link','guid','pubDate'):
            if not e.findtext(tag):
                raise Rejected('missing_rss_field')
        if not parse_date(e.findtext('pubDate')) or e.findtext('guid') in ids:
            raise Rejected('invalid_date_or_duplicate_guid')
        ids.add(e.findtext('guid'))
    return len(entries)


def status_page(status, base):
    esc = html.escape
    links = ''.join(f'<a href="{esc(base)}/{f}">{f} ↗</a>' for f in FILES + ('compatibility-test.xml',))
    rows = ''.join(f'<tr><td>{esc(s["name"])}</td><td>{s["accepted"]}</td><td>{esc(", ".join(s["errors"])) or "—"}</td></tr>' for s in status['sources'])
    return f'''<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>KAZAN FM · News Engine</title>
<style>body{{margin:0;background:#101115;color:#f5f3ec;font:16px/1.6 system-ui}}main{{max-width:960px;margin:auto;padding:60px 24px}}h1{{font-size:clamp(40px,8vw,82px);line-height:1;margin:20px 0}}small{{color:#b3f46b;letter-spacing:.15em}}.panel{{border:1px solid #35373e;padding:24px;margin:24px 0;border-radius:12px}}nav{{display:flex;flex-wrap:wrap;gap:12px}}a{{color:#b3f46b;padding:10px;border:1px solid #35373e;border-radius:6px}}table{{width:100%;border-collapse:collapse}}td,th{{text-align:left;padding:12px 4px;border-bottom:1px solid #35373e}}.dim{{color:#a5a8b0}}.scroll{{overflow-x:auto}}</style>
<main><small>INDEPENDENT RADIO / NEWSROOM</small><h1>KAZAN FM<br>News Engine<span style="color:#b3f46b">.</span></h1><p class="dim">Контекст для разговоров между треками. Русский язык. Открытые источники.</p>
<div class="panel"><b>{status['count']} новостей</b><br>Последнее успешное обновление: <time>{esc(status['last_success'])}</time><br><span id="age" class="dim"></span><p>Состав: {esc(str(status['categories']))}</p></div><nav>{links}</nav>
<section class="panel scroll"><h2>Источники и результаты последней попытки</h2><table><tr><th>Источник</th><th>Принято</th><th>Причины пропуска / ошибки</th></tr>{rows}</table></section>
<p class="dim">Для Host-Caster используйте hostcaster.xml. Тестовую ленту не добавляйте в эфир. Категории с недостатком свежих материалов могут быть пустыми; старые новости не получают новую дату.</p>
<script>const t=Date.parse({json.dumps(status['last_success'])});document.getElementById('age').textContent=Date.now()-t>3*3600000?'Обновление задерживается: проверьте GitHub Actions.':'Расписание: каждые 30 минут; возможны задержки GitHub.';</script></main></html>'''


def publish(items, cfg, output, statuses, now):
    if not items:
        raise Rejected('no_publishable_articles_previous_feed_preserved')
    base = cfg['site_url'].rstrip('/')
    staged = {}
    for filename in FILES:
        chosen = items
        if filename not in ('feed.xml', 'hostcaster.xml'):
            cat = filename[:-4]
            chosen = [a for a in items if a['category'].startswith('rap')] if cat == 'rap' else [a for a in items if a['category'] == cat]
        # Category feeds use title summaries too, so they can be connected to Host-Caster.
        data = rss(chosen, base, filename, now, filename != 'feed.xml')
        validate(data, allow_empty=filename not in ('feed.xml','hostcaster.xml'))
        staged[filename] = data
    status = dict(last_success=now.isoformat(), count=len(items), categories=dict(Counter(a['category'] for a in items)), sources=statuses)
    staged['status.json'] = json.dumps(status, ensure_ascii=False, indent=2).encode()
    staged['index.html'] = status_page(status, base).encode()
    staged['.nojekyll'] = b''
    tests = []
    for n in (120, 250, 500, 1000, 2000):
        prefix = f'ТЕСТ {n} символов. Это проверка совместимости, а не новость. '
        text = (prefix + ('Тестовый текст для измерения длины заголовка. ' * 60))[:n-1] + '.'
        tests.append(dict(title=text, summary=text, source='ТЕСТ', category='test', url=base + f'/#test-{n}', published=now.isoformat()))
    staged['compatibility-test.xml'] = rss(tests, base, 'ТЕСТ — НЕ ДЛЯ ЭФИРА', now, True)
    validate(staged['compatibility-test.xml'])
    # All generation/validation precedes ANY write. Deployment is an atomic Pages artifact.
    output.mkdir(parents=True, exist_ok=True)
    for filename, data in staged.items():
        tmp = output / (filename + '.tmp')
        tmp.write_bytes(data)
        os.replace(tmp, output / filename)
    return status


def load_config(path):
    cfg = yaml.safe_load(Path(path).read_text(encoding='utf-8'))
    if not isinstance(cfg, dict) or sum(cfg['category_weights'].values()) != 100 or any(v < 0 for v in cfg['category_weights'].values()):
        raise ValueError('category_weights must total 100')
    for key, low, high in [('max_items',1,100), ('max_age_hours',1,168), ('max_summary_chars',200,2000), ('max_summary_words',30,150), ('requests_per_source',1,50), ('request_delay_seconds',1,60)]:
        if not low <= cfg[key] <= high:
            raise ValueError(f'invalid {key}')
    if urlsplit(cfg['site_url']).scheme != 'https':
        raise ValueError('site_url must use HTTPS')
    return cfg


def run(cfg, output, cache):
    now = datetime.now(UTC)
    sources = [s for s in cfg['sources'] if s.get('enabled')]
    hosts = {urlsplit(s['url']).hostname for s in sources}
    for host in list(hosts):
        hosts.add(host[4:] if host.startswith('www.') else 'www.' + host)
    http = HTTP(hosts, cfg['request_delay_seconds'])
    cache.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(json.dumps(cfg, sort_keys=True).encode() + Path(__file__).read_bytes()).hexdigest()
    old = {}
    try:
        stored = json.loads((cache / 'articles.json').read_text(encoding='utf-8'))
        if stored['config_hash'] == key:
            old = {a['url']: a for a in stored['articles'] if fresh(parse_date(a['published']), now, cfg['max_age_hours'])}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    items, statuses = list(old.values()), []
    for source in sources:
        errors, accepted = Counter(), 0
        try:
            entries = discover(http, source)
            for e in entries[:cfg['requests_per_source']]:
                url = normalize_url(e.get('link', ''))
                try:
                    if url in old:
                        accepted += 1
                        continue
                    feed_dt = parse_date(e.get('published'))
                    if feed_dt and not fresh(feed_dt, now, cfg['max_age_hours']):
                        raise Rejected('feed_date_not_fresh')
                    article = extract(http, e, source, cfg, now)
                    items.append(article)
                    old[url] = article
                    accepted += 1
                except Exception as ex:
                    errors[str(ex) if isinstance(ex, Rejected) else type(ex).__name__] += 1
        except Exception as ex:
            errors[str(ex) if isinstance(ex, Rejected) else type(ex).__name__] += 1
        status = dict(name=source['name'], accepted=accepted, errors=[f'{k}: {v}' for k,v in errors.items()])
        statuses.append(status)
        LOG.info('%s: accepted=%d errors=%s', source['name'], accepted, dict(errors))
    selected = select(items, cfg)
    cache_data = dict(config_hash=key, articles=items, last_attempt=now.isoformat(), sources=statuses)
    (cache / 'articles.json').write_text(json.dumps(cache_data, ensure_ascii=False), encoding='utf-8')
    result = publish(selected, cfg, output, statuses, now)
    LOG.info('Published %d stories; categories=%s', result['count'], result['categories'])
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
