# -*- coding: utf-8 -*-
"""Panels metadata reader. Compatible with IronPython 2.7 and CPython 3."""
from __future__ import unicode_literals

import datetime
import io
import json
import os
import re
import sys
import time
import uuid

try:
    from html.parser import HTMLParser
    from urllib.parse import urlparse, urljoin, parse_qs, quote_plus
    from urllib.robotparser import RobotFileParser
except ImportError:
    from HTMLParser import HTMLParser
    from urlparse import urlparse, urljoin, parse_qs
    from urllib import quote_plus
    from robotparser import RobotFileParser

try:
    text_type = unicode
except NameError:
    text_type = str

VERSION = '0.1.0'
BASE = 'https://www.panels.in.ua'
USER_AGENT = 'PanelsScraper/' + VERSION + ' (ComicRack metadata importer)'
MAX_BYTES = 2 * 1024 * 1024
NUMBER_FIELDS = frozenset(['Year', 'Month', 'Day', 'Count'])
VOID = frozenset('area base br col embed hr img input link meta param source track wbr'.split())
IGNORE_TEXT = frozenset(['script', 'style', 'svg', 'button', 'form', 'noscript'])
MONTHS = dict((name, i + 1) for i, name in enumerate([
    'січня', 'лютого', 'березня', 'квітня', 'травня', 'червня',
    'липня', 'серпня', 'вересня', 'жовтня', 'листопада', 'грудня']))


def text(value):
    return '' if value is None else text_type(value)


def clean(value):
    return re.sub(r'\s+', ' ', text(value)).strip()


class PanelsError(Exception):
    pass


def normalize_book_url(value):
    value = clean(value)
    if value.startswith(('www.panels.in.ua/', 'panels.in.ua/')):
        value = 'https://' + value
    parsed = urlparse(value)
    if (parsed.scheme not in ('http', 'https') or
            parsed.netloc.lower() not in ('panels.in.ua', 'www.panels.in.ua') or
            not re.match(r'^/collections/books/items/[a-zA-Z0-9_-]+/?$', parsed.path)):
        raise PanelsError('Потрібне посилання на картку видання Panels: '
                          'https://www.panels.in.ua/collections/books/items/…')
    # Query parameters and fragments are not needed to read a public book card.
    return BASE + parsed.path.rstrip('/')


def browser_search_url(query):
    """A URL for the user's browser; the scraper never downloads search pages."""
    query = clean(query)
    if not query:
        raise PanelsError('Введіть назву для пошуку.')
    return BASE + '/database?q=' + quote_plus(query.encode('utf-8')) + '&xflg=__announcement'


class Node(object):
    def __init__(self, tag, attrs=None, parent=None):
        self.tag, self.attrs, self.parent = tag, dict(attrs or []), parent
        self.children = []

    def all(self, tag=None):
        for child in self.children:
            if isinstance(child, Node):
                if tag is None or child.tag == tag:
                    yield child
                for found in child.all(tag):
                    yield found


class Tree(HTMLParser):
    def __init__(self, html):
        try:
            HTMLParser.__init__(self, convert_charrefs=True)
        except TypeError:
            HTMLParser.__init__(self)
        self.root = Node('document')
        self.stack = [self.root]
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        node = Node(tag, attrs, self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        self.stack[-1].children.append(data)

    def handle_entityref(self, name):
        self.handle_data(self.unescape('&' + name + ';'))

    def handle_charref(self, name):
        self.handle_data(self.unescape('&#' + name + ';'))


def node_text(node, paragraphs=False):
    def parts(item):
        if not isinstance(item, Node):
            return [item]
        if item.tag in IGNORE_TEXT:
            return []
        result = []
        if item.tag == 'br':
            result.append('\n' if paragraphs else ' ')
        for child in item.children:
            result.extend(parts(child))
        if paragraphs and item.tag in ('p', 'li', 'blockquote'):
            result.append('\n\n')
        return result
    raw = ''.join(parts(node))
    if paragraphs:
        raw = re.sub(r'[^\S\n]+', ' ', raw)
        raw = re.sub(r' *\n *', '\n', raw)
        return re.sub(r'\n{3,}', '\n\n', raw).strip()
    return clean(raw)


def section_nodes(heading):
    """Read the value beside its heading, not subsequent unrelated sections."""
    parent = heading.parent
    index = parent.children.index(heading)
    return [n for n in parent.children[index + 1:]
            if isinstance(n, Node) and n.tag not in ('h1', 'h2', 'h3')]


def section_value(heading, paragraphs=False):
    nodes = section_nodes(heading)
    links = [a for n in nodes for a in ([n] if n.tag == 'a' else list(n.all('a')))]
    if links and not paragraphs:
        return ', '.join(unique([node_text(a) for a in links]))
    return ('\n\n' if paragraphs else ' ').join(
        x for x in [node_text(n, paragraphs) for n in nodes] if x).strip()


def unique(values):
    found, result = set(), []
    for value in values:
        if value and value not in found:
            result.append(value)
            found.add(value)
    return result


def parse_date(value):
    value = clean(value).lower()
    if re.match(r'^\d{4}$', value):
        return {'Year': int(value)} if 1000 <= int(value) <= 2999 else {}
    m = re.match(r'^(\d{1,2})\s+([^\s]+)\s+(\d{4})$', value)
    if not m or m.group(2) not in MONTHS:
        return {}
    day, month, year = int(m.group(1)), MONTHS[m.group(2)], int(m.group(3))
    try:
        datetime.date(year, month, day)
    except ValueError:
        return {}
    return {'Year': year, 'Month': month, 'Day': day}


def _json_book(root):
    def find(value):
        if isinstance(value, list):
            for item in value:
                result = find(item)
                if result:
                    return result
        elif isinstance(value, dict):
            kind = value.get('@type', '')
            if kind == 'Book' or (isinstance(kind, list) and 'Book' in kind):
                return value
            return find(value.get('@graph', []))
        return {}
    for script in root.all('script'):
        if script.attrs.get('type', '').lower() == 'application/ld+json':
            try:
                result = find(json.loads(''.join(
                    c for c in script.children if not isinstance(c, Node))))
                if result:
                    return result
            except (TypeError, ValueError):
                continue
    return {}


def parse_book(html, url):
    url = normalize_book_url(url)
    if isinstance(html, bytes) and not isinstance(html, text_type):
        html = html.decode('utf-8-sig')
    tree = Tree(html).root
    main = next(tree.all('main'), tree)
    schema = _json_book(main)
    h1 = next(main.all('h1'), None)
    title = node_text(h1) if h1 is not None else clean(schema.get('name'))
    if not title or (h1 is None and not schema):
        raise PanelsError('У відповіді сайту немає картки видання. '
                          'Перевірте посилання або спробуйте пізніше.')
    if not schema and not any(node_text(n) == 'Видавництво' for n in main.all('h3')):
        raise PanelsError('Структура картки не розпізнана. Дані не змінено.')
    fields = {'Title': title, 'Web': url}
    custom = {'Panels.URL': url}
    headings = dict((node_text(h).rstrip(':'), h) for h in main.all('h3'))
    values = dict((label, section_value(h)) for label, h in headings.items())
    role_map = [
        ('Сценарій', 'Writer'), ('Малюнок', 'Penciller'),
        ('Туш', 'Inker'), ('Контур', 'Inker'), ('Контуринг', 'Inker'),
        ('Колір', 'Colorist'), ('Колористика', 'Colorist'),
        ('Літерування', 'Letterer'), ('Леттеринг', 'Letterer'),
        ('Обкладинка', 'CoverArtist'), ('Редактура', 'Editor'),
        ('Переклад', 'Translator'), ('Видавництво', 'Publisher'),
        ('Серія', 'Series'), ('Формат видання', 'Format')]
    for label, target in role_map:
        if values.get(label):
            fields[target] = values[label]
    if 'Опис' in headings:
        summary = section_value(headings['Опис'], paragraphs=True)
        if summary:
            fields['Summary'] = summary
    elif schema.get('description'):
        fields['Summary'] = node_text(Tree(schema['description']).root, paragraphs=True)
    fields['LanguageISO'] = clean(schema.get('inLanguage', 'uk'))
    fields.update(parse_date(values.get('Дата видання', '')))
    tags = []
    for a in main.all('a'):
        query = parse_qs(urlparse(a.attrs.get('href', '')).query)
        if any(v.startswith('field_3:') for v in query.get('fg', [])):
            tags.append(node_text(a))
    if tags:
        fields['Tags'] = ', '.join(unique(tags))
    if h1 is not None:
        for sibling in h1.parent.children[h1.parent.children.index(h1) + 1:]:
            if isinstance(sibling, Node):
                if sibling.tag == 'p':
                    custom['Panels.OriginalTitle'] = node_text(sibling)
                break
    # Current issue/total is explicitly printed in the series panel.
    if 'Серія' in headings:
        region = headings['Серія'].parent
        for unused in range(3):
            progress = next((node_text(n) for n in region.all('span')
                             if re.match(r'^\d+\s*/\s*\d+\+?$', node_text(n))), '')
            if progress:
                m = re.match(r'^(\d+)\s*/\s*(\d+)(\+?)$', progress)
                fields['Number'] = m.group(1)
                custom['Panels.SeriesProgress'] = progress
                if not m.group(3) and int(m.group(2)) > 0:
                    fields['Count'] = int(m.group(2))
                break
            region = region.parent
            if region is None or region.tag == 'main':
                break
    if 'Number' not in fields:
        m = re.search(r'(?:\b(?:том|книга|випуск|омнібус)\s*(?:№\s*)?|#\s*)'
                      r'(\d+(?:[.,]\d+)?[a-zа-яіїєґ]?)\b', title, re.I | re.U)
        if m:
            fields['Number'] = m.group(1).replace(',', '.')
    extra_map = [
        ('ISBN', 'Panels.ISBN'), ('Кількість сторінок', 'Panels.PrintPageCount'),
        ('Тип обкладинки', 'Panels.Binding'), ('Походження', 'Panels.Origin'),
        ('Оригінальне видавництво', 'Panels.OriginalPublisher'),
        ('Оригінальна серія', 'Panels.OriginalSeries'),
        ('Верстка', 'Panels.Layout'), ('Коректура', 'Panels.Proofreader'),
        ('Видавець', 'Panels.PublisherPerson'), ('Переклад', 'Panels.Translator')]
    for label, target in extra_map:
        if values.get(label):
            custom[target] = values[label]
    if schema.get('isbn') and 'Panels.ISBN' not in custom:
        custom['Panels.ISBN'] = clean(schema['isbn'])
    image = clean(schema.get('image')) if isinstance(schema.get('image'), text_type) else ''
    if image.startswith('https://'):
        custom['Panels.CoverURL'] = image
    return {'url': url, 'title': title, 'fields': fields, 'custom': custom}


class PanelsClient(object):
    """Only public detail cards and robots.txt; no API, account or search calls."""
    def __init__(self, downloader=None, pause=1.2):
        self.downloader = downloader or download
        self.pause, self.last_request = pause, 0
        self.robots, self.cache = None, {}

    def _get(self, url):
        delay = self.pause - (time.time() - self.last_request)
        if delay > 0:
            time.sleep(delay)
        self.last_request = time.time()
        return self.downloader(url)

    def fetch_book(self, url):
        url = normalize_book_url(url)
        if url in self.cache:
            return self.cache[url]
        if self.robots is None:
            rules = self._get(BASE + '/robots.txt')
            self.robots = RobotFileParser()
            self.robots.parse(rules.splitlines())
        if not self.robots.can_fetch('PanelsScraper', url):
            raise PanelsError('Правила Panels не дозволяють автоматично читати цю сторінку.')
        result = parse_book(self._get(url), url)
        self.cache[url] = result
        return result


def _check_download_url(url):
    if url == BASE + '/robots.txt':
        return
    if normalize_book_url(url) != url:
        raise PanelsError('Неприпустима адреса запиту.')


def download(url):
    _check_download_url(url)
    try:
        if sys.platform == 'cli':
            from System.Net import (HttpWebRequest, DecompressionMethods,
                                    ServicePointManager, SecurityProtocolType)
            from System.IO import StreamReader
            from System.Text import Encoding
            # Keep modern .NET's OS-selected protocols; add TLS 1.2 only for an
            # application that has already selected an explicit legacy mask.
            if int(ServicePointManager.SecurityProtocol) != 0:
                ServicePointManager.SecurityProtocol |= SecurityProtocolType.Tls12
            request = HttpWebRequest.Create(url)
            request.UserAgent = USER_AGENT
            request.Accept = 'text/html,text/plain;q=0.9'
            request.Timeout = request.ReadWriteTimeout = 20000
            request.AllowAutoRedirect = False
            request.AutomaticDecompression = DecompressionMethods.GZip | DecompressionMethods.Deflate
            response = request.GetResponse()
            try:
                if int(response.StatusCode) != 200:
                    raise PanelsError('Сайт повернув HTTP ' + text(int(response.StatusCode)) + '.')
                if response.ContentLength > MAX_BYTES:
                    raise PanelsError('Відповідь сайту завелика.')
                reader = StreamReader(response.GetResponseStream(), Encoding.UTF8)
                try:
                    # A bounded read also covers chunked/compressed responses.
                    from System import Array, Char
                    buffer = Array.CreateInstance(Char, 4096)
                    chunks, size = [], 0
                    while True:
                        count = reader.Read(buffer, 0, buffer.Length)
                        if not count:
                            break
                        size += count
                        if size > MAX_BYTES:
                            raise PanelsError('Відповідь сайту завелика.')
                        from System import String
                        chunks.append(text(String(buffer, 0, count)))
                    return ''.join(chunks).lstrip('\ufeff')
                finally:
                    reader.Dispose()
            finally:
                response.Dispose()
        try:
            from urllib.request import (Request, build_opener, HTTPRedirectHandler)
        except ImportError:
            from urllib2 import Request, build_opener, HTTPRedirectHandler

        class NoRedirect(HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                raise PanelsError('Адреса сторінки змінилася. Скопіюйте нове посилання з браузера.')
        response = build_opener(NoRedirect()).open(
            Request(url, headers={'User-Agent': USER_AGENT}), timeout=20)
        try:
            data = response.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise PanelsError('Відповідь сайту завелика.')
            return data.decode('utf-8-sig')
        finally:
            response.close()
    except PanelsError:
        raise
    except Exception as error:
        raise PanelsError('Не вдалося завантажити сторінку Panels. '
                          'Перевірте підключення й спробуйте ще раз.\n\n' + text(error))


FIELD_LABELS = [
    ('Title', 'Назва'), ('Series', 'Серія'), ('Number', 'Номер'),
    ('Count', 'Усього в серії'), ('Year', 'Рік'), ('Month', 'Місяць'), ('Day', 'День'),
    ('Writer', 'Сценарист'), ('Penciller', 'Художник'), ('Inker', 'Контурист'),
    ('Colorist', 'Колорист'), ('Letterer', 'Літерувальник'), ('CoverArtist', 'Обкладинка'),
    ('Editor', 'Редактор'), ('Translator', 'Перекладач'), ('Publisher', 'Видавництво'),
    ('Summary', 'Опис'), ('Tags', 'Мітки'), ('LanguageISO', 'Мова'),
    ('Format', 'Формат'), ('Web', 'Вебсторінка')]
CUSTOM_LABELS = [
    ('Panels.URL', 'Посилання Panels'), ('Panels.ISBN', 'ISBN'),
    ('Panels.PrintPageCount', 'Сторінок у виданні'), ('Panels.Binding', 'Палітурка'),
    ('Panels.Origin', 'Походження'), ('Panels.OriginalTitle', 'Оригінальна назва'),
    ('Panels.OriginalPublisher', 'Оригінальне видавництво'),
    ('Panels.OriginalSeries', 'Оригінальна серія'),
    ('Panels.SeriesProgress', 'Випуск / усього'), ('Panels.Translator', 'Перекладач (Panels)'),
    ('Panels.Layout', 'Верстальник'), ('Panels.Proofreader', 'Коректор'),
    ('Panels.PublisherPerson', 'Видавець'), ('Panels.CoverURL', 'Посилання на обкладинку')]


def empty(value, key=''):
    if key in NUMBER_FIELDS:
        return value is None or int(value) <= 0
    return not text(value).strip()


def current_value(book, kind, key):
    value = book.GetCustomValue(key) if kind == 'custom' else getattr(book, key)
    if kind == 'standard' and key in NUMBER_FIELDS:
        return int(value)
    return None if value is None else text(value)


def plan_changes(book, metadata):
    rows = []
    for kind, labels, values in [('standard', FIELD_LABELS, metadata['fields']),
                                 ('custom', CUSTOM_LABELS, metadata['custom'])]:
        for key, label in labels:
            if key not in values or empty(values[key], key):
                continue
            if kind == 'standard' and not hasattr(book, key):
                continue
            old = current_value(book, kind, key)
            new = values[key]
            rows.append({'kind': kind, 'key': key, 'label': label, 'old': old,
                         'new': new, 'selected': empty(old, key) and old != new})
    return rows


def _set(book, row, value):
    if row['kind'] == 'custom':
        book.SetCustomValue(row['key'], value)
    else:
        setattr(book, row['key'], value)


def apply_changes(book, rows, backup_dir, url):
    rows = [dict(row) for row in rows if row.get('selected') and row['old'] != row['new']]
    if not rows:
        return None
    for row in rows:
        if current_value(book, row['kind'], row['key']) != row['old']:
            raise PanelsError('Поле «' + row['label'] + '» змінилося після перегляду. '
                              'Завантажте картку повторно.')
    if not os.path.isdir(backup_dir):
        os.makedirs(backup_dir)
    path = os.path.join(backup_dir, time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()) +
                        '-' + uuid.uuid4().hex + '.json')
    record = {'version': VERSION, 'source': url, 'status': 'before_apply',
              'book_id': text(getattr(book, 'Id', '')),
              'file_path': text(getattr(book, 'FilePath', '')), 'changes': rows}
    with io.open(path, 'w', encoding='utf-8') as handle:
        handle.write(text(json.dumps(record, ensure_ascii=False, indent=2)))
    touched = []
    try:
        for row in rows:
            touched.append(row)
            _set(book, row, row['new'])
            if current_value(book, row['kind'], row['key']) != row['new']:
                raise PanelsError('Не вдалося записати поле «' + row['label'] + '».')
    except Exception as error:
        rollback_errors = []
        for row in reversed(touched):
            try:
                _set(book, row, row['old'])
            except Exception as rollback_error:
                rollback_errors.append(text(rollback_error))
        suffix = ('\nНе всі поля вдалося відновити. Копія: ' + path) if rollback_errors else ''
        raise PanelsError(text(error) + suffix)
    # Keep the original snapshot intact, including if the disk becomes full.
    return path


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='Read a public Panels book card as JSON.')
    parser.add_argument('url')
    parser.add_argument('--html', help='Parse a saved HTML page instead of fetching it.')
    args = parser.parse_args()
    if args.html:
        with io.open(args.html, encoding='utf-8-sig') as handle:
            result = parse_book(handle.read(), args.url)
    else:
        result = PanelsClient().fetch_book(args.url)
    print(json.dumps(result, ensure_ascii=False, indent=2))
