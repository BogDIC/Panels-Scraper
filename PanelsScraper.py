# -*- coding: utf-8 -*-
# © BogDIC
"""Panels Scraper for ComicRack CE. Optional context command and modeless edition cover preview."""
import clr
import re
import time
import datetime
clr.AddReference('System')
clr.AddReference('System.Windows.Forms')
clr.AddReference('System.Drawing')
from System import Environment, Guid, DateTime, String, Array, Char, Action, Object, Byte, AppDomain
from System.IO import Path, Directory, File, FileInfo, StreamReader, MemoryStream
from System.Threading import Thread
from System.Net import WebUtility, HttpWebRequest, DecompressionMethods
from System.Text import Encoding, UTF8Encoding, StringBuilder
from System.Text.RegularExpressions import Regex, RegexOptions
from System.Windows.Forms import DataGridViewColumnSortMode
from System.ComponentModel import BackgroundWorker
from System.Drawing import Size, Point, ContentAlignment, SystemColors, Color, Image, Bitmap
from System.Windows.Forms import (Form, Label, TextBox, Button, CheckBox, ComboBox, ComboBoxStyle,
    Control, MethodInvoker, FormWindowState, Screen, Cursor, Timer, ToolStrip, ToolStripButton,
    ToolStripMenuItem, LinkLabel, OpenFileDialog, DialogResult,
    PictureBox, PictureBoxSizeMode, CloseReason, FormBorderStyle,
    TableLayoutPanel, FlowLayoutPanel, Panel, Padding, DockStyle, AnchorStyles,
    AutoScaleMode, FormStartPosition, DataGridView, DataGridViewCheckBoxColumn, DataGridViewTextBoxColumn,
    DataGridViewAutoSizeColumnsMode, DataGridViewSelectionMode, SizeType, RowStyle,
    ColumnStyle, ScrollBars, FlowDirection, DataGridViewEditMode)

VERSION = '0.3.0'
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
    # IronPython 2.7.4 exposes a .NET String as str. unicode(value)
    # attempts an ASCII conversion even when the value is already Unicode.
    if value is None:
        return ''
    if isinstance(value, basestring):
        return value
    return '%s' % value


def clean(value):
    return re.sub(r'\s+', ' ', text(value)).strip()


class PanelsError(Exception):
    pass


def _data_dir():
    return Path.Combine(Environment.GetFolderPath(
        Environment.SpecialFolder.LocalApplicationData), 'PanelsScraper')


def _log(stage, error=None):
    # Only fixed stage names, counts and exception types. No titles, paths,
    # addresses or raw exceptions in the support log.
    try:
        folder = _data_dir()
        Directory.CreateDirectory(folder)
        path = Path.Combine(folder, 'launch.log')
        line = DateTime.Now.ToString('yyyy-MM-dd HH:mm:ss.fff') + ' v' + VERSION
        line += ' T' + text(Thread.CurrentThread.ManagedThreadId) + ' ' + stage
        if error is not None:
            line += ' ' + type(error).__name__
        line += '\r\n'
        if File.Exists(path) and FileInfo(path).Length >= 65536:
            File.WriteAllText(path, line, UTF8Encoding(False))
        else:
            File.AppendAllText(path, line, UTF8Encoding(False))
    except Exception:
        # An unavailable log must never prevent a dialog from opening.
        pass


def _options():
    values = {'cover':True, 'direct':True}
    try:
        path = Path.Combine(_data_dir(), 'options.ini')
        if File.Exists(path):
            for line in File.ReadAllLines(path):
                key, unused, value = text(line).partition('=')
                if key in values and value in ('0', '1'):
                    values[key] = value == '1'
    except Exception as error:
        _log('options_read_error', error)
    return values


def _store_options(cover, direct):
    # Keep these outside the replaced plugin directory, separately from the
    # "overwrite" checkbox which must always reset for each new book.
    folder = _data_dir()
    Directory.CreateDirectory(folder)
    path = Path.Combine(folder, 'options.ini')
    tmp = path + '.' + Guid.NewGuid().ToString('N') + '.tmp'
    try:
        content = 'cover=%d\r\ndirect=%d\r\n' % (int(cover), int(direct))
        File.WriteAllText(tmp, content, UTF8Encoding(False))
        if File.Exists(path):
            File.Replace(tmp, path, None)
        else:
            File.Move(tmp, path)
    finally:
        if File.Exists(tmp):
            File.Delete(tmp)


def normalize_book_url(value):
    value = clean(value)
    match = re.match(r'^(?:https?://)?(?:www\.)?panels\.in\.ua(/collections/books/items/[A-Za-z0-9_-]+)/?(?:[?#][^\s]*)?$', value, re.I)
    if not match:
        raise PanelsError('Скопіюйте посилання з картки видання на Panels. '
                          'В адресі має бути /collections/books/items/.')
    return BASE + match.group(1)


def json_codec():
    # The .NET Framework serializer is only needed when loading/saving data.
    clr.AddReference('System.Web.Extensions')
    from System.Web.Script.Serialization import JavaScriptSerializer
    return JavaScriptSerializer()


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


# Only the public book card is parsed. Script/style code is never evaluated.
_TAGS = Regex(r"""<!--.*?-->|<(?<end>/?)(?<tag>[a-zA-Z][\w:-]*)(?<attrs>(?:[^>"']|"[^"]*"|'[^']*')*)>|(?<data>[^<]+)|<""", RegexOptions.Singleline)
_ATTRS = Regex(r"""(?<key>[\w:-]+)\s*=\s*(?:"(?<val>[^"]*)"|'(?<val>[^']*)'|(?<val>[^\s>]+))""")
_SKIP = Regex(r"""<(script|style|noscript|svg|iframe|template)\b[^>]*>.*?</\1\s*>|<!--.*?-->""",
              RegexOptions.Singleline | RegexOptions.IgnoreCase)


class Tree(object):
    def __init__(self, html):
        self.root = Node('document')
        stack = [self.root]
        for tag in _TAGS.Matches(_SKIP.Replace(html, '')):
            g = tag.Groups
            if g['data'].Success:
                stack[-1].children.append(WebUtility.HtmlDecode(g['data'].Value))
                continue
            name = g['tag'].Value.lower()
            if not name:
                continue
            if g['end'].Value:
                for i in range(len(stack) - 1, 0, -1):
                    if stack[i].tag == name:
                        del stack[i:]
                        break
                continue
            raw = g['attrs'].Value
            attrs = {}
            if name in ('a', 'img'):
                for attr in _ATTRS.Matches(raw):
                    key = attr.Groups['key'].Value.lower()
                    if key in ('href', 'src', 'alt'):
                        attrs[key] = WebUtility.HtmlDecode(attr.Groups['val'].Value)
            node = Node(name, attrs, stack[-1])
            stack[-1].children.append(node)
            if name not in VOID and not raw.rstrip().endswith('/'):
                if len(stack) > 120:
                    raise PanelsError('Сторінка надто складна для обробки.')
                stack.append(node)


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


def _json_book(html):
    pattern = Regex(r"""<script\b[^>]*\btype\s*=\s*["']application/ld\+json["'][^>]*>(.*?)</script\s*>""",
                    RegexOptions.IgnoreCase | RegexOptions.Singleline)
    for match in pattern.Matches(html):
        try:
            root = json_codec().DeserializeObject(match.Groups[1].Value)
            if root.ContainsKey('@type') and root['@type'] == 'Book':
                return dict((k, text(root[k])) for k in ('name','isbn','image','description','inLanguage')
                            if root.ContainsKey(k) and isinstance(root[k], basestring))
        except Exception:
            # The visible card also contains the title, description and ISBN.
            continue
    return {}


def parse_book(html, url):
    url = normalize_book_url(url)
    region = Regex.Match(html, r'(?is)<main\b[^>]*>.*?</main\s*>')
    html = region.Value if region.Success else html
    schema = _json_book(html)
    main = Tree(html).root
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
        ('Обкладинка', 'CoverArtist'), ('Малюнок обкладинки', 'CoverArtist'), ('Редактура', 'Editor'),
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
    tags, linked = [], {}
    for a in main.all('a'):
        href = a.attrs.get('href','')
        if href.startswith('/collections/books/items/'):
            other = BASE + href
            img = next(a.all('img'), None)
            label = clean(img.attrs.get('alt')) if img is not None else ''
            if label and _SITEMAP_ITEM.IsMatch(other):
                linked[other] = label[:300]
        if re.search(r'(?:[?&])fg=field_3(?:%3a|:)', a.attrs.get('href', ''), re.I):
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
    image = clean(schema.get('image'))
    if not _is_cover_url(image):
        # Never take a recommendation or another volume's thumbnail as
        # the cover. Look for a photo with this exact book title.
        for picture in main.all('img'):
            src = picture.attrs.get('src', '')
            if _is_cover_url(src) and clean(picture.attrs.get('alt')) == title:
                image = src
                break
    if image.startswith('https://'):
        custom['Panels.CoverURL'] = image
    return {'url': url, 'title': title, 'fields': fields, 'custom': custom, 'linked': linked}


def allowed_by_robots(rules, url):
    _check_download_url(url)
    path = url[len(BASE):]
    groups, agents, entries = [], [], []
    for raw in rules.lstrip(u'\ufeff').splitlines():
        name, sep, val = raw.split('#', 1)[0].partition(':')
        name, val = name.strip().lower(), val.strip()
        if not sep:
            continue
        if name == 'user-agent':
            if entries:
                groups.append((agents, entries))
                agents, entries = [], []
            if val:
                agents.append(val.lower())
        elif agents and name in ('allow', 'disallow'):
            entries.append((name, val))
    if agents:
        groups.append((agents, entries))
    if not groups:
        raise PanelsError('Не вдалося прочитати правила доступу Panels. Спробуйте пізніше.')
    specific = [items for names, items in groups if 'panelsscraper' in names]
    matches = specific or [items for names, items in groups if '*' in names]
    best, allowed = -1, True
    for items in matches:
        for name, rule in items:
            if not rule:
                continue
            anchored = rule.endswith('$')
            rule = rule[:-1] if anchored else rule
            parts = rule.split('*')
            if len(parts) > 16 or len(rule) > 1024:
                raise PanelsError('Не вдалося перевірити правила Panels.')
            # Match '*' as a wildcard without interpreting arbitrary regular expressions.
            if not path.startswith(parts[0]):
                continue
            pos = len(parts[0])
            ok = True
            if len(parts) == 1:
                ok = not anchored or path == parts[0]
            else:
                for index, part in enumerate(parts[1:]):
                    if anchored and index == len(parts) - 2:
                        ok = path.endswith(part) and len(path) - len(part) >= pos
                        break
                    nextpos = path.find(part, pos)
                    if nextpos < 0:
                        ok = False
                        break
                    pos = nextpos + len(part)
            size = len(rule.replace('*', ''))
            if ok and (size > best or (size == best and name == 'allow')):
                best, allowed = size, name == 'allow'
    return allowed


# Only these HTTPS resources are ever requested. In particular the search
# string, file name and metadata stay in the local matching code.
ROBOTS = BASE + '/robots.txt'
SITEMAP = BASE + '/sitemap.xml'
ITEM = BASE + '/collections/books/items/'
MAP_LIMIT = 8 * 1024 * 1024
MAP_TTL = 15 * 60
_MAP_CACHE = None
_CACHE_ERROR = ('Не вдалося прочитати каталог «Панельок». '
                'Спробуйте пізніше або вставте посилання на картку видання.')
# The sitemap uses a uniform transliteration, also at the start of words.
_LATIN = dict(zip('абвгґдеєжзиіїйклмнопрстуфхцчшщьюя',
                  'a b v h g d e ie zh z y i i i k l m n o p r s t u f kh ts ch sh shch - iu ia'.split()))
_LATIN['ь'] = ''
_LATIN.update({'ё':'io', 'ы':'y', 'э':'e', 'ъ':''})
_KINDS = frozenset(['tom','knyha','omnibus','vypusk','chastyna'])
_MARKS = {'t':'tom', 'vol':'tom', 'volume':'tom', 'kn':'knyha', 'book':'knyha',
          'vyp':'vypusk', 'issue':'vypusk', 'part':'chastyna', 'ch':'chastyna'}
_ORDINAL = {'persha':'1','pershyi':'1','druha':'2','druhyi':'2','tretia':'3','tretii':'3',
            'chetverta':'4','chetvertyi':'4'}
_ROMAN = 'i ii iii iv v vi vii viii ix x xi xii xiii xiv xv xvi xvii xviii xix xx'.split()
_SITEMAP_ITEM = Regex(r'^https://www\.panels\.in\.ua/collections/books/items/[a-zA-Z0-9_-]{1,400}$')
_YEAR = re.compile(r'[\[(]\s*((?:19|20)\d\d)\s*[\])]')
_EDITION = re.compile(r'видання|наклад|обкладин|перевид|омнібус|\bтом\b|випуск|книга|\bчастина\b|спецвипуск|додрук|делюкс|\bvol\b', re.U)


def _tidy_name(value):
    # Keep edition qualifiers, issue numbers, years that are part of a title
    # (e.g. 1984) and normal words. Strip common packaging/scanning labels.
    def bracket(m):
        v = clean(m.group(1))
        if _EDITION.search(v.lower()):
            return ' ' + v + ' '
        if re.match(r'^(?:19|20)\d\d$',v):
            return ' '
        if re.match(r'^[#№]?\s*\d{1,4}$',v):
            return ' ' + v + ' '
        return ' '
    value = re.sub(r'[\[(]([^\[\]()]{1,150})[\])]', bracket, value.replace('_',' '))
    value = re.sub(r'(?i)\s+(?:digital|укр|ua|ukr|hq|hd|скан|scan|pdf|cb[rz7]|\d{3,4}dpi)\s*$', '', value)
    value = re.sub(r'(?i)(?<!\w)(?:v|vol\.?|т\.)\s*(?=\d)', 'Том ', value)
    value = re.sub(r'(?i)(?<!\w)(?:кн\.|вип\.|ч\.|книга|том|випуск|омнібус|частина)(?=\d)',
                   lambda m: m.group(0) + ' ', value)
    value = re.sub(r'(?i)(\d+)\s+(?:з|із|of)\s+\d+\b', r'\1', value)
    # A publication year after a volume or issue designation is not part
    # of its number. Keep years that actually form part of the title.
    if re.search(r'\d\D+(?:19|20)\d{2}\s*$',value):
        value = re.sub(r'[\s.\-–—]+(?:19|20)\d{2}\s*$','',value)
    return clean(value.strip(' ._-–—'))


def _tokens(value):
    raw = ''.join(_LATIN.get(c,c) for c in value.lower())
    return _canonical(re.findall(r'[a-z0-9]+', raw))


def _canonical(parts):
    result = []
    for i, word in enumerate(parts):
        if word.isdigit():
            word = word.lstrip('0') or '0'
        elif word in _MARKS and i+1 < len(parts) and (parts[i+1].isdigit() or parts[i+1] in _ROMAN):
            word = _MARKS[word]
        elif result and result[-1] in _KINDS:
            if word in _ORDINAL:
                word = _ORDINAL[word]
            elif word in _ROMAN:
                word = str(_ROMAN.index(word)+1)
        if word:
            result.append(word)
    return tuple(result)


def _signature(parts):
    # Preserve explicit том/книга/випуск in the detailed comparison. Also
    # prepare a key where "001", "№ 1" and "Том 1" can lead to the same page.
    compact, marked = [], []
    for i, word in enumerate(parts):
        if word in _KINDS and i+1 < len(parts) and parts[i+1].isdigit():
            marked.append((word,parts[i+1]))
        else:
            compact.append(word)
    return (tuple(compact), tuple(marked))


def parse_catalog(xml):
    # Parse a complete document. Never treat a truncated XML, a challenge
    # page, a sitemap index or a changed site layout as zero search results.
    try:
        clr.AddReference('System.Xml')
        from System.Xml import XmlReader, XmlReaderSettings, DtdProcessing, XmlDocument
        from System.IO import StringReader
        options = XmlReaderSettings()
        options.DtdProcessing = DtdProcessing.Prohibit
        options.XmlResolver = None
        options.MaxCharactersInDocument = MAP_LIMIT
        doc = XmlDocument()
        doc.XmlResolver = None
        source = StringReader(xml)
        reader = XmlReader.Create(source, options)
        try:
            doc.Load(reader)
        finally:
            reader.Dispose()
            source.Dispose()
        root = doc.DocumentElement
        if root.LocalName != 'urlset':
            raise PanelsError(_CACHE_ERROR)
        entries, by_word = [], {}
        known = set()
        for loc in root.GetElementsByTagName('loc',root.NamespaceURI):
            if loc.ParentNode.LocalName != 'url':
                continue
            url = loc.InnerText.strip().rstrip('/')
            if not url.startswith(ITEM) or url in known:
                continue
            if not _SITEMAP_ITEM.IsMatch(url):
                raise PanelsError(_CACHE_ERROR)
            known.add(url)
            parts = _canonical(url[len(ITEM):].lower().replace('_','-').split('-'))
            compact, marked = _signature(parts)
            entry = (url, parts, compact, marked)
            entries.append(entry)
            for word in set(compact):
                by_word.setdefault(word,[]).append(entry)
        if not entries:
            raise PanelsError(_CACHE_ERROR)
        _log('index_ready count=' + text(len(entries)))
        return by_word
    except PanelsError:
        raise
    except Exception as error:
        _log('index_error', error)
        raise PanelsError(_CACHE_ERROR)


def rank_matches(index, query):
    parts = _tokens(query)
    compact, marked = _signature(parts)
    if not compact:
        return []
    # An uncommon word restricts candidates without scanning the catalog.
    anchor = min(compact, key=lambda t: len(index.get(t, ())))
    base = index.get(anchor, ())
    ranks = []
    for url, full, cand, marks in base:
        if len(cand) < len(compact) or not all(w in cand for w in compact):
            continue
        if any((kind,n) not in marks and any(v==n for k,v in marks) for kind,n in marked):
            continue
        nums = [p for p in compact if p.isdigit()]
        if nums and marks and not any(v in nums for k,v in marks) and not marked:
            # Years/numbers that actually belong to the title are still valid.
            if not all(p in cand and cand.index(p) < cand.index(marks[0][1]) for p in nums):
                continue
        if marked and not all((k,n) in marks or (not marks and n in cand) for k,n in marked):
            continue
        if parts == full:
            group = 0
        elif compact == cand:
            group = 1
        elif cand[:len(compact)] == compact:
            group = 2
        elif len(compact) == 1 and len(compact[0]) < 3:
            continue
        elif any(cand[j:j+len(compact)] == compact for j in range(1, len(cand)-len(compact)+1)):
            group = 3
        else:
            # ComicRack may store the issue number after a subtitle.
            wanted = [p for p in compact if not p.isdigit()]
            other = [p for p in cand if not p.isdigit()]
            if len(wanted) < 1 or not any(other[j:j+len(wanted)] == wanted
                                           for j in range(len(other)-len(wanted)+1)):
                continue
            group = 4
        if not any(not w.isdigit() for w in compact) and group > 0:
            continue
        num = next((int(p) for p in cand if p.isdigit() and len(p)<7),9999999)
        ranks.append((group, num, len(cand), url))
    ranks.sort()
    # A prefix is more specific than the same word inside another series.
    if ranks and ranks[0][0] <= 2:
        ranks = [r for r in ranks if r[0] <= 2 or r[0] == 4]
    return ranks


def query_names(book):
    title = _book_text(book,'Title')
    series = _book_text(book,'Series')
    if '\\' in series or re.match(r'^(?:[A-Za-z]:/|/)', series):
        series = ''
    filename = _basename(_book_text(book,'FilePath')) or _basename(_book_text(book,'FileName'))
    filename = re.sub(r'(?i)\.(?:pdf|cb[rz7t]|zip|rar|7z|tar|epub)$','',filename)
    filename = _tidy_name(filename)
    title, series = _tidy_name(title), _tidy_name(series)
    number = _book_text(book,'Number').strip('№# ')
    if not re.match(r'^\d{1,5}$',number):
        number = ''
    elif number:
        number = number.lstrip('0') or '0'
    # Prefer explicit book metadata. A numbered filename can make a generic
    # series much more precise; never silently drop a requested book number.
    names = []
    if title and series and '-'.join(_tokens(series)) not in '-'.join(_tokens(title)):
        names.append(series + ' ' + title)
    if title or series:
        names.append(title or series)
    names = unique([n + ' №' + number if number and number not in _tokens(n) and
                    not _signature(_tokens(n))[1] else n for n in names])
    ft = _tokens(filename)
    if filename and names:
        main = _tokens(names[0])
        cf, mf = _signature(ft)
        cm, mm = _signature(main)
        if (cf[:len(cm)] == cm and len(cm)>0 and
              (len(cf)>len(cm) or (mf and not mm)) and (not mm or mm==mf)):
            if any(t.isdigit() and t not in cm for t in cf):
                names = [filename]
            else:
                names.insert(0,filename)
        elif (not number or number in ft) and (not mm or mm==mf):
            if all(t in cf for t in cm if t.isdigit()):
                names.append(filename)
    elif filename:
        names.append(filename)
    # Allow a scan group in a suffix after an explicit book number.
    # Do not strip a subtitle if the full name already matches the index.
    if filename in names:
        prefix = re.match(r'^(.+?\d+)\s+[-–—]\s+.+$',filename)
        if prefix and (not number or number in _tokens(prefix.group(1))):
            names.append(prefix.group(1))
    return unique(names)


class MissingCard(PanelsError):
    pass


def _edition_name(metadata):
    parts = [metadata['title']]
    for key in ('Year','Publisher'):
        value = clean(metadata['fields'].get(key))
        if value:
            parts.append(value)
    return '  ·  '.join(parts)


class PanelsClient(object):
    """One serial background worker per dialog. Only public sitemap and book cards."""
    def __init__(self, downloader=None, pause=1.2):
        self.downloader = downloader or download
        self.pause, self.last_request = pause, 0
        self.robots, self.rules_time = None, 0
        self.cache, self.names = {}, {}
        self.stopped = False

    def _get(self, url):
        _check_download_url(url)
        if url != ROBOTS:
            if self.robots is None or time.time()-self.rules_time > MAP_TTL:
                self.robots = self._get(ROBOTS)
                self.rules_time = time.time()
            if not allowed_by_robots(self.robots, url):
                raise PanelsError('Правила «Панельок» не дозволяють автоматично читати цю сторінку.')
        delay = self.pause - (time.time() - self.last_request)
        if 0 < delay <= self.pause:
            time.sleep(delay)
        if self.stopped:
            raise PanelsError('Пошук припинено.')
        self.last_request = time.time()
        result = self.downloader(url)
        if self.stopped:
            raise PanelsError('Пошук припинено.')
        return result

    def catalog(self):
        global _MAP_CACHE
        # Cache only a successfully parsed index in memory in this script
        # engine. No saved book metadata or file names in this index.
        previous = _MAP_CACHE
        if previous and self.downloader is previous[0] and 0 <= time.time() - previous[1] < MAP_TTL:
            return previous[2]
        index = parse_catalog(self._get(SITEMAP))
        _MAP_CACHE = (self.downloader, time.time(), index)
        return index

    def fetch_book(self, url):
        url = normalize_book_url(url)
        if url not in self.cache:
            _log('fetch')
            result = parse_book(self._get(url), url)
            self.names.update(result.pop('linked', {}))
            self.names[url] = result['title']
            if len(self.cache) >= 50:
                self.cache.clear()
            self.cache[url] = result
        return self.cache[url]

    def _choices(self, urls):
        return [(u, _edition_name(self.cache[u]) if u in self.cache else self.names[u])
                for u in urls if u in self.names]

    def _expand(self, urls, count):
        # Most cards name the other volumes of their series. Reuse those
        # labels. Fetch a small number of unlabelled cards only on demand.
        for u in urls:
            if u not in self.names:
                if count <= 0:
                    break
                self.fetch_book(u)
                count -= 1
        return {'choices': self._choices(urls), 'pending': [u for u in urls if u not in self.names]}

    def run(self, work):
        kind = work['kind']
        if kind == 'more':
            return self._expand(work['urls'], 3)
        if kind in ('link','choice'):
            return {'card':self.fetch_book(work['url'])}
        saved = work.get('saved')
        if saved:
            try:
                return {'card':self.fetch_book(saved), 'saved':True}
            except MissingCard:
                if not work['names']:
                    raise
                _log('saved_card_gone')
        if not work['names']:
            raise PanelsError('Вкажіть назву коміксу, серію з номером або адресу картки «Панельок».')
        index = self.catalog()
        for name in work['names']:
            found = rank_matches(index, name)
            if found:
                break
        if not found:
            return {'empty':True}
        urls = [r[3] for r in found]
        _log('matches count=' + text(len(urls)))
        card = self.fetch_book(urls[0])
        year = work.get('year', '')
        # Never apply or infer an issue from the first entry of a series.
        # Exact title or one numbered representative can be previewed when
        # other results are optional variants. A tied rank needs a choice.
        primary = (len(found)==1 or
                   (found[0][0] <= 1 and found[1][0] > found[0][0]))
        if len(found)>1 and year and year != text(card['fields'].get('Year')):
            primary = False
            if found[0][0] <= 1 and len(found) <= 4:
                editions = [card] + [self.fetch_book(u) for u in urls[1:]]
                by_year = [c for c in editions if text(c['fields'].get('Year')) == year]
                if len(by_year) == 1:
                    primary, card = True, by_year[0]
        extra = 1 if not primary and len(self._choices(urls)) < 2 else 0
        result = self._expand(urls, extra)
        result['count'] = len(found)
        result['matched'] = name
        if primary:
            result['card'] = card
            result['year_differs'] = bool(year and year != text(card['fields'].get('Year','')))
        return result


def _check_download_url(url):
    if url in (ROBOTS, SITEMAP):
        return
    if normalize_book_url(url) != url:
        raise PanelsError('Неприпустима адреса запиту.')


def download(url):
    _check_download_url(url)
    limit = MAP_LIMIT if url == SITEMAP else MAX_BYTES
    step = ('правила доступу' if url == ROBOTS else
            ('каталог «Панельок»' if url == SITEMAP else 'картку видання'))
    response = None
    try:
        req = HttpWebRequest.Create(url)
        req.UserAgent = USER_AGENT
        req.Accept = 'application/xml,text/xml;q=0.9' if url == SITEMAP else 'text/html,text/plain;q=0.9'
        req.Timeout = req.ReadWriteTimeout = 25000
        req.AllowAutoRedirect = False
        req.AutomaticDecompression = DecompressionMethods.GZip | DecompressionMethods.Deflate
        response = req.GetResponse()
        if int(response.StatusCode) != 200:
            raise PanelsError('Сайт повернув HTTP ' + text(int(response.StatusCode)) + '.')
        if response.ContentLength > limit:
            raise PanelsError('Відповідь сайту завелика.')
        reader = StreamReader(response.GetResponseStream(), Encoding.UTF8)
        try:
            buffer = Array.CreateInstance(Char, 8192)
            chunks, size = StringBuilder(), 0
            while True:
                count = reader.Read(buffer, 0, buffer.Length)
                if not count:
                    break
                size += count
                if size > limit:
                    raise PanelsError('Відповідь сайту завелика.')
                chunks.Append(buffer, 0, count)
            return chunks.ToString().lstrip(u'\ufeff')
        finally:
            reader.Dispose()
    except PanelsError:
        raise
    except Exception as error:
        response = getattr(error, 'Response', None)
        if response is not None and hasattr(response, 'StatusCode'):
            code = int(response.StatusCode)
            if code in (404,410) and url.startswith(ITEM):
                raise MissingCard('Картка за цим посиланням недоступна. Уточніть назву й повторіть пошук.')
            if code == 429:
                raise PanelsError('«Панельки» тимчасово обмежили запити. Повторіть пошук пізніше.')
            raise PanelsError('Не вдалося завантажити ' + step + ' (HTTP ' + text(code) +
                              '). Спробуйте пізніше.')
        raise PanelsError('Не вдалося завантажити ' + step +
                          '. Перевірте з’єднання або спробуйте пізніше.\r\n' + text(error))
    finally:
        if response is not None:
            response.Close()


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
            if kind == 'custom' and not (hasattr(book, 'GetCustomValue') and hasattr(book, 'SetCustomValue')):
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
                              'Повторіть пошук і звірте дані.')
    Directory.CreateDirectory(backup_dir)
    path = Path.Combine(backup_dir, DateTime.UtcNow.ToString('yyyyMMddTHHmmssZ') +
                        '-' + Guid.NewGuid().ToString('N') + '.json')
    record = {'version': VERSION, 'source': url, 'status': 'before_apply',
              'book_id': text(getattr(book, 'Id', '')),
              'file_path': text(getattr(book, 'FilePath', '')), 'changes': rows}
    File.WriteAllText(path, json_codec().Serialize(record), UTF8Encoding(False))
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


def show_error(owner, error):
    _log('action_error', error)
    detail = text(getattr(error, 'Message', None) or error)
    owner.status.Text = 'Помилка. ' + detail


def _book_text(book, key):
    try:
        return clean(getattr(book, key, ''))
    except Exception as error:
        _log('unavailable_' + key, error)
        return ''


def _basename(path):
    return path.replace('\\', '/').rsplit('/', 1)[-1]


def previous_url(book):
    candidates = [_book_text(book, 'Web')]
    try:
        if hasattr(book, 'GetCustomValue'):
            candidates.insert(0, text(book.GetCustomValue('Panels.URL')))
    except Exception as error:
        _log('unavailable_custom_url', error)
    for candidate in candidates:
        for found in [candidate] + re.findall(r'https?://[^\s<>"\']+', candidate):
            try:
                return normalize_book_url(found)
            except PanelsError:
                continue
    return ''


def button(label, handler, width=115):
    result = Button()
    result.Text = label
    result.Size = Size(width, 30)
    result.Margin = Padding(4)
    result.Click += handler
    return result


class FullTextDialog(Form):
    def __init__(self, label, value):
        Form.__init__(self)
        self.Text = label
        self.AutoScaleMode = AutoScaleMode.Font
        self.StartPosition = FormStartPosition.CenterParent
        self.Size, self.MinimumSize = Size(720, 500), Size(480, 320)
        self.Padding = Padding(12)
        content = TextBox()
        content.Multiline, content.ReadOnly = True, True
        content.ScrollBars = ScrollBars.Vertical
        content.Dock = DockStyle.Fill
        content.Text = text(value).replace('\r\n', '\n').replace('\n', '\r\n')
        close = Button()
        close.Text, close.Dock, close.Height = 'Закрити', DockStyle.Bottom, 32
        close.Click += self.on_done
        self.Controls.Add(content)
        self.Controls.Add(close)
        self.AcceptButton = close
        self.CancelButton = close

    def on_done(self, sender, event):
        self.Close()


def _book_key(book):
    try:
        path = text(getattr(book, 'FilePath', ''))
        if path:
            return 'path:' + path.lower()
    except Exception:
        pass
    return 'id:' + (_book_text(book, 'Id') or text(id(book)))


def _different(books, known=None):
    seen = set(known or [])
    result = []
    for book in books:
        if book is None:
            continue
        key = _book_key(book)
        if key not in seen:
            result.append(book)
            seen.add(key)
    return result


# Public CDN used by the book cards. No arbitrary links, local files,
# HTTP redirects, metadata from other book records or external viewers.
_COVER_ROOT = 'https://pub-24f095c431e644d28901f47df2584582.r2.dev/items/books/'
_COVER_LIMIT = 12 * 1024 * 1024


def _is_cover_url(url):
    return (isinstance(url, basestring) and len(url) < 2048 and url.startswith(_COVER_ROOT)
            and bool(re.match(r'^[A-Za-z0-9_~%+.-]+(?:\?[^\s#\\]*)?$', url[len(_COVER_ROOT):]))
            and '..' not in url and not re.search(r'%(?:2e|2f|5c)', url, re.I))


def _fetch_cover(job):
    if job.stopped or not _is_cover_url(job.url):
        return None
    req = HttpWebRequest.Create(job.url)
    req.UserAgent = USER_AGENT
    req.Accept = 'image/jpeg,image/png,image/webp'
    req.Timeout = req.ReadWriteTimeout = 15000
    req.AllowAutoRedirect = False
    response = None
    output = MemoryStream()
    job.request = req
    try:
        if job.stopped:
            return None
        response = req.GetResponse()
        if int(response.StatusCode) != 200 or response.ContentLength > _COVER_LIMIT:
            raise PanelsError('cover_response')
        stream = response.GetResponseStream()
        block = Array.CreateInstance(Byte, 32768)
        while not job.stopped:
            count = stream.Read(block, 0, block.Length)
            if not count:
                return output.ToArray()
            if output.Length + count > _COVER_LIMIT:
                raise PanelsError('cover_too_large')
            output.Write(block, 0, count)
    except Exception as error:
        if response is None:
            response = getattr(error, 'Response', None)
        raise
    finally:
        job.request = None
        output.Dispose()
        if response is not None:
            response.Close()


def _image_kind(data):
    # Reject oversized raster dimensions before asking the native decoder
    # to allocate a bitmap. Only the three formats used by the site.
    n = data.Length
    if n < 30 or n > _COVER_LIMIT:
        raise PanelsError('cover_size')
    def le(i, k):
        return sum(int(data[i+j]) << (j*8) for j in range(k))
    def big(i, k):
        return sum(int(data[i+j]) << ((k-j-1)*8) for j in range(k))
    width = height = 0
    if big(0,4) == 0x89504e47 and big(4,4) == 0x0d0a1a0a:
        kind = 'png'
        width, height = big(16,4), big(20,4)
    elif big(0,2) == 0xffd8:
        kind = 'jpg'
        pos = 2
        while pos+9 < n and data[pos] == 255:
            marker = int(data[pos+1])
            if marker == 255:
                pos += 1
                continue
            if marker in (0xc0,0xc1,0xc2,0xc3,0xc5,0xc6,0xc7,0xc9,0xca,0xcb,0xcd,0xce,0xcf):
                width, height = big(pos+7,2), big(pos+5,2)
                break
            length = big(pos+2,2)
            if marker in (0xd9,0xda) or length < 2:
                break
            pos += length + 2
    elif Encoding.ASCII.GetString(data,0,4) == 'RIFF' and Encoding.ASCII.GetString(data,8,4) == 'WEBP':
        kind = 'webp'
        fmt = Encoding.ASCII.GetString(data,12,4)
        if fmt == 'VP8X':
            width, height = 1+le(24,3), 1+le(27,3)
        elif fmt == 'VP8 ':
            width, height = le(26,2) & 16383, le(28,2) & 16383
        elif fmt == 'VP8L':
            bits = le(21,4)
            width, height = 1+(bits & 16383), 1+((bits >> 14) & 16383)
    if not width or not height or max(width, height) > 12000 or width*height > 24000000:
        raise PanelsError('cover_format')
    return kind


def _decode_cover(data):
    if _image_kind(data) == 'webp':
        from cYo.Projects.ComicRack.Engine.IO.Provider import WebpImage
        return WebpImage.DecodeFromBytes(data, data.Length)
    stream = MemoryStream(data, False)
    original = None
    try:
        original = Image.FromStream(stream)
        return Bitmap(original)
    finally:
        if original is not None:
            original.Dispose()
        stream.Dispose()


class CoverJob(object):
    """Each result belongs to just one preview. Never block the metadata worker."""
    def __init__(self, url, complete):
        self.url, self.complete = url, complete
        self.request, self.stopped = None, False
        self.worker = BackgroundWorker()
        self.worker.DoWork += self.load
        self.worker.RunWorkerCompleted += self.finish

    def stop(self):
        self.stopped = True
        self.complete = None
        request = self.request
        if request is not None:
            try:
                request.Abort()
            except Exception:
                pass

    def load(self, sender, event):
        data = _fetch_cover(self)
        if data is not None and not self.stopped:
            event.Result = _decode_cover(data)

    def finish(self, sender, event):
        try:
            img = event.Result if event.Error is None else None
            if self.stopped or self.complete is None:
                if img is not None:
                    img.Dispose()
                return
            if event.Error is not None:
                _log('cover_error', event.Error)
            self.complete(self, img)
        finally:
            self.complete = None
            self.worker.Dispose()


def _side_space(screen, minimum):
    space = screen.Width - minimum - 24
    if space < 184:
        return 0
    return min(420, max(250, int(screen.Width*0.26)), space)


class CoverWindow(Form):
    def __init__(self):
        Form.__init__(self)
        self.Name = 'PanelsCoverWindow'
        self.ShowInTaskbar = self.ShowIcon = False
        self.StartPosition = FormStartPosition.Manual
        self.FormBorderStyle = FormBorderStyle.SizableToolWindow
        self.MinimumSize = Size(176, 240)
        self.Padding = Padding(5)
        self.BackColor = Color.FromArgb(30, 32, 36)
        self.picture = PictureBox()
        self.picture.Dock = DockStyle.Fill
        self.picture.SizeMode = PictureBoxSizeMode.Zoom
        self.picture.TabStop = False
        self.message = Label()
        self.message.Dock = DockStyle.Fill
        self.message.Padding = Padding(12)
        self.message.UseMnemonic = False
        self.message.TextAlign = ContentAlignment.MiddleCenter
        self.message.ForeColor = Color.WhiteSmoke
        self.Controls.Add(self.picture)
        self.Controls.Add(self.message)

    def place(self, parent):
        area = Screen.FromControl(parent).WorkingArea
        side = _side_space(area, parent.MinimumSize.Width)
        width = side or min(293, area.Width//2)
        right = area.Right - parent.Right - 16
        left = parent.Left - area.Left - 16
        if side and max(left, right) < side and parent.WindowState == FormWindowState.Normal:
            # The preview may have been enabled after a centered launch.
            _position(parent, parent)
            right = area.Right - parent.Right - 16
            left = parent.Left - area.Left - 16
        if max(left, right) >= 184:
            width = min(width, max(left, right))
            x = parent.Right+8 if right >= width else parent.Left-8-width
        else:
            # A maximized scraper (or a narrow monitor) has no free side.
            # Keep the floating window movable and the toolbar reachable.
            x = area.Right - width - 8
        height = min(area.Height-16, int(width*1.5)+28)
        self.Size = Size(width, height)
        y = max(area.Top+8, min(parent.Top+(parent.Height-height)//2,area.Bottom-height-8))
        self.Location = Point(x, y)

    def display(self, img=None, message=''):
        old = self.picture.Image
        self.picture.Image = img
        if old is not None and old is not img:
            old.Dispose()
        self.message.Text = message
        self.message.Visible = img is None
        self.picture.Visible = img is not None


class ScrapeDialog(Form):
    def __init__(self, books, backup_dir):
        Form.__init__(self)
        self.client, self.backup_dir = PanelsClient(), backup_dir
        self.rows, self.metadata = [], None
        self.queue, self.position = [], 0
        self.saving = False
        self.detail_window = None
        self.pending_close = False
        self.cover_window = self.cover_job = None
        self.started = self.setting_query = self.filling = False
        self.matches, self.remaining = [], []
        self.ShowInTaskbar = True
        self.Name = 'PanelsScraperWindow'
        self.Size, self.MinimumSize = Size(980, 700), Size(800, 570)
        self.AutoScaleMode = AutoScaleMode.Font
        self.StartPosition = FormStartPosition.CenterParent
        self.Padding = Padding(12)
        self.SuspendLayout()

        layout = TableLayoutPanel()
        layout.Dock = DockStyle.Fill
        layout.ColumnCount, layout.RowCount = 1, 8
        for height in (40, 34, 40, 40, 54):
            layout.RowStyles.Add(RowStyle(SizeType.Absolute, height))
        layout.RowStyles.Add(RowStyle(SizeType.Percent, 100))
        layout.RowStyles.Add(RowStyle(SizeType.Absolute, 30))
        layout.RowStyles.Add(RowStyle(SizeType.Absolute, 44))
        layout.ColumnStyles.Add(ColumnStyle(SizeType.Percent, 100))
        self.Controls.Add(layout)

        header = TableLayoutPanel()
        header.Dock, header.ColumnCount = DockStyle.Fill, 2
        header.ColumnStyles.Add(ColumnStyle(SizeType.Percent, 100))
        header.ColumnStyles.Add(ColumnStyle(SizeType.Absolute, 160))
        self.caption = Label()
        self.caption.UseMnemonic = False
        self.caption.Dock, self.caption.AutoEllipsis = DockStyle.Fill, True
        self.caption.TextAlign = ContentAlignment.MiddleLeft
        header.Controls.Add(self.caption, 0, 0)
        self.pick = button('Вибрати файл…', self.on_pick, 150)
        header.Controls.Add(self.pick, 1, 0)
        layout.Controls.Add(header, 0, 0)

        prefs = _options()
        switches = TableLayoutPanel()
        switches.Name = 'PanelsOptions'
        switches.Dock, switches.Margin = DockStyle.Fill, Padding(0)
        switches.ColumnCount, switches.RowCount = 3, 1
        switches.ColumnStyles.Add(ColumnStyle(SizeType.AutoSize))
        switches.ColumnStyles.Add(ColumnStyle(SizeType.AutoSize))
        switches.ColumnStyles.Add(ColumnStyle(SizeType.Percent, 100))
        switches.RowStyles.Add(RowStyle(SizeType.Percent, 100))
        self.show_cover = CheckBox()
        self.show_direct = CheckBox()
        for i, (box, key, label) in enumerate((
                (self.show_cover, 'cover', 'Показувати обкладинку'),
                (self.show_direct, 'direct', 'Пункт «Panels» над «Автоматизацією»'))):
            box.Name = 'PanelsOption_' + key
            box.Text = label
            box.AutoSize = True
            box.Anchor = AnchorStyles.Left
            box.Margin = Padding(4, 2, 18, 2)
            box.Checked = prefs[key]
            box.CheckedChanged += self.on_option
            switches.Controls.Add(box, i, 0)
        self.log_link = LinkLabel()
        self.log_link.Text = 'Журнал запуску'
        self.log_link.AutoSize = True
        self.log_link.Anchor = AnchorStyles.Right
        self.log_link.Margin = Padding(4, 2, 10, 2)
        self.log_link.LinkClicked += self.on_log
        switches.Controls.Add(self.log_link, 2, 0)
        layout.Controls.Add(switches, 0, 1)

        query_row = TableLayoutPanel()
        query_row.Dock, query_row.ColumnCount = DockStyle.Fill, 3
        query_row.ColumnStyles.Add(ColumnStyle(SizeType.Absolute, 100))
        query_row.ColumnStyles.Add(ColumnStyle(SizeType.Percent, 100))
        query_row.ColumnStyles.Add(ColumnStyle(SizeType.Absolute, 190))
        query_label = Label()
        query_label.Text, query_label.Dock = 'Пошук:', DockStyle.Fill
        query_label.TextAlign = ContentAlignment.MiddleLeft
        self.query = TextBox()
        self.query.AccessibleName = 'Назва для пошуку'
        self.query.Dock, self.query.Margin = DockStyle.Fill, Padding(4, 7, 4, 4)
        self.search = button('Знайти', self.on_search, 180)
        query_row.Controls.Add(query_label, 0, 0)
        query_row.Controls.Add(self.query, 1, 0)
        query_row.Controls.Add(self.search, 2, 0)
        layout.Controls.Add(query_row, 0, 2)

        edition_row = TableLayoutPanel()
        edition_row.Dock, edition_row.ColumnCount = DockStyle.Fill, 3
        edition_row.ColumnStyles.Add(ColumnStyle(SizeType.Absolute, 100))
        edition_row.ColumnStyles.Add(ColumnStyle(SizeType.Percent, 100))
        edition_row.ColumnStyles.Add(ColumnStyle(SizeType.Absolute, 190))
        edition_label = Label()
        edition_label.Text, edition_label.Dock = 'Видання:', DockStyle.Fill
        edition_label.TextAlign = ContentAlignment.MiddleLeft
        self.edition = ComboBox()
        self.edition.AccessibleName = 'Знайдені видання'
        self.edition.DropDownStyle = ComboBoxStyle.DropDownList
        self.edition.Dock, self.edition.Margin = DockStyle.Fill, Padding(4, 7, 4, 4)
        self.edition.MaxDropDownItems = 12
        self.more = button('Інші видання', self.on_more, 180)
        edition_row.Controls.Add(edition_label, 0, 0)
        edition_row.Controls.Add(self.edition, 1, 0)
        edition_row.Controls.Add(self.more, 2, 0)
        layout.Controls.Add(edition_row, 0, 3)

        self.status = TextBox()
        self.status.Multiline, self.status.ReadOnly = True, True
        self.status.ScrollBars = ScrollBars.Vertical
        self.status.TabStop = False
        self.status.Dock = DockStyle.Fill
        layout.Controls.Add(self.status, 0, 4)

        self.grid = DataGridView()
        self.grid.Dock = DockStyle.Fill
        self.grid.AllowUserToAddRows = self.grid.AllowUserToDeleteRows = False
        self.grid.RowHeadersVisible = False
        self.grid.SelectionMode = DataGridViewSelectionMode.FullRowSelect
        self.grid.MultiSelect = False
        self.grid.EditMode = DataGridViewEditMode.EditOnKeystrokeOrF2
        self.grid.AutoSizeColumnsMode = DataGridViewAutoSizeColumnsMode.Fill
        self.grid.RowTemplate.Height = 36
        flag = DataGridViewCheckBoxColumn()
        flag.Name, flag.HeaderText, flag.FillWeight = 'apply', '✓', 8
        flag.MinimumWidth = 40
        flag.SortMode = DataGridViewColumnSortMode.NotSortable
        self.grid.Columns.Add(flag)
        for name, label, weight in [('field', 'Поле', 34), ('old', 'Зараз', 50), ('new', 'З Panels', 60)]:
            column = DataGridViewTextBoxColumn()
            column.Name, column.HeaderText, column.FillWeight = name, label, weight
            column.ReadOnly = True
            column.SortMode = DataGridViewColumnSortMode.NotSortable
            self.grid.Columns.Add(column)
        self.grid.CellDoubleClick += self.on_full_text
        preview_panel = Panel()
        preview_panel.Dock = DockStyle.Fill
        self.empty_view = Label()
        self.empty_view.Dock = DockStyle.Fill
        self.empty_view.UseMnemonic = False
        self.empty_view.BackColor = SystemColors.Window
        self.empty_view.ForeColor = SystemColors.WindowText
        self.empty_view.TextAlign = ContentAlignment.MiddleCenter
        preview_panel.Controls.Add(self.grid)
        preview_panel.Controls.Add(self.empty_view)
        layout.Controls.Add(preview_panel, 0, 5)

        self.note = Label()
        self.note.Dock, self.note.TextAlign = DockStyle.Fill, ContentAlignment.MiddleLeft
        self.note.AutoEllipsis = True
        layout.Controls.Add(self.note, 0, 6)

        bottom = TableLayoutPanel()
        bottom.Dock, bottom.ColumnCount = DockStyle.Fill, 2
        bottom.Margin = Padding(0)
        bottom.RowCount = 1
        bottom.RowStyles.Add(RowStyle(SizeType.Percent, 100))
        bottom.ColumnStyles.Add(ColumnStyle(SizeType.Percent, 100))
        bottom.ColumnStyles.Add(ColumnStyle(SizeType.Absolute, 420))
        self.overwrite = CheckBox()
        self.overwrite.Text = 'Замінювати наявні дані'
        self.overwrite.AutoSize = True
        self.overwrite.Anchor = AnchorStyles.Left
        self.overwrite.CheckedChanged += self.on_overwrite
        bottom.Controls.Add(self.overwrite, 0, 0)
        actions = FlowLayoutPanel()
        actions.Margin = Padding(0)
        actions.Dock, actions.FlowDirection, actions.WrapContents = DockStyle.Fill, FlowDirection.RightToLeft, False
        self.stop = button('Завершити', self.on_stop)
        self.skip = button('Пропустити', self.on_skip)
        self.save = button('Застосувати', self.on_save, 135)
        self.save.Enabled = False
        for action in (self.stop, self.skip, self.save):
            actions.Controls.Add(action)
        bottom.Controls.Add(actions, 1, 0)
        layout.Controls.Add(bottom, 0, 7)
        self.query.TextChanged += self.on_query_changed
        self.edition.SelectedIndexChanged += self.on_edition
        self.AcceptButton = self.search
        self.CancelButton = self.stop

        self.worker = BackgroundWorker()
        self.worker.DoWork += self.download_in_background
        self.worker.RunWorkerCompleted += self.download_completed
        self.FormClosing += self.on_closing
        self.FormClosed += self.on_closed
        self.Shown += self.on_shown
        self.start_batch(books)
        self.ResumeLayout(True)

    def start_batch(self, books):
        self.queue = list(books)
        self.position = 0
        self.next_book()

    def next_book(self):
        # The target is a snapshot from the command. A later click in ComicRack
        # must never redirect a pending preview or a background download.
        book = self.queue.pop(0)
        self.position += 1
        self.book = book
        self.target = _book_key(book)
        self.was_in_library = bool(getattr(book, 'IsInContainer', False))
        self.reset_matches()
        filename = _basename(_book_text(book, 'FilePath'))
        self.queries = query_names(book)
        self.saved_url = previous_url(book)
        year = _YEAR.search(filename)
        book_year = _book_text(book,'Year')
        self.year_hint = (book_year if re.match(r'^(?:19|20)\d\d$',book_year) else
                          (year.group(1) if year else ''))
        self.initial = self.queries[0] if self.queries else ''
        self.setting_query = True
        try:
            self.query.Text = self.initial
        finally:
            self.setting_query = False
        self.caption.Text = filename or self.query.Text or 'Комікс'
        self.status.Text = 'Готую пошук…'
        if not self.was_in_library:
            self.note.Text = 'Запис може бути тимчасовим. Щоб зберегти дані, додайте комікс до бібліотеки.'
        elif filename.lower().endswith('.pdf'):
            self.note.Text = 'Відомості зберігаються в бібліотеці ComicRack. Сам PDF залишається без змін.'
        else:
            self.note.Text = 'Двічі клацніть значення, щоб переглянути його повністю.'
        self.update_position()
        _log('target ' + ('library' if self.was_in_library else 'standalone') + ' pos=' + text(self.position))

        if self.started:
            self.auto_search()

    def update_position(self):
        self.Text = ('Panels Scraper v.' + VERSION + '. by © BogDIC — ' + text(self.position) +
                     '/' + text(self.position + len(self.queue)))
        self.skip.Enabled = not self.worker.IsBusy and not self.saving

    def show_blank(self, message):
        self.grid.Visible = False
        self.empty_view.Text = message
        self.empty_view.Visible = True

    def clear_preview(self):
        self.clear_cover()
        if self.detail_window is not None and not self.detail_window.IsDisposed:
            self.detail_window.Close()
        self.detail_window = None
        self.save.Enabled = False
        self.rows, self.metadata = [], None
        self.grid.Rows.Clear()
        self.overwrite.Checked = False
        self.show_blank('Тут з’являться відомості про вибране видання.')

    def receive(self, books):
        keys = [self.target] + [_book_key(b) for b in self.queue]
        new = _different(books, keys)
        if not new:
            _log('restore')
            return
        free = (not self.queue and not self.worker.IsBusy and not self.saving and
                not self.metadata and not self.matches and self.query.Text == self.initial)
        if free and self.target not in [_book_key(b) for b in books]:
            self.start_batch(new)
            return
        self.queue.extend(new)
        self.update_position()
        self.note.Text = ('У черзі ще ' + text(len(self.queue)) +
                          '. Для переходу натисніть «Застосувати» або «Пропустити».')
        _log('queued_books=' + text(len(new)))

    def on_shown(self, sender, event):
        _log('shown')
        self.foreground()
        self.started = True
        self.auto_search()

    def foreground(self):
        if self.IsDisposed or self.Disposing:
            return
        try:
            self.BringToFront()
            self.Activate()
            if self.query.Enabled:
                self.query.Focus()
                self.query.SelectAll()
        except Exception as error:
            _log('focus_error', error)

    def reset_matches(self):
        self.clear_preview()
        self.matches = []
        self.remaining = []
        self.last_saved = False
        self.fill_list('')

    def fill_list(self, selected):
        self.filling = True
        try:
            self.edition.Items.Clear()
            current = -1
            for i, (url, label) in enumerate(self.matches):
                self.edition.Items.Add(label)
                if url == selected:
                    current = i
            if current == -1 and self.matches:
                self.edition.Items.Add('Виберіть потрібне видання зі списку…')
                current = len(self.matches)
            self.edition.SelectedIndex = current
            self.more.Text = ('Показати ще (' + text(len(self.remaining)) + ')'
                              if self.remaining else 'Інші видання')
        finally:
            self.filling = False
        self.toggle_inputs()

    def toggle_inputs(self):
        free = not self.worker.IsBusy and not self.saving
        self.skip.Enabled = free and (not self.last_saved or bool(self.queue))
        self.search.Enabled = self.query.Enabled = free
        self.edition.Enabled = free and bool(self.matches)
        self.more.Enabled = free and bool(self.remaining)
        self.save.Enabled = free and bool(self.rows)
        self.grid.Enabled = self.overwrite.Enabled = free and bool(self.rows)

    def on_query_changed(self, sender, event):
        if self.setting_query or self.worker.IsBusy:
            return
        if self.matches or self.remaining or self.metadata or self.last_saved:
            self.reset_matches()
        self.show_blank('Введіть назву або вставте адресу картки видання.')
        self.status.Text = 'Натисніть «Знайти» або Enter, щоб розпочати пошук.'

    def auto_search(self):
        if self.pending_close or self.worker.IsBusy:
            return
        self.begin({'kind':'auto', 'names':self.queries, 'saved':self.saved_url,
                    'year':self.year_hint})

    def on_search(self, sender, event):
        if self.worker.IsBusy:
            return
        try:
            name = clean(self.query.Text)
            if re.match(r'(?i)^(?:[a-z]+://|(?:www\.)?panels\.in\.ua/)',name):
                self.begin({'kind':'link','url':normalize_book_url(name)})
                return
            year = _YEAR.search(name)
            name = _tidy_name(name)
            if not name:
                raise PanelsError('Введіть назву коміксу або адресу картки на сайті «Панельки».')
            self.begin({'kind':'search','names':[name], 'year':year.group(1) if year else ''})
        except Exception as error:
            show_error(self,error)

    def on_edition(self, sender, event):
        if self.filling or self.worker.IsBusy or self.pending_close:
            return
        i = self.edition.SelectedIndex
        if 0 <= i < len(self.matches):
            url = self.matches[i][0]
            if self.metadata is None or self.metadata['url'] != url:
                self.begin({'kind':'choice','url':url})

    def on_more(self, sender, event):
        if self.remaining and not self.worker.IsBusy:
            self.begin({'kind':'more', 'urls':list(self.remaining)})

    def on_pick(self, sender, event):
        _log('window_picker')
        try:
            books = _pick_books(self)
            if books:
                self.receive(books)
                self.foreground()
        except Exception as error:
            show_error(self, error)

    def begin(self, work):
        if self.worker.IsBusy or self.saving or self.pending_close:
            return
        kind = work['kind']
        if kind in ('auto','search','link'):
            self.reset_matches()
        elif kind == 'choice':
            self.clear_preview()
        self.job = kind
        if not self.metadata:
            self.show_blank('Шукаю видання на сайті «Панельки»…')
        if kind == 'more':
            self.status.Text = 'Завантажую назви інших видань…'
        elif kind in ('link','choice') or work.get('saved'):
            self.status.Text = 'Завантажую картку видання з «Панельок»…'
        else:
            self.status.Text = ('Шукаю комікс на сайті «Панельки»…\r\n'
                                'У полі пошуку можна вказати назву або посилання на видання.')
        _log('lookup_' + kind)
        try:
            self.worker.RunWorkerAsync(work)
            self.toggle_inputs()
        except Exception as error:
            self.failed_request()
            show_error(self, error)

    def download_in_background(self, sender, event):
        # The worker only gets immutable selection data, never a ComicBook
        # instance or UI controls. Keep network errors separate from no hit.
        try:
            event.Result = self.client.run(event.Argument)
        except PanelsError as error:
            _log('lookup_error',error)
            event.Result = {'problem':text(error)}

    def download_completed(self, sender, event):
        if self.IsDisposed or self.Disposing or self.pending_close:
            self.worker.Dispose()
            return
        self.toggle_inputs()
        if event.Error is not None:
            self.failed_request()
            show_error(self, event.Error)
            return
        try:
            result = event.Result
            if 'problem' in result:
                self.failed_request()
                self.status.Text = 'Помилка. ' + result['problem']
                return
            if result.get('empty'):
                self.status.Text = ('На сайті «Панельки» не знайдено інформації про цей комікс за вказаною назвою.\r\n'
                                    'Перевірте українську назву й номер або вставте посилання на картку в поле пошуку.')
                self.show_blank('Спробуйте коротшу назву, наприклад лише назву серії.')
                _log('no_match')
                self.query.Focus()
                self.query.SelectAll()
                return
            if self.job == 'more':
                selected = self.metadata['url'] if self.metadata else ''
                self.matches.extend(result['choices'])
                self.remaining = result['pending']
                self.fill_list(selected)
                self.status.Text = 'Нових видань у списку: ' + text(len(result['choices'])) + '. Виберіть потрібне.'
                return
            card = result.get('card')
            if self.job == 'choice' and card:
                self.matches = [(u, _edition_name(card) if u==card['url'] else label)
                                for u,label in self.matches]
            else:
                self.matches = result.get('choices', [])
                self.remaining = result.get('pending', [])
                if card and not self.matches:
                    self.matches = [(card['url'],_edition_name(card))]
            self.fill_list(card['url'] if card else '')
            if not card:
                self.status.Text = 'Знайдено кілька видань. Перевірте номер і рік.'
                self.show_blank('Виберіть видання зі списку вгорі, щоб переглянути його дані.')
                self.edition.Focus()
                _log('selection_needed')
                return
            self.preview(card)
            if result.get('saved'):
                self.status.Text = 'Завантажено за збереженим посиланням. Для пошуку інших видань натисніть «Знайти».'
            elif result.get('year_differs'):
                self.status.Text = 'Рік видання не збігається або не вказаний. Перевірте картку перед записом.'
            elif result.get('count',0)>1:
                self.status.Text = 'Знайдено кілька варіантів. Перевірте вибране видання та позначені поля.'
            else:
                self.status.Text = 'Дані завантажено. Перевірте позначені поля й натисніть «Застосувати».'
        except Exception as error:
            self.clear_preview()
            self.failed_request()
            show_error(self, error)

    def failed_request(self):
        if not self.metadata:
            self.show_blank('Не вдалося отримати дані. Зміни не внесено.')
        if self.job == 'choice':
            self.fill_list('')
        self.toggle_inputs()

    def preview(self, card):
        self.metadata = card
        self.rows = plan_changes(self.book, card)
        self.grid.Rows.Clear()
        for row in self.rows:
            selected = row['old'] != row['new'] and (self.overwrite.Checked or row['selected'])
            old = '' if empty(row['old'], row['key']) else text(row['old'])
            new = text(row['new'])
            index = self.grid.Rows.Add()
            grid_row = self.grid.Rows[index]
            grid_row.Cells[0].Value = bool(selected)
            grid_row.Cells[1].Value = row['label']
            grid_row.Cells[2].Value = old.replace('\n', ' ')[:500]
            grid_row.Cells[3].Value = new.replace('\n', ' ')[:500]
            for cell in grid_row.Cells:
                cell.ToolTipText = row['key'] if row['kind'] == 'custom' else row['label']
        self.grid.CurrentCell = None
        self.empty_view.Visible = False
        self.grid.Visible = True
        self.toggle_inputs()
        _log('preview fields=' + text(len(self.rows)))
        self.refresh_cover()

    def on_log(self, sender, event):
        try:
            _menu_log(self)
        except Exception as error:
            show_error(self, error)

    def on_option(self, sender, event):
        if self.pending_close or self.Disposing or self.IsDisposed:
            return
        if sender == self.show_direct:
            if _automation is not None:
                _automation.set_direct(self.show_direct.Checked)
        else:
            self.refresh_cover()
        try:
            _store_options(self.show_cover.Checked, self.show_direct.Checked)
        except Exception as error:
            _log('options_save_error', error)
            self.note.Text = 'Не вдалося зберегти налаштування. Вони діятимуть до закриття вікна.'

    def clear_cover(self):
        job, self.cover_job = self.cover_job, None
        if job is not None:
            job.stop()
        win = self.cover_window
        if win is not None and not win.IsDisposed and not win.Disposing:
            win.display()
            win.Hide()

    def cover_closed(self, sender, event):
        if self.cover_window != sender:
            return
        self.cover_window = None
        if not sender.picture.IsDisposed:
            sender.display()
        if event.CloseReason == CloseReason.UserClosing and not self.pending_close:
            self.show_cover.Checked = False

    def refresh_cover(self):
        self.clear_cover()
        if self.pending_close or not self.show_cover.Checked or not self.metadata:
            return
        try:
            url = self.metadata.get('custom', {}).get('Panels.CoverURL', '')
            win = self.cover_window
            if win is None or win.IsDisposed:
                win = self.cover_window = CoverWindow()
                win.FormClosed += self.cover_closed
                win.place(self)
            elif not any(s.WorkingArea.IntersectsWith(win.Bounds) for s in Screen.AllScreens):
                win.place(self)
            win.Text = 'Обкладинка — ' + self.metadata['title']
            win.picture.AccessibleName = win.Text
            valid = _is_cover_url(url)
            win.display(None, 'Завантажую обкладинку…' if valid else 'Для цього видання немає обкладинки.')
            focused = self.ContainsFocus or Form.ActiveForm == self
            win.Show(self)
            if focused:
                self.Activate()
            if valid:
                job = self.cover_job = CoverJob(url, self.cover_ready)
                job.worker.RunWorkerAsync()
        except Exception as error:
            _log('cover_open_error', error)
            self.clear_cover()
            self.note.Text = 'Не вдалося відкрити обкладинку. Відомості можна застосувати.'

    def cover_ready(self, job, img):
        win = self.cover_window
        if (self.cover_job is not job or self.pending_close or self.IsDisposed or self.Disposing
                or not self.show_cover.Checked or win is None or win.IsDisposed or win.Disposing):
            if img is not None:
                img.Dispose()
            return
        self.cover_job = None
        win.display(img, '' if img is not None else
                    'Не вдалося завантажити обкладинку.\r\n\r\nВимкніть і знову ввімкніть її показ, щоб повторити спробу.')

    def on_overwrite(self, sender, event):
        for index, row in enumerate(self.rows):
            self.grid.Rows[index].Cells[0].Value = bool(
                row['old'] != row['new'] and (self.overwrite.Checked or empty(row['old'], row['key'])))

    def on_full_text(self, sender, event):
        if event.RowIndex < 0 or event.RowIndex >= len(self.rows) or event.ColumnIndex < 2:
            return
        row = self.rows[event.RowIndex]
        value = row['old'] if event.ColumnIndex == 2 else row['new']
        if self.detail_window is not None and not self.detail_window.IsDisposed:
            self.detail_window.Close()
        self.detail_window = FullTextDialog(row['label'], value)
        self.detail_window.Show(self)

    def on_save(self, sender, event):
        if not self.metadata or self.worker.IsBusy or self.saving:
            return
        self.grid.EndEdit()
        for index, row in enumerate(self.rows):
            row['selected'] = bool(self.grid.Rows[index].Cells[0].Value)
        if not any(row['selected'] and row['old'] != row['new'] for row in self.rows):
            self.status.Text = 'Не вибрано жодного зміненого поля.'
            return
        self.saving = True
        self.save.Enabled = self.skip.Enabled = False
        try:
            if _book_key(self.book) != self.target or (self.was_in_library and not self.book.IsInContainer):
                raise PanelsError('Запис переміщено або видалено. Закрийте Panels і ще раз виберіть потрібний комікс.')
            self.backup = apply_changes(self.book, self.rows, self.backup_dir, self.metadata['url'])
        except Exception as error:
            self.save.Enabled = True
            show_error(self, error)
            return
        finally:
            self.saving = False
            self.skip.Enabled = True
        _log('applied')
        if self.queue:
            self.next_book()
        else:
            self.reset_matches()
            self.show_blank('Дані збережено. Можна вибрати наступний комікс.')
            self.last_saved = True
            self.initial = self.query.Text
            self.status.Text = ('Готово. Відомості оновлено. Щоб перейти до іншого коміксу, '
                                'натисніть «Вибрати файл…».')
            self.skip.Enabled = False

    def on_skip(self, sender, event):
        if self.worker.IsBusy or self.saving:
            return
        if self.queue:
            self.next_book()
        else:
            self.Close()

    def on_stop(self, sender, event):
        self.Close()

    def on_closing(self, sender, event):
        if self.saving:
            event.Cancel = True
            return
        self.pending_close = True
        self.client.stopped = True
        self.clear_cover()

    def on_closed(self, sender, event):
        global _window
        if _window is self:
            _window = None
        if not self.worker.IsBusy:
            self.worker.Dispose()
        _log('closed ' + text(event.CloseReason))


_window = None


def _position(form, parent):
    # Re-evaluate the monitor each time, including after a display is disconnected.
    try:
        if parent is not None and parent.Visible and parent.WindowState != FormWindowState.Minimized:
            area = Screen.FromControl(parent).WorkingArea
        else:
            area = Screen.FromPoint(Cursor.Position).WorkingArea
        form.StartPosition = FormStartPosition.Manual
        if form.WindowState != FormWindowState.Normal:
            form.WindowState = FormWindowState.Normal
        width, height = max(1, area.Width - 12), max(1, area.Height - 12)
        form.MinimumSize = Size(min(form.MinimumSize.Width, width), min(form.MinimumSize.Height, height))
        side = _side_space(area, form.MinimumSize.Width) if form.show_cover.Checked else 0
        if side:
            width = area.Width - side - 24
        form.Size = Size(min(form.Width, width), min(form.Height, height))
        group = form.Width + (side+8 if side else 0)
        form.Location = Point(area.Left + (area.Width - group) // 2,
                              area.Top + (area.Height - form.Height) // 2)
    except Exception as error:
        _log('monitor_fallback', error)
        form.StartPosition = FormStartPosition.CenterScreen


def _notice(message):
    notice = FullTextDialog('Panels Scraper ' + VERSION, message)
    notice.Size = Size(560, 235)
    notice.MinimumSize = Size(400, 185)
    notice.StartPosition = FormStartPosition.CenterScreen
    notice.Show()
    notice.Activate()


def _open_panels(books, owner):
    global _window
    _log('ui')
    if owner is not None and (owner.IsDisposed or owner.Disposing):
        _log('owner_closed')
        return
    parent = owner if isinstance(owner, Form) else None
    current = _window
    if current is not None and not current.IsDisposed and not current.Disposing:
        _log('reuse')
        if books:
            current.receive(books)
        if not current.Visible or not any(m.WorkingArea.IntersectsWith(current.Bounds) for m in Screen.AllScreens):
            _position(current, parent)
            if current.cover_window is not None and not current.cover_window.IsDisposed:
                current.cover_window.place(current)
        if not current.Visible:
            current.Show()
        current.foreground()
        return
    if not books:
        _log('empty_selection')
        _notice('Спочатку виберіть один або кілька коміксів у «Теках» чи «Бібліотеці».')
        return
    _log('building')
    dialog = ScrapeDialog(books, Path.Combine(_data_dir(), 'backups'))
    _window = dialog
    try:
        _position(dialog, parent)
        _log('show')
        # Show() is modeless. The host stays enabled even if the window loses focus.
        if parent is not None and parent.Visible:
            dialog.Show(parent)
        else:
            dialog.Show()
        _position(dialog, parent)
        dialog.foreground()
        _log('visible=' + text(dialog.Visible))
    except Exception:
        _window = None
        dialog.clear_cover()
        dialog.Dispose()
        raise


def _failed(error):
    _log('launch_error', error)
    detail = text(getattr(error, 'Message', None) or error)
    _notice('Не вдалося відкрити Panels.\r\n' + type(error).__name__ + ' — ' + detail +
            '\r\n\r\nЖурнал запуску — %LOCALAPPDATA%\\PanelsScraper\\launch.log')


_automation = None
_DIRECT_ID = 'PanelsScraper_Direct'


def _browsers(parent, visible_only=True):
    # Look only inside the visible view. Inactive tabs may retain selections.
    for child in parent.Controls:
        if child.IsDisposed or (visible_only and not child.Visible):
            continue
        if type(child).__name__ == 'ComicBrowserControl':
            yield child
        elif child.HasChildren:
            for browser in _browsers(child, visible_only):
                yield browser


def _pick_books(owner):
    # Obtain the actual ComicRack records. Never create an unrelated book
    # or silently fall back to the entire library.
    dialog = OpenFileDialog()
    try:
        dialog.Title = 'Panels — вибір коміксів'
        dialog.Filter = ('Комікси та PDF|*.pdf;*.cbz;*.cbr;*.cb7;*.cbt;*.zip;*.rar;*.7z;*.tar;*.epub'
                         '|Усі файли|*.*')
        dialog.Multiselect = True
        dialog.CheckFileExists = True
        dialog.RestoreDirectory = True
        if dialog.ShowDialog(owner) != DialogResult.OK:
            _log('picker_cancel')
            return []
        files = list(dialog.FileNames)
    finally:
        dialog.Dispose()
    _log('picker_files=' + text(len(files)))
    app = getattr(globals().get('ComicRack'), 'App', None)
    if app is None or not hasattr(app, 'GetBook'):
        raise PanelsError('Ця збірка ComicRack не надає доступу до файлу через GetBook. '
                          'Виділіть комікс у списку й натисніть синю кнопку P.')
    result = []
    for path in files:
        book = app.GetBook(path)
        if book is None:
            raise PanelsError('ComicRack не вдалося відкрити файл «' + _basename(path) +
                              '». Перевірте, чи відкривається він у програмі.')
        result.append(book)
    return _different(result)


def _menu_log(owner):
    path = Path.Combine(_data_dir(), 'launch.log')
    if not File.Exists(path):
        raise PanelsError('Журнал поки недоступний. Перевірте доступ до %LOCALAPPDATA%\\PanelsScraper.')
    records = list(File.ReadAllLines(path))
    detail = FullTextDialog('Panels Scraper ' + VERSION + ' — журнал запуску',
                            '\n'.join(records[-40:]))
    detail.Show(owner)
    detail.Activate()


class _AutomationLink(object):
    """One fallback for our own menu item, without replacing any ComicRack handlers."""
    def __init__(self, owner):
        self.owner = owner
        self.items = set()
        self.shortcuts = set()
        self.direct_enabled = _options()['direct']
        self.pending = None
        self.timer = Timer()
        self.timer.Interval = 280
        self.timer.Tick += self.check
        owner.FormClosed += self.shutdown

    def set_direct(self, enabled):
        self.direct_enabled = enabled
        for direct in list(self.shortcuts):
            if not direct.IsDisposed:
                direct.Available = enabled
        self.bind()

    def bind(self, sender=None, event=None):
        try:
            if self.owner.IsDisposed or self.owner.Disposing:
                return
            for browser in _browsers(self.owner, False):
                try:
                    self.connect(browser)
                except Exception as error:
                    _log('automation_hook_error', error)
        except Exception as error:
            _log('browser_probe_error', error)

    def connect(self, browser):
        context = browser.ItemView.ItemContextMenuStrip
        if (context is None or context.IsDisposed or context.Visible or
                not context.Items.ContainsKey('miAutomation')):
            return
        menu = context.Items['miAutomation']
        match = 'Panels: завантажити відомості (' + VERSION + ')'
        for item in menu.DropDownItems:
            if (isinstance(item, ToolStripMenuItem) and item not in self.items and
                    text(item.Text).replace('&', '') == match):
                # Touch only our own item, once and while the popup is closed.
                # Do not turn off tooltips for other scripts or for the P button.
                item.AutoToolTip = False
                item.ToolTipText = ''
                item.Text = 'Відомості з Panels…'
                self.watch(browser, menu, item)
                self.direct_entry(browser, context, menu, item, match)
                break

    def direct_entry(self, browser, context, menu, item, match):
        # Keep the original script command and any assigned shortcut in place.
        # Do not change the position of items while the pointer is over a menu.
        if context.Items.ContainsKey(_DIRECT_ID):
            return
        direct = ToolStripMenuItem()
        direct.Name, direct.Text = _DIRECT_ID, 'Panels…'
        direct.AutoToolTip = False
        direct.ToolTipText = ''
        direct.Image = item.Image

        def clicked(sender, event):
            if not self.direct_enabled or self.owner.IsDisposed or browser.IsDisposed or not item.Enabled:
                return
            try:
                # Use exactly this list's working P command, including the
                # normal ComicRack selection and undo handling.
                for strip in browser.Controls:
                    if not isinstance(strip, ToolStrip) or strip.IsDisposed:
                        continue
                    for command in strip.Items:
                        if (isinstance(command, ToolStripButton) and command.Enabled
                                and command.Available and not command.IsDisposed
                                and text(command.Text).replace('&', '') == match):
                            _log('context_button')
                            command.PerformClick()
                            return
                # A custom layout may have no toolbar. Use only this list.
                from cYo.Projects.ComicRack.Engine import ComicBookFilterType
                selected = _different(browser.GetBookList(ComicBookFilterType.Selected))
                _log('context_direct count=' + text(len(selected)))
                if not selected:
                    _notice('Спочатку виділіть комікс у списку.')
                    return
                def launch():
                    try:
                        _open_panels(selected, self.owner)
                    except Exception as error:
                        _failed(error)
                self.owner.BeginInvoke(MethodInvoker(launch))
            except Exception as error:
                _failed(error)

        def disposed(sender, event):
            self.shortcuts.discard(sender)
        direct.Disposed += disposed
        direct.Available = self.direct_enabled
        self.shortcuts.add(direct)
        direct.Click += clicked
        context.Items.Insert(context.Items.IndexOf(menu), direct)
        _log('context_ready')

    def watch(self, browser, menu, item):
        self.items.add(item)
        def signal():
            if self.pending is not None or not item.Enabled or self.owner.IsDisposed:
                return
            try:
                from cYo.Projects.ComicRack.Engine import ComicBookFilterType
                selected = _different(browser.GetBookList(ComicBookFilterType.Selected))
                if not selected:
                    _log('automation_no_selection')
                    return
                _log('automation_request count=' + text(len(selected)))
                self.pending = selected
                self.timer.Start()
            except Exception as error:
                _log('automation_request_error', error)
        def picked(sender, event):
            if event.ClickedItem == item:
                signal()
        def clicked(sender, event):
            signal()
        def disposed(sender, event):
            self.items.discard(item)
        menu.DropDownItemClicked += picked
        item.Click += clicked
        item.Disposed += disposed
        _log('automation_linked')

    def cancel(self):
        self.timer.Stop()
        self.pending = None

    def check(self, sender, event):
        books = self.pending
        self.cancel()
        if not books or self.owner.IsDisposed or self.owner.Disposing:
            return
        try:
            _log('automation_fallback')
            _open_panels(books, self.owner)
        except Exception as error:
            _failed(error)

    def shutdown(self, sender, event):
        self.cancel()
        self.timer.Dispose()
        self.items.clear()
        self.shortcuts.clear()


def _route_key(owner):
    return 'BogDIC.PanelsScraper.Startup.' + text(owner.GetHashCode())


def _install_link(owner):
    # Startup and Books can run in separate IronPython scopes. Keep the
    # shared .NET delegate scoped to the host form, independent of its menus.
    global _automation
    domain = AppDomain.CurrentDomain
    key = _route_key(owner)
    route = domain.GetData(key)
    if route is not None:
        return route
    link = _AutomationLink(owner)
    _automation = link
    def receive(items):
        link.cancel()
        _open_panels(_different(items), owner)
    route = Action[Object](receive)
    def detach(sender, event):
        global _automation
        if domain.GetData(key) == route:
            domain.SetData(key, None)
        if _automation is link:
            _automation = None
    owner.FormClosed += detach
    domain.SetData(key, route)
    link.bind()
    owner.Activated += link.bind
    for view in owner.Controls.Find('mainView', True):
        view.ControlAdded += link.bind
    _log('link_ready')
    return route


#@Name Panels: контекстне меню (0.3.0)
#@Hook Startup
#@Key PanelsScraperMenu
#@Description Підключити Panels до контекстного меню коміксів у бібліотеці й теках.
def PanelsMenuStart():
    _log('startup')
    main = getattr(globals().get('ComicRack'), 'MainWindow', None)
    if not isinstance(main, Form) or main.IsDisposed:
        _log('missing_main_form')
        return
    def install():
        try:
            _install_link(main)
        except Exception as error:
            _log('menu_setup_error', error)
    try:
        if main.InvokeRequired:
            main.BeginInvoke(MethodInvoker(install))
        else:
            install()
    except Exception as error:
        _log('startup_error', error)


#@Name Panels: завантажити відомості (0.3.0)
#@Hook Books
#@Key PanelsScraper
#@Image PanelsP.png
#@Description Відкрити Panels для вибраних коміксів або повернути вікно на екран.
def PanelsScraper(books):
    _log('command')
    try:
        # Capture the selection before the menu closes. Only touch ComicBook fields on the UI thread.
        selection = list(books) if books is not None else []
        main = getattr(globals().get('ComicRack'), 'MainWindow', None)
        owner = main if isinstance(main, Control) else None

        def run():
            try:
                if isinstance(owner, Form) and not owner.IsDisposed and not owner.Disposing:
                    route = _install_link(owner)
                    route.Invoke(Array[Object](selection))
                else:
                    _open_panels(_different(selection), owner)
            except Exception as error:
                _failed(error)

        if owner is not None and owner.IsHandleCreated and not owner.IsDisposed:
            try:
                _log('post count=' + text(len(selection)))
                owner.BeginInvoke(MethodInvoker(run))
                return
            except Exception as error:
                _log('post_error', error)
                if owner.InvokeRequired:
                    raise
        run()
    except Exception as error:
        _failed(error)
