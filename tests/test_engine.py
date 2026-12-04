from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import engine as e

NOW = datetime(2026, 12, 3, 20, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def no_network_archive(monkeypatch):
    monkeypatch.setattr(e, 'previous_archive', lambda cfg, cache: [])


@pytest.fixture
def cfg():
    return e.load_config(Path(__file__).resolve().parents[1] / 'config.yaml')


def item(n=1, category='rap_ru', **kw):
    a = dict(url=f'https://example.org/{n}', title=f'Событие {n} {category}', summary='Музыкант представил новый проект на концерте. В записи участвовал оркестр из тридцати человек.',
             published=datetime.now(timezone.utc).isoformat(), source='Источник', category=category, score=0, shingles=[str(n)])
    a.update(kw)
    return a


def src(category='news', language='ru', **kw):
    return dict(name='Тест', url='https://example.org/rss', kind='rss', category=category, language=language, **kw)


# ---------------------------------------------------------------- safety and RSS

def test_url_tracking():
    assert e.normalize_url('https://example.org/a?utm_source=x&b=2&from=rss#xx') == 'https://example.org/a?b=2'
    assert e.normalize_url('http://rap.ru/news/x') == 'https://rap.ru/news/x'


@pytest.mark.parametrize('url', ['http://example.org/a', 'https://evil.org/a', 'file:///etc/passwd', 'https://user:pass@example.org/a', 'https://example.org:444/a'])
def test_unsafe_urls(url):
    with pytest.raises(e.Rejected):
        e.safe_url(url, {'example.org'})


def test_private_address(monkeypatch):
    monkeypatch.setattr(e.socket, 'getaddrinfo', lambda *a, **k: [(None, None, None, None, ('127.0.0.1', 443))])
    with pytest.raises(e.Rejected, match='private'):
        e.safe_url('https://example.org/a', {'example.org'})


def test_robots_block():
    h = e.HTTP({'example.org'})
    h.robots['example.org'] = e.Protego.parse('User-agent: *\nDisallow: /private/\n')
    with pytest.raises(e.Rejected, match='robots_disallowed'):
        h.allowed('https://example.org/private/x')


def test_rss_utf8_escaping():
    a = item()
    a['title'] = 'Русский <текст> & музыка'
    data = e.rss([a], 'https://example.org', 'feed.xml', NOW)
    assert e.validate(data) == 1
    assert b'&amp;' in data
    assert e.SafeET.fromstring(data).findtext('./channel/item/title') == 'Русский & музыка'


def test_xml_entities_rejected():
    with pytest.raises(Exception):
        e.validate(b'<!DOCTYPE rss [<!ENTITY x SYSTEM "file:///etc/passwd">]><rss>&x;</rss>')


def test_hostcaster_title_carries_full_context():
    a = item(hostcaster='Заголовок. Первое предложение сводки. Второе предложение. Источник: Тест.')
    root = e.SafeET.fromstring(e.rss([a], 'https://example.org', 'hostcaster.xml', NOW, True))
    assert root.findtext('./channel/item/title') == a['hostcaster']
    assert root.findtext('./channel/title') == 'KAZAN FM Новости'
    assert root.findtext('./channel/item/category') == 'Русский рэп и музыка'


def test_empty_preserves_existing(tmp_path, cfg):
    (tmp_path / 'feed.xml').write_bytes(b'previous working feed')
    with pytest.raises(e.Rejected):
        e.publish([], cfg, tmp_path, [], NOW)
    assert (tmp_path / 'feed.xml').read_bytes() == b'previous working feed'


def test_too_few_items_preserve_existing(tmp_path, cfg):
    (tmp_path / 'feed.xml').write_bytes(b'previous')
    with pytest.raises(e.Rejected):
        e.publish([item(1), item(2)], cfg, tmp_path, [], NOW)
    assert (tmp_path / 'feed.xml').read_bytes() == b'previous'


def test_validation_failure_preserves_existing(tmp_path, cfg, monkeypatch):
    (tmp_path / 'feed.xml').write_bytes(b'previous')
    monkeypatch.setattr(e, 'validate', lambda *a, **k: (_ for _ in ()).throw(e.Rejected('bad')))
    with pytest.raises(e.Rejected):
        e.publish([item(n) for n in range(6)], cfg, tmp_path, [], NOW)
    assert (tmp_path / 'feed.xml').read_bytes() == b'previous'


def test_output_bundle(tmp_path, cfg):
    status = e.publish([item(n, c) for n, c in enumerate(['rap_ru', 'rap_world', 'news', 'cars', 'tech', 'rap_ru'])], cfg, tmp_path, [], NOW)
    for f in e.FILES:
        e.validate((tmp_path / f).read_bytes(), allow_empty=True)
    root = e.SafeET.fromstring((tmp_path / 'compatibility-test.xml').read_bytes())
    assert [len(x.findtext('title')) for x in root.findall('./channel/item')] == [120, 250, 500, 1000, 2000]
    assert status['music_share'] == 50 and len(status['top']) == 6
    assert 'Первые 6 записей' in (tmp_path / 'index.html').read_text()


# ---------------------------------------------------------------- word matching

def test_term_pattern_boundaries_and_russian_endings():
    lex = e.Lexicon(['=трек', '=трека', 'Баста | Basta', 'Гуф', 'Kendrick Lamar | Кендрик Ламар', 'Yeat', 'подписал* закон*', 'Элджей'])
    assert lex.found('Трамп подписал закон о строительстве') == ['подписал* закон']
    assert lex.found('фиты с Элджеем и Macan') == ['Элджей']
    assert lex.found('фитнес-трекер нового поколения') == []
    assert lex.found('новый альбом Басты и Гуфа') == ['Баста', 'Гуф']
    assert lex.found('концерт Кендрика Ламара') == ['Kendrick Lamar']
    assert lex.found('poems by Yeats') == [] and lex.found('Yeat released') == ['Yeat']
    assert lex.found('Бастион открылся') == []


# ---------------------------------------------------------------- classification (real cases from 3 Dec 2026)

KOLESA_TITLE = 'Лучшим автомобилем Японии стал минивэн Nissan, остальные награды забрал кроссовер BMW'
KOLESA_BODY = ('Всех участников конкурса Автомобиль года Японии сезона 2026-2027 назвали в конце октября, всего тогда было заявлено 33 модели. '
               'Итак, лучшим автомобилем Японии сезона 2026-2027 стал минивэн Nissan Elgrand. Кроссовер немецкого бренда признали лучшим импортным автомобилем. '
               'На трек вывели все машины, а в эфире звучал новый альбом и сингл популярной группы. ') * 2


def test_car_outlet_never_becomes_music(cfg):
    assert e.categorize(KOLESA_TITLE, KOLESA_BODY, src('cars'), cfg) == 'cars'
    assert e.categorize('Toyota Altezza Gita: опыт владения', 'Трек, альбом, концерт и тур по России. ' * 5, src('cars'), cfg) == 'cars'


def test_general_outlet_needs_clear_music_evidence(cfg):
    body = 'Гонщики проехали трек за рекордное время, турнир прошёл в Казани. Организаторы довольны. ' * 3
    assert e.categorize('В Казани прошли гонки на льду', body, src('news'), cfg) == 'news'
    assert e.categorize('Rolling Stone выбрал 100 лучших песен года', 'Британский журнал Rolling Stone опубликовал список лучших песен. Лидером стал трек певицы. ' * 2,
                        src('news'), cfg) == 'rap_world'


def test_music_outlet_offtopic_is_rerouted_or_rejected(cfg):
    title, body = 'Павел Дуров представил алгоритмическую ленту Telegram', 'Лента будет подбирать публикации на основе интересов пользователя. ' * 4
    assert e.categorize(title, body, src('music', reroute=True), cfg) == 'tech'
    with pytest.raises(e.Rejected, match='not_music'):
        e.categorize(title, body, src('music'), cfg)


def test_strict_showbiz_outlet_needs_music_in_headline(cfg):
    body = 'Новый альбом, концерт и клип певицы обсуждают в шоу. Песни звучат в эфире. ' * 3
    with pytest.raises(e.Rejected, match='not_music'):
        e.categorize('Лера Кудрявцева станет ведущей новогоднего проекта НТВ', body, src('music', strict=True), cfg)
    assert e.categorize('Soda Luv откроет музыкальный проект «Таганки»', body, src('music', strict=True), cfg) == 'rap_ru'


def test_region_detection(cfg):
    assert e.categorize('Blueface задержали в отеле Беверли-Хиллз', 'В среду рэпера Blueface задержали в Беверли-Хиллз. ' * 3, src('music'), cfg) == 'rap_world'
    assert e.categorize('Гуф продолжает прощальный тур', 'Новая встреча с рэпером 5 декабря в Астрахани, новый альбом с Бастой. ' * 3, src('music'), cfg) == 'rap_ru'
    assert e.categorize('Rapper drops album', 'The rapper released a new album and song. ' * 3, src('rap_world', 'en'), cfg) == 'rap_world'


def test_boring_titles(cfg):
    r = e.rules(cfg)
    assert r['boring'].found('Лавров заявил об основаниях считать аутентичной стенограмму')
    assert r['boring'].found('Два жителя Энергодара пострадали вследствие атак')
    assert not r['boring'].found('Hyundai построила первый за 30 лет новый автосборочный завод')
    assert r['promo_titles'].found('Aura Carver digital photo frame deal')


# ---------------------------------------------------------------- summaries

def test_summary_extracts_complete_sentences(cfg):
    body = 'Исполнитель представил новый альбом на концерте в Москве. В записи участвовали музыканты симфонического оркестра. ' + ('Организаторы сообщили дополнительные сведения о записи и проведении этого концерта. ' * 8)
    picked = e.summarize(body, 'Новый альбом', cfg)
    summary = ' '.join(picked)
    assert 2 <= len(picked) <= 4
    assert len(summary) <= cfg['max_summary_chars']
    assert all(s in body for s in picked)


def test_insufficient_context(cfg):
    with pytest.raises(e.Rejected):
        e.summarize('Артист выпустил альбом.', 'Альбом', cfg)


def test_summary_starts_with_the_event_not_the_backstory(cfg):
    body = ('Автосборочный завод в Айзенахе ведёт свою летопись аж с 1896 года, но Opel сюда въехал только в 1990 году. '
            'Раньше здесь выпускали устаревшие легковушки марки Wartburg и другие модели прошлого века. '
            'Концерн Stellantis хочет подселить на завод Opel в Айзенахе китайскую компанию GAC. '
            'Переговоры с GAC уже идут, решение ожидается в начале следующего года. '
            'Сам завод сейчас загружен лишь наполовину, поэтому новый партнёр нужен концерну срочно. ')
    picked = e.summarize(body, 'Stellantis хочет подселить на завод Opel в Айзенахе китайцев, главный кандидат — GAC', dict(cfg, max_quote_share=70))
    # the event sentence repeats the headline (which leads the Host-Caster item), so the follow-up facts are used, not the 1896 history
    assert picked[0].startswith('Переговоры с GAC') and not any('1896' in s or 'Wartburg' in s for s in picked)


def test_pronoun_sentence_needs_its_antecedent(cfg):
    body = ('Блогерша Александра Митрошина подала иск против налоговой службы в Арбитражный суд Москвы. '
            'Адвокат блогерши рассказал журналистам о деталях дела и сроках рассмотрения. '
            'Он отметил, что Митрошина погасила долги перед налоговой на сумму свыше 200 млн рублей. '
            'Суд назначил предварительное заседание по иску Митрошиной на январь следующего года.')
    picked = e.summarize(body, 'Александра Митрошина подала в суд на налоговую', dict(cfg, max_quote_share=70))
    for s in picked:
        if s.startswith('Он '):
            assert body.split('. ')[1] in ' '.join(picked)


def test_promotional_and_second_person_sentences_are_dropped(cfg):
    body = ("If you've been trying to buy a PlayStation 5 as a gift for the holidays, you know how hard it has been to find one. "
            "Sony is currently taking preorders for refurbished slim PlayStation 5 consoles. "
            "I would recommend preordering sooner rather than later, as this opportunity may pass you by. "
            "Find the full list of tour dates below; tickets are on sale here.")
    with pytest.raises(e.Rejected, match='insufficient_context'):
        e.summarize(body, 'Sony is selling preorders for refurbished PS5s', cfg)


# ---------------------------------------------------------------- translation guards

class FakeTranslator:
    def __init__(self, text):
        self.text = text

    def translate(self, _):
        return self.text


def test_translation_guards(monkeypatch, cfg):
    monkeypatch.setattr(e, '_translator', lambda: FakeTranslator('Французский дуэт поделился двумя треками с этого счёта для игры.'))
    with pytest.raises(e.Rejected, match='translation_suspicious'):
        e.translate('The French duo shared two tracks from the score.', cfg)
    monkeypatch.setattr(e, '_translator', lambda: FakeTranslator('Альбом выйдет 19 марта на лейбле Nonesuch, а тур пройдёт весной.'))
    with pytest.raises(e.Rejected, match='date_changed'):
        e.translate('The album is out February 19 via Nonesuch, and the tour follows in spring.', cfg)
    with pytest.raises(e.Rejected, match='numbers'):
        e.translate('The album is out March 18 via Nonesuch, and the tour follows in spring.', cfg)
    assert e.translate('The album is out March 19 via Nonesuch, and the tour follows in spring.', cfg).startswith('Альбом')


def test_missing_translation_is_safe(monkeypatch):
    e._translator.cache_clear()
    monkeypatch.setitem(sys.modules, 'argostranslate.translate', None)
    with pytest.raises(e.Rejected):
        e.translate('An album was released today.')
    e._translator.cache_clear()


def test_russian():
    assert e.russian(item()['summary'])
    assert not e.russian('The artist released a new album this morning. The recording features a large orchestra.')


# ---------------------------------------------------------------- selection

def test_duplicates():
    a, b = item(), item(2)
    assert e.duplicate(a, b)
    b['title'] = 'Совершенно другая формулировка события'
    b['shingles'] = a['shingles']
    assert e.duplicate(a, b)
    b['shingles'] = ['unrelated']
    assert not e.duplicate(a, b)


def test_age():
    assert e.fresh(NOW - timedelta(hours=47), NOW, 48)
    assert not e.fresh(NOW - timedelta(hours=49), NOW, 48)
    assert not e.fresh(NOW + timedelta(hours=1), NOW, 48)
    assert not e.fresh(None, NOW, 48)


def distinct(n, c):
    return item(n + 100 * list(e.CATEGORY_NAMES).index(c), c, title=f'Уникальная новость номер {n} в рубрике {c} ' + 'абвгдеёжзийклмн'[n % 15] * (n + 1))


def test_weighted_selection(cfg, monkeypatch):
    monkeypatch.setattr(e, 'duplicate', lambda a, b: False)
    items = [distinct(n, c) for c in cfg['category_weights'] for n in range(20)]
    for offset in range(10):
        selected = e.select(items, cfg, NOW, offset)
        assert Counter(x['category'] for x in selected) == {'rap_ru': 8, 'rap_world': 4, 'news': 4, 'cars': 2, 'tech': 2}
        assert sum(x['category'] in e.MUSIC for x in selected[:6]) >= 3


def test_rotation_gives_each_category_its_share_of_the_first_six(cfg, monkeypatch):
    monkeypatch.setattr(e, 'duplicate', lambda a, b: False)
    items = [distinct(n, c) for c in cfg['category_weights'] for n in range(20)]
    seen = Counter()
    for offset in range(10):
        seen.update(x['category'] for x in e.select(items, cfg, NOW, offset)[:6])
    assert seen == {'rap_ru': 24, 'rap_world': 12, 'news': 12, 'cars': 6, 'tech': 6}


def test_russian_rap_shortage_is_filled_with_world_music_first(cfg, monkeypatch):
    monkeypatch.setattr(e, 'duplicate', lambda a, b: False)
    items = [distinct(n, c) for c in ('rap_world', 'news', 'cars', 'tech') for n in range(20)]
    first = e.select(items, cfg, NOW, 0)[:10]
    assert sum(x['category'] == 'rap_world' for x in first) == 6


def test_music_shortage_does_not_flood_feed(cfg, monkeypatch):
    monkeypatch.setattr(e, 'duplicate', lambda a, b: False)
    chosen = e.select([item(1), item(2)] + [distinct(n, 'news') for n in range(20)], cfg, NOW, 0)
    assert len(chosen) == cfg['min_items'] == 6
    assert sum(a['category'] in e.MUSIC for a in chosen) == 2
    chosen = e.select([distinct(n, 'rap_ru') for n in range(6)] + [distinct(n, 'news') for n in range(20)], cfg, NOW, 0)
    assert len(chosen) == 12 and sum(a['category'] in e.MUSIC for a in chosen) == 6


def test_one_story_per_artist(cfg, monkeypatch):
    monkeypatch.setattr(e, 'duplicate', lambda a, b: False)
    items = [distinct(n, 'rap_world') for n in range(3)]
    for a in items:
        a['artists'] = ['Blueface']
    assert len([a for a in e.select(items, cfg, NOW, 0) if 'Blueface' in a.get('artists', [])]) == 1


def test_favorite_artist_ranks_first(cfg, monkeypatch):
    monkeypatch.setattr(e, 'duplicate', lambda a, b: False)
    items = [distinct(n, 'rap_ru') for n in range(5)]
    items[3]['score'] = 8
    assert e.select(items, cfg, NOW, 0)[0] is items[3]


# ---------------------------------------------------------------- sources and runs

def test_sitemap_discovery_orders_by_lastmod_and_filters(monkeypatch):
    xml = b'''<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<url><loc>http://rap.ru/news/old</loc><lastmod>2026-11-01T10:00:00+03:00</lastmod></url>
<url><loc>http://rap.ru/news/new</loc><lastmod>2026-12-03T10:00:00+03:00</lastmod></url>
<url><loc>http://rap.ru/video/clip</loc><lastmod>2026-12-03T11:00:00+03:00</lastmod></url></urlset>'''

    class H:
        def raw(self, url):
            return xml, url
    rows = e.discover(H(), dict(src('music'), kind='sitemap', link_pattern='^https://rap\\.ru/news/'))
    assert [r['link'] for r in rows] == ['https://rap.ru/news/new', 'https://rap.ru/news/old']
    assert 'published' not in rows[0]  # lastmod is never treated as a publication date


def test_source_failure_isolated(tmp_path, cfg, monkeypatch):
    cfg['sources'] = [dict(s, enabled=True) for s in cfg['sources'][:2]]
    cfg['min_publish_items'] = 1

    def discover(http, source):
        if source['name'] == 'The Flow':
            raise e.Rejected('http_503')
        return [{'link': 'https://rap.ru/news/1'}]
    monkeypatch.setattr(e, 'discover', discover)
    monkeypatch.setattr(e, 'extract', lambda *args: item())
    result = e.run(cfg, tmp_path / 'public', tmp_path / 'cache')
    assert result['count'] == 1
    assert 'http_503' in result['sources'][0]['errors'][0]


def test_rejected_articles_are_not_refetched(tmp_path, cfg, monkeypatch):
    cfg['sources'] = [dict(cfg['sources'][1], enabled=True)]
    cfg['min_publish_items'] = 1
    calls = Counter()
    monkeypatch.setattr(e, 'discover', lambda http, source: [{'link': 'https://rap.ru/news/short'}, {'link': 'https://rap.ru/news/good'}])

    def extract(http, entry, source, cfg, now):
        calls[entry['link']] += 1
        if entry['link'].endswith('short'):
            raise e.Rejected('body_too_short')
        return item(url=entry['link'])
    monkeypatch.setattr(e, 'extract', extract)
    for _ in range(2):
        result = e.run(cfg, tmp_path / 'public', tmp_path / 'cache')
    assert calls == {'https://rap.ru/news/short': 1, 'https://rap.ru/news/good': 1}
    assert result['sources'][0]['errors'] == ['body_too_short: 1']


def test_html_charset_without_meta_is_not_mojibake():
    page = '<html><body><p>Женщина случайно отправила кота на склад.</p></body></html>'
    assert 'Женщина' in e.decode_html(page.encode('utf-8'))
    assert 'Женщина' in e.decode_html(('<meta charset="windows-1251">' + page).encode('cp1251'))


class Page:
    def __init__(self, date):
        self.html = f'''<html><head><meta property="article:published_time" content="{date}"><title>Т</title></head><body><article>
<p>Рэпер Гуф объявил новый концерт в Астрахани и рассказал о совместном альбоме с Бастой.</p>
<p>Концерт пройдёт 5 декабря в зале «Звёздный», билеты уже раскуплены почти полностью.</p>
<p>Совместный альбом с Бастой музыканты обещают выпустить в следующем году после тура.</p>
<p>Прощальный тур Гуфа продолжается с осени и охватывает два десятка городов России.</p>
<p>Рэпер выпустил в этом году несколько синглов, которые вошли в чарты стриминговых сервисов.</p></article></body></html>'''.encode()

    def raw(self, url):
        return self.html, url


def test_date_only_from_moscow_is_today_not_future(cfg):
    now = datetime(2026, 12, 3, 21, 30, tzinfo=timezone.utc)  # 00:30 on 4 December in Moscow
    a = e.extract(Page('2026-12-04'), {'link': 'https://rap.ru/news/guf', 'title': 'Гуф продолжает прощальный тур'}, src('music'), cfg, now)
    assert e.parse_date(a['published']) <= now and a['category'] == 'rap_ru'
    with pytest.raises(e.Rejected, match='original_date_not_fresh'):
        e.extract(Page('2026-11-20'), {'link': 'https://rap.ru/news/guf', 'title': 'Гуф продолжает прощальный тур'}, src('music'), cfg, now)


def test_pronouns_and_teasers(cfg):
    assert e.refers_back('Предполагаемым нападавшим он назвал Blueface, настоящее имя которого — Джонатан Портер.')
    assert e.refers_back('Контактами они обмениваются только при взаимном согласии.')
    assert not e.refers_back('Никита Джигурда заявил, что его сердечный приступ был им срежиссирован.')
    body = ('Никита Джигурда заявил, что его сердечный приступ был им срежиссирован. '
            'С помощью фейковых новостей о мнимом заболевании шоумен хотел повысить интерес к своему новому альбому. '
            'Оксана Самойлова рассказала, как живёт после откровений о Джигане. '
            'Первый выпуск нового сезона шоу «Ледниковый период» покажет Первый канал 6 декабря. ')
    picked = e.summarize(body, 'Никита Джигурда срежиссировал свой инфаркт', dict(cfg, max_quote_share=70))
    assert picked[0].startswith('Никита Джигурда') and not any('Самойлова' in s or 'Ледниковый' in s for s in picked)


def test_fresh_story_outranks_older_one_in_same_category(cfg, monkeypatch):
    monkeypatch.setattr(e, 'duplicate', lambda a, b: False)
    now = datetime.now(timezone.utc)
    old, new = distinct(1, 'rap_ru'), distinct(2, 'rap_ru')
    old.update(published=(now - timedelta(hours=20)).isoformat(), score=3)
    new.update(published=(now - timedelta(minutes=30)).isoformat(), score=0)
    assert e.select([old, new], cfg, now, 0)[0] is new


def test_music_archive_keeps_music_for_half_a_year():
    now = datetime(2026, 12, 4, tzinfo=timezone.utc)
    old = dict(item(1), published=(now - timedelta(days=200)).isoformat())
    kept = dict(item(2), published=(now - timedelta(days=30)).isoformat())
    news = item(3, 'news')
    fresh_music = item(4, 'rap_world')
    out = e.music_archive([old, kept], [news, fresh_music, kept], now)
    assert [a['url'] for a in out] == [fresh_music['url'], kept['url']]


def test_artist_notes(tmp_path):
    f = tmp_path / 'notes.yaml'
    f.write_text('9mice:\n  - Любимый артист Босса.\nKai Angel: Один факт строкой.\nbad: 5\n', encoding='utf-8')
    assert e.artist_notes(f) == {'9mice': ['Любимый артист Босса.'], 'Kai Angel': ['Один факт строкой.']}
    assert e.artist_notes(tmp_path / 'missing.yaml') == {}


def test_run_publishes_archive_and_notes(tmp_path, cfg, monkeypatch):
    cfg['sources'] = [dict(cfg['sources'][1], enabled=True)]
    cfg['min_publish_items'] = 1
    monkeypatch.setattr(e, 'discover', lambda http, source: [{'link': 'https://rap.ru/news/1'}])
    monkeypatch.setattr(e, 'extract', lambda *args: item(url='https://rap.ru/news/1'))
    e.run(cfg, tmp_path / 'public', tmp_path / 'cache')
    archive = __import__('json').loads((tmp_path / 'public' / 'music-archive.json').read_text())
    assert [a['url'] for a in archive['items']] == ['https://rap.ru/news/1']
    assert (tmp_path / 'public' / 'artist-notes.json').exists()
