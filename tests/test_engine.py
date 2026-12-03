from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import engine as e

@pytest.fixture
def cfg():
    return e.load_config(Path(__file__).resolve().parents[1] / 'config.yaml')

def item(n=1, category='rap_ru'):
    return dict(url=f'https://example.org/{n}', title=f'Событие {n} {category}', summary='Музыкант представил новый проект на концерте. В записи участвовал оркестр из тридцати человек.', published=datetime.now(timezone.utc).isoformat(), source='Источник', category=category, score=0, shingles=[str(n)])

def test_url_tracking():
    assert e.normalize_url('https://example.org/a?utm_source=x&b=2&from=rss#xx') == 'https://example.org/a?b=2'

@pytest.mark.parametrize('url', ['http://example.org/a','https://evil.org/a','file:///etc/passwd','https://user:pass@example.org/a','https://example.org:444/a'])
def test_unsafe_urls(url):
    with pytest.raises(e.Rejected): e.safe_url(url, {'example.org'})

def test_private_address(monkeypatch):
    monkeypatch.setattr(e.socket,'getaddrinfo',lambda *a,**k:[(None,None,None,None,('127.0.0.1',443))])
    with pytest.raises(e.Rejected,match='private'): e.safe_url('https://example.org/a', {'example.org'})

def test_duplicates():
    a,b=item(),item(2)
    assert e.duplicate(a,b)
    b['title']='Совершенно другая формулировка события'
    b['shingles']=a['shingles']
    assert e.duplicate(a,b)
    b['shingles']=['unrelated']
    assert not e.duplicate(a,b)

def test_age():
    now=datetime.now(timezone.utc)
    assert e.fresh(now-timedelta(hours=47),now,48)
    assert not e.fresh(now-timedelta(hours=49),now,48)
    assert not e.fresh(now+timedelta(hours=1),now,48)
    assert not e.fresh(None,now,48)

def test_weighted_selection(cfg,monkeypatch):
    monkeypatch.setattr(e,'duplicate',lambda a,b:False)
    items=[item(n,c) for c in cfg['category_weights'] for n in range(20)]
    selected=e.select(items,cfg)
    assert Counter(x['category'] for x in selected)=={'rap_ru':8,'rap_world':4,'news':4,'cars':2,'tech':2}
    assert sum(x['category'].startswith('rap') for x in selected[:6]) >= 3

def test_rss_utf8_escaping():
    a=item();a['title']='Русский <текст> & музыка'
    data=e.rss([a],'https://example.org','feed',datetime.now(timezone.utc))
    assert e.validate(data)==1
    assert b'&amp;' in data
    assert e.SafeET.fromstring(data).findtext('./channel/item/title')=='Русский & музыка'

def test_compatibility_title():
    a=item()
    data=e.rss([a],'https://example.org','hc',datetime.now(timezone.utc),True)
    assert e.SafeET.fromstring(data).findtext('./channel/item/title')==a['summary']

def test_xml_entities_rejected():
    with pytest.raises(Exception): e.validate(b'<!DOCTYPE rss [<!ENTITY x SYSTEM "file:///etc/passwd">]><rss>&x;</rss>')

def test_empty_preserves_existing(tmp_path,cfg):
    original=b'previous working feed'
    (tmp_path/'feed.xml').write_bytes(original)
    with pytest.raises(e.Rejected): e.publish([],cfg,tmp_path,[],datetime.now(timezone.utc))
    assert (tmp_path/'feed.xml').read_bytes()==original

def test_validation_failure_preserves_existing(tmp_path,cfg,monkeypatch):
    (tmp_path/'feed.xml').write_bytes(b'previous')
    monkeypatch.setattr(e,'validate',lambda *a,**k: (_ for _ in ()).throw(e.Rejected('bad')))
    with pytest.raises(e.Rejected): e.publish([item()],cfg,tmp_path,[],datetime.now(timezone.utc))
    assert (tmp_path/'feed.xml').read_bytes()==b'previous'

def test_output_bundle(tmp_path,cfg):
    e.publish([item()],cfg,tmp_path,[],datetime.now(timezone.utc))
    for f in e.FILES: e.validate((tmp_path/f).read_bytes(),allow_empty=True)
    root=e.SafeET.fromstring((tmp_path/'compatibility-test.xml').read_bytes())
    assert [len(x.findtext('title')) for x in root.findall('./channel/item')]==[120,250,500,1000,2000]

def test_summary_extracts_complete_sentences(cfg):
    body='Исполнитель представил новый альбом на концерте в Москве. В записи участвовали музыканты симфонического оркестра. '+('Организаторы сообщили дополнительные сведения о записи и проведении этого концерта. '*8)
    summary=e.summarize(body,'Новый альбом',cfg)
    assert len(e.sentences(summary))>=2
    assert len(summary)<=cfg['max_summary_chars']
    assert all(s in body for s in e.sentences(summary))

def test_insufficient_context(cfg):
    with pytest.raises(e.Rejected): e.summarize('Артист выпустил альбом.','Альбом',cfg)

def test_clean_body_discards_rankings_and_headings():
    prose='Музыкант представил новую запись на большом концерте в Москве.'
    assert e.clean_body('Заголовок\n10. Исполнитель и название альбома\n'+prose+'\nЧитайте также другие новости на нашем сайте.', 'Заголовок')==prose

def test_russian():
    assert e.russian(item()['summary'])
    assert not e.russian('The artist released a new album this morning. The recording features a large orchestra.')

def test_source_failure_isolated(tmp_path,cfg,monkeypatch):
    cfg['sources']=cfg['sources'][:2]
    def discover(http,source):
        if source['name']=='The Flow': raise e.Rejected('http_503')
        return [{'link':'https://daily.afisha.ru/news/1'}]
    monkeypatch.setattr(e,'discover',discover)
    monkeypatch.setattr(e,'extract',lambda *args:item())
    result=e.run(cfg,tmp_path/'public',tmp_path/'cache')
    assert result['count']==1
    assert 'http_503' in result['sources'][0]['errors'][0]

def test_music_shortage_does_not_flood_feed(cfg,monkeypatch):
    monkeypatch.setattr(e,'duplicate',lambda a,b:False)
    chosen=e.select([item(1),item(2)]+[item(n,'news') for n in range(20)],cfg)
    assert len(chosen)==3
    assert sum(a['category'].startswith('rap') for a in chosen)==2

def test_robots_block(monkeypatch):
    h=e.HTTP({'example.org'})
    h.robots['example.org']=e.Protego.parse('User-agent: *\nDisallow: /private/\n')
    with pytest.raises(e.Rejected,match='robots_disallowed'): h.allowed('https://example.org/private/x')

def test_missing_translation_is_safe(monkeypatch):
    monkeypatch.setitem(sys.modules,'argostranslate.translate',None)
    with pytest.raises(e.Rejected): e.translate('An album was released today.')
