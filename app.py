from flask import Flask, render_template, request, redirect, url_for, flash
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import func
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
from hashlib import sha256
from collections import Counter, defaultdict
import requests, re, time, os
from bs4 import BeautifulSoup
from openai import OpenAI
import json
from html import unescape as html_unescape
from urllib.parse import unquote

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'change-this-secret-before-production')
DATABASE_URL = os.environ.get('DATABASE_URL', 'sqlite:///terrawars_analytics.db')
if DATABASE_URL.startswith('postgres://'):
    DATABASE_URL = DATABASE_URL.replace('postgres://', 'postgresql://', 1)
if DATABASE_URL.startswith('postgresql://'):
    DATABASE_URL = DATABASE_URL.replace('postgresql://', 'postgresql+psycopg://', 1)
app.config['SQLALCHEMY_DATABASE_URI'] = DATABASE_URL
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
db = SQLAlchemy(app)

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36"
TIME_RE = re.compile(r"^\d{1,2}:\d{2}$")
DAMAGE_RE = re.compile(r"-\s*(\d+)\s*\[\s*(\d+)\s*/\s*(\d+)\s*\]")
HEAL_RE = re.compile(r"почувствовал эффект\s+(.+?)\s*\+(\d+)\s*\[", re.I)
BOOST_GOT_RE = re.compile(r"^(.+?)\s+получил усиление\s+(.+?)(?:\.\s*Длительность|$)", re.I)
BOOST_USE_RE = re.compile(r"^(.+?)\s+принял\s+(.+?)\s*$", re.I)
ZONE_RE = r"голову|голове|головой|голова|грудь|груди|корпус|корпусе|живот|живота|животе|пах|паха|ноги|ногу|ногам|ногах|ниже пояса"
# Safety gate: never turn arbitrary fragments of battle text into player records.
PLAYER_NAME_RE = re.compile(r"^[A-Za-zА-Яа-яЁё0-9_ .’'()-]{1,64}$")

class Player(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), unique=True, nullable=False, index=True)
    display_name = db.Column(db.String(160), nullable=False)
    created_at = db.Column(db.DateTime, server_default=func.now())

class Battle(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    fight_id = db.Column(db.String(64), unique=True, nullable=False, index=True)
    title = db.Column(db.String(255), nullable=False)
    source_url = db.Column(db.Text, nullable=False)
    event_count = db.Column(db.Integer, default=0)
    analyzed_at = db.Column(db.DateTime, server_default=func.now(), onupdate=func.now())

class BattleAnalysis(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    battle_id = db.Column(db.Integer, db.ForeignKey('battle.id'), nullable=False, unique=True, index=True)
    summary = db.Column(db.Text, nullable=False, default='')
    findings_json = db.Column(db.Text, nullable=False, default='[]')
    quality_json = db.Column(db.Text, nullable=False, default='[]')
    model = db.Column(db.String(80), nullable=False, default='')
    created_at = db.Column(db.DateTime, server_default=func.now(), onupdate=func.now())

class BattleParticipant(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    battle_id = db.Column(db.Integer, db.ForeignKey('battle.id'), nullable=False, index=True)
    player_id = db.Column(db.Integer, db.ForeignKey('player.id'), nullable=False, index=True)
    __table_args__ = (db.UniqueConstraint('battle_id', 'player_id', name='uq_battle_player'),)

class BattleEvent(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    battle_id = db.Column(db.Integer, db.ForeignKey('battle.id'), nullable=False, index=True)
    event_key = db.Column(db.String(64), nullable=False)
    event_time = db.Column(db.String(16), default='')
    raw_text = db.Column(db.Text, nullable=False)
    event_type = db.Column(db.String(32), nullable=False, default='other', index=True)
    actor_id = db.Column(db.Integer, db.ForeignKey('player.id'), nullable=True, index=True)
    target_id = db.Column(db.Integer, db.ForeignKey('player.id'), nullable=True, index=True)
    zone = db.Column(db.String(40), nullable=True)
    damage = db.Column(db.Integer, nullable=True)
    amount = db.Column(db.Integer, nullable=True)
    item_name = db.Column(db.String(200), nullable=True)
    __table_args__ = (db.UniqueConstraint('battle_id', 'event_key', name='uq_battle_event'),)


def clean(s):
    return re.sub(r"\s+", " ", s).strip(" \t\r\n|")

def get_page(url, session):
    p = urlparse(url)
    if p.scheme != 'https' or p.hostname != 'terrawars.ru' or p.port not in (None, 443):
        raise ValueError('Разрешены только HTTPS-страницы terrawars.ru.')
    r = session.get(url, timeout=25, allow_redirects=False)
    if r.is_redirect:
        target = requests.compat.urljoin(url, r.headers.get('Location', ''))
        tp = urlparse(target)
        if tp.scheme != 'https' or tp.hostname != 'terrawars.ru' or tp.port not in (None, 443):
            raise ValueError('Сайт боя перенаправил запрос на неизвестный адрес.')
        r = session.get(target, timeout=25, allow_redirects=False)
    r.raise_for_status()
    r.encoding = r.apparent_encoding or 'utf-8'
    return r.text

def make_page_url(base_url, start):
    p = urlparse(base_url)
    q = parse_qs(p.query)
    q['start'] = [str(start)]
    return urlunparse((p.scheme, p.netloc, p.path, p.params, urlencode(q, doseq=True), p.fragment))

def extract_participants(soup):
    """Find roster identities from getUserInfo calls, without relying on headings.

    TerraWars may change the visible heading/table wrappers. The game-specific
    getUserInfo(login, level, ...) calls are a stronger roster signal, so we
    inspect the roster section first and then the whole document as a fallback.
    """
    participants = {}
    # Capture the two stable arguments only (login and level). The remaining
    # arguments vary between game versions and may contain nested JS strings.
    call_re = re.compile(
        r"(?:opener\s*\.\s*top\s*\.\s*)?(?:top\s*\.\s*)?getUserInfo\s*\(\s*"
        r"(['\"])((?:\\.|.)*?)\1\s*,\s*(['\"])(\d+)\3",
        re.I | re.S
    )
    heading_texts = [clean(h.get_text(' ', strip=True)) for h in soup.find_all(['td','th','h1','h2','h3','b','strong'])]
    roster_heading = next((h for h in soup.find_all(['td','th','h1','h2','h3','b','strong'])
                           if clean(h.get_text(' ', strip=True)).casefold() in ('участники','состав боя','команды')), None)
    log_heading = next((h for h in soup.find_all(['td','th','h1','h2','h3','b','strong'])
                        if clean(h.get_text(' ', strip=True)).casefold() == 'ход боя'), None)

    def unescape_js(value):
        value = value.replace(r'\/', '/').replace(r'\"', '"').replace(r"\'", "'")
        value = re.sub(r'\\u([0-9a-fA-F]{4})', lambda m: chr(int(m.group(1), 16)), value)
        return value.replace(r'\\', '\\')

    def valid_roster_nick(value):
        value = clean(html_unescape(unquote(unescape_js(value or ''))))
        if not value or len(value) > 64 or not re.search(r'[A-Za-zА-Яа-яЁё0-9]', value):
            return None
        if any(ord(ch) < 32 for ch in value):
            return None
        return value

    def add_from(fragment, team=None):
        fragment = str(fragment)
        for m in call_re.finditer(fragment):
            name = valid_roster_nick(m.group(2))
            if not name:
                continue
            try: level = int(m.group(4))
            except (TypeError, ValueError): level = None
            key = name.casefold()
            old = participants.get(key, {})
            participants[key] = {
                'name': old.get('name', name),
                'level': old.get('level') or level,
                'team': old.get('team') if old.get('team') is not None else team,
            }

    # First try the semantic section, regardless of exact surrounding tags.
    if roster_heading is not None:
        parent = roster_heading.find_parent(['table','div']) or roster_heading.parent
        if parent:
            add_from(parent)
        if log_heading is not None:
            source = str(soup)
            a = source.find(str(roster_heading))
            b = source.find(str(log_heading), a + 1) if a >= 0 else -1
            if a >= 0:
                add_from(source[a:b if b > a else len(source)])

    # Fallback for layouts where the roster heading is absent/renamed.
    # getUserInfo is the game's roster-rendering function; combat log text
    # itself is not used to invent player identities.
    if not participants:
        add_from(soup)

    # Infer sides from calls located in separate table cells where possible.
    # Keep identities even if team markup cannot be confidently inferred.
    if participants:
        source = str(soup)
        cell_groups = []
        for cell in soup.find_all(['td','th']):
            found = []
            for m in call_re.finditer(str(cell)):
                nick = valid_roster_nick(m.group(2))
                if nick and nick.casefold() not in found:
                    found.append(nick.casefold())
            if found:
                cell_groups.append(found)
        if len(cell_groups) >= 2:
            # Typical team roster is rendered in two adjacent cells.
            for team_no, group in enumerate(cell_groups[:2], 1):
                for key in group:
                    if key in participants and participants[key].get('team') is None:
                        participants[key]['team'] = team_no

    source_html = str(soup)
    call_count = len(list(call_re.finditer(source_html)))

    # Secondary extraction: some cached/rewritten responses contain rendered
    # profile links instead of the original JavaScript calls. Only inspect
    # cells/tables clearly associated with the roster, never the combat log.
    roster_candidates = []
    roster_regions = []
    for node in soup.find_all(['td', 'th', 'b', 'strong']):
        label = clean(node.get_text(' ', strip=True)).casefold()
        if label in ('участники', 'состав боя', 'команда 1:', 'команда 2:', 'команда 1', 'команда 2'):
            region = node.find_parent('tr') or node.parent
            if region:
                roster_regions.append(region)
                nxt = region.find_next_sibling('tr') if region.name == 'tr' else None
                if nxt:
                    roster_regions.append(nxt)
    for region in roster_regions:
        for a in region.select('a[href*="user_info.php?log="]'):
            href = a.get('href', '')
            raw_name = parse_qs(urlparse(href).query).get('log', [''])[0]
            name = valid_roster_nick(raw_name or a.get_text(' ', strip=True))
            if name:
                roster_candidates.append(name)
                participants.setdefault(name.casefold(), {'name': name, 'level': None, 'team': None})

    # Give the operator enough evidence to diagnose an unexpected response,
    # without dumping the entire page or the full combat log into the UI.
    keyword_samples = {}
    for term in ('Участники', 'Команда 1', 'Команда 2', 'getUserInfo', 'user_info.php', 'Ход боя'):
        pos = source_html.casefold().find(term.casefold())
        if pos >= 0:
            keyword_samples[term] = clean(source_html[max(0, pos-220):pos+520])[:760]
    script_samples = [clean(sc.get_text(' ', strip=False))[:500] for sc in soup.find_all('script') if sc.get_text(strip=True)][:5]
    diagnostics = {
        'roster_heading_found': roster_heading is not None,
        'log_heading_found': log_heading is not None,
        'getuserinfo_calls': call_count,
        'participant_names': [x['name'] for x in participants.values()],
        'table_count': len(soup.find_all('table')),
        'heading_samples': [x for x in heading_texts if x][:20],
        'page_title': clean(soup.title.get_text(' ', strip=True)) if soup.title else '',
        'body_preview': clean(soup.get_text(' ', strip=True))[:900],
        'keyword_samples': keyword_samples,
        'script_samples': script_samples,
        'profile_link_candidates': roster_candidates[:30],
    }
    return list(participants.values()), diagnostics

def parse_page(html):
    soup = BeautifulSoup(html, 'html.parser')
    participants, roster_diagnostics = extract_participants(soup)
    events, current_time = [], ''
    # The real fight log is rendered as <td class="hit"> with one direct
    # child <span> per action. Do not collect parent div/td text: that merges
    # several actions and creates fake player names from prose.
    for cell in soup.select('td.htime, td.hit'):
        classes = cell.get('class', [])
        if 'htime' in classes:
            current_time = clean(cell.get_text(' ', strip=True))
            continue
        for action in cell.find_all('span', recursive=False):
            raw = clean(action.get_text(' ', strip=True))
            if not raw:
                continue
            nick_nodes = action.select('span[class*="cnick"]')
            names = []
            for node in nick_nodes:
                bold = node.find('b')
                name = clean(bold.get_text(' ', strip=True) if bold else node.get_text(' ', strip=True))
                if valid_player_name(name) and (not names or names[-1].casefold() != name.casefold()):
                    names.append(name)
            damage_node = action.select_one('.strike')
            damage_match = DAMAGE_RE.search(damage_node.get_text(' ', strip=True)) if damage_node else None
            marker_classes = {c.lower() for c in action.select('font, span') for c in c.get('class', [])}
            marker_classes.update(c.lower() for c in action.find_all(class_=True) for c in c.get('class', []))
            # A combat log row describes the ATTACKER's action and its outcome.
            # A block/dodge is still an attempted strike: it must count for the
            # attacker, while the defender receives a separate defensive stat.
            lower_raw = raw.casefold()
            classes_all = {c.casefold() for node in action.find_all(True) for c in node.get('class', [])}
            has_block = bool(action.select_one('.block')) or any('block' in c for c in classes_all)
            has_dodge = bool(action.select_one('.evade')) or any(k in c for c in classes_all for k in ('evade', 'dodge'))
            has_strike = bool(damage_match) or bool(action.select_one('.strike')) or any('strike' in c for c in classes_all)
            combat_words = ('удар', 'атак', 'бьёт', 'бьет', 'нанёс', 'нанес', 'промах', 'уклони', 'заблок', 'отразил', 'метил', 'зарядил', 'попытался', 'рванулся', 'пробил')
            zone_match = re.search(r'(' + ZONE_RE + r')', raw, re.I)
            is_combat = has_strike or has_block or has_dodge or any(word in lower_raw for word in combat_words)
            if has_block:
                event_type = 'block'
            elif has_dodge:
                event_type = 'dodge'
            elif damage_match:
                event_type = 'hit'
            elif is_combat and len(names) >= 2:
                event_type = 'attack_attempt'
            elif 'проиграл бой' in lower_raw or 'победил' in lower_raw:
                event_type = 'result'
            else:
                event_type = 'other'
            # Names are kept in journal order: first is the acting attacker,
            # second is the opponent. For block/dodge, outcome belongs to the
            # defender, but the attempted attack still belongs to name[0].
            actor_name = names[0] if names else None
            target_name = names[1] if len(names) > 1 else None
            events.append({
                'time': current_time, 'text': raw, 'actor': actor_name,
                'target': target_name,
                'type': event_type, 'zone': zone_match.group(1).lower() if zone_match else None,
                'damage': int(damage_match.group(1)) if damage_match else None,
                'amount': None, 'item': None,
            })
    return soup, events, participants, roster_diagnostics

class BattleParseError(ValueError):
    def __init__(self, message, diagnostics=None):
        super().__init__(message)
        self.diagnostics = diagnostics or {}

def parse_battle(url):
    p = urlparse(url)
    q = parse_qs(p.query)
    fight_id = q.get('fight_id', [None])[0]
    if p.scheme != 'https' or p.hostname != 'terrawars.ru' or p.port not in (None, 443) or not fight_id or not re.fullmatch(r'\d+', fight_id) or p.path != '/fight2_info.php':
        raise ValueError('Нужна HTTPS-ссылка вида https://terrawars.ru/fight2_info.php?fight_id=...')

    session = requests.Session()
    session.headers.update({'User-Agent': UA})
    original_start = int(q.get('start', ['0'])[0])
    first_html = get_page(url, session)
    first_soup = BeautifulSoup(first_html, 'html.parser')

    # Crawl pagination links from EVERY page, not just the first one. Some
    # fights expose later offsets only through intermediate pages.
    pending = [original_start]
    if original_start != 0:
        pending.append(0)
    queued = set(pending)
    visited = set()
    all_events = []
    participants = {}
    pages_read = 0
    page_diagnostics = []
    title = f'Бой #{fight_id}'

    while pending and pages_read < 100:
        start = pending.pop(0)
        if start in visited:
            continue
        visited.add(start)
        try:
            html = first_html if start == original_start else get_page(make_page_url(url, start), session)
        except requests.RequestException as exc:
            raise ValueError(f'Не удалось загрузить страницу боя start={start}: {exc}')
        soup, page_events, page_participants, roster_diag = parse_page(html)
        roster_diag.update({'start': start, 'html_bytes': len(html.encode('utf-8')), 'events': len(page_events)})
        page_diagnostics.append(roster_diag)
        pages_read += 1

        for person in page_participants:
            key = person['name'].casefold()
            old = participants.get(key, {})
            participants[key] = {**old, **{k: v for k, v in person.items() if v is not None}}
        all_events.extend(page_events)

        title_text = clean(soup.get_text(' ', strip=True))
        m = re.search(r'ИСТОРИЯ БОЯ:\s*#?(\d+)\s*(.*?)(?:Начало боя:|$)', title_text, re.I)
        if m and m.group(2).strip():
            title = m.group(2).strip()

        for a in soup.select('a[href]'):
            href = a.get('href', '')
            full = requests.compat.urljoin(url, href)
            link = urlparse(full)
            if link.scheme != 'https' or link.hostname != 'terrawars.ru' or link.path != '/fight2_info.php':
                continue
            qs = parse_qs(link.query)
            if qs.get('fight_id', [None])[0] != fight_id:
                continue
            try:
                offset = int(qs.get('start', ['0'])[0])
            except (TypeError, ValueError):
                continue
            if offset not in visited and offset not in queued:
                pending.append(offset)
                queued.add(offset)
        time.sleep(0.08)

    if pending:
        raise ValueError('Не удалось проверить все страницы боя: превышен лимит 100 страниц. Бой не сохранён частично.')
    if not pages_read:
        raise ValueError('Не удалось загрузить страницы боя.')
    diagnostics = {
        'pages': page_diagnostics,
        'pages_read': pages_read,
        'participant_count': len(participants),
        'participant_names': [x['name'] for x in participants.values()],
        'event_count': len(all_events),
    }
    if len(participants) < 2:
        raise BattleParseError(
            'Страницы боя загружены, но состав не распознан. Открой диагностику страницы: там показаны фрагменты HTML, скрипты и ссылки, которые сервер действительно получил.',
            diagnostics
        )
    return fight_id, title, all_events, pages_read, list(participants.values()), diagnostics

def classify_event(ev):
    """Use identities and event markers extracted from the original HTML."""
    return {
        'time': ev.get('time', ''), 'text': ev['text'],
        'type': ev.get('type', 'other'), 'actor': ev.get('actor'),
        'target': ev.get('target'), 'zone': ev.get('zone'),
        'damage': ev.get('damage'), 'amount': ev.get('amount'),
        'item': ev.get('item'),
    }

def valid_player_name(name):
    name = clean(name or '')
    return name if PLAYER_NAME_RE.fullmatch(name) and re.search(r'[A-Za-zА-Яа-яЁё0-9]', name) else None

def get_or_create_player(name):
    name = valid_player_name(name)
    if not name: return None
    key = name.casefold()
    player = Player.query.filter_by(name=key).first()
    if not player:
        player = Player(name=key, display_name=name); db.session.add(player); db.session.flush()
    return player

def save_battle(fight_id, title, url, events, participant_data):
    battle = Battle.query.filter_by(fight_id=str(fight_id)).first()
    created = battle is None
    if battle is None:
        battle = Battle(fight_id=str(fight_id), title=title[:255], source_url=url, event_count=len(events))
        db.session.add(battle)
        db.session.flush()
    else:
        # Re-import repairs incomplete historical imports instead of silently
        # returning stale participant/event rows. Delete dependent rows first.
        BattleAnalysis.query.filter_by(battle_id=battle.id).delete(synchronize_session=False)
        BattleEvent.query.filter_by(battle_id=battle.id).delete(synchronize_session=False)
        BattleParticipant.query.filter_by(battle_id=battle.id).delete(synchronize_session=False)
        battle.title = title[:255]
        battle.source_url = url
        battle.event_count = len(events)
    participants = set()
    for participant in participant_data:
        player = get_or_create_player(participant.get('name'))
        if player:
            participants.add(player.id)
    accepted_events = 0
    for event_index, ev in enumerate(events):
        item = classify_event(ev)
        # Reject the whole event if a supposed participant is actually a sentence fragment.
        roster = {x.get('name', '').casefold() for x in participant_data}
        actor_name = valid_player_name(item['actor'])
        target_name = valid_player_name(item['target'])
        if actor_name and actor_name.casefold() not in roster: actor_name = None
        if target_name and target_name.casefold() not in roster: target_name = None
        if item['actor'] and not actor_name:
            item.update(type='other', actor=None, target=None, zone=None, damage=None, amount=None, item=None)
        elif item['target'] and not target_name:
            item.update(type='other', actor=None, target=None, zone=None, damage=None, amount=None, item=None)
        actor = get_or_create_player(actor_name)
        target = get_or_create_player(target_name)
        if actor or target:
            accepted_events += 1
        for p in (actor, target):
            if p: participants.add(p.id)
        # Include the stable position in the parsed log: identical actions can
        # legitimately occur multiple times in one battle. The old key used
        # only time+text, so repeated actions collided with the UNIQUE constraint.
        key_source = f"{event_index}\0{ev.get('time', '')}\0{ev['text']}"
        key = sha256(key_source.encode('utf-8')).hexdigest()
        db.session.add(BattleEvent(battle_id=battle.id, event_key=key, event_time=ev.get('time', ''), raw_text=ev['text'], event_type=item['type'], actor_id=actor.id if actor else None, target_id=target.id if target else None, zone=item['zone'], damage=item['damage'], amount=item['amount'], item_name=item['item']))
    # Fail closed: a battle with no safely identified participants must not pollute the shared DB.
    if len(participants) < 2 or accepted_events == 0:
        db.session.rollback()
        raise ValueError('В HTML не найдены две команды/участника в таблице состава боя. Ничего не сохранено.')
    for pid in participants:
        db.session.add(BattleParticipant(battle_id=battle.id, player_id=pid))
    db.session.commit()
    return battle, created

def analyze_battle_with_ai(battle):
    """Create an evidence-grounded narrative from already parsed and stored events."""
    api_key = os.environ.get('OPENAI_API_KEY', '').strip()
    if not api_key:
        return None, 'OPENAI_API_KEY не настроен. Бой сохранён без ИИ-анализа.'

    existing = BattleAnalysis.query.filter_by(battle_id=battle.id).first()
    if existing:
        return existing, None

    participants = (db.session.query(Player.display_name)
        .join(BattleParticipant, BattleParticipant.player_id == Player.id)
        .filter(BattleParticipant.battle_id == battle.id)
        .order_by(Player.display_name.asc()).all())
    events = (BattleEvent.query.filter_by(battle_id=battle.id)
        .order_by(BattleEvent.id.asc()).all())
    event_rows = []
    for i, e in enumerate(events, 1):
        actor = Player.query.get(e.actor_id).display_name if e.actor_id else None
        target = Player.query.get(e.target_id).display_name if e.target_id else None
        event_rows.append({
            'n': i, 'time': e.event_time, 'type': e.event_type,
            'actor': actor, 'target': target, 'zone': e.zone,
            'damage': e.damage, 'text': e.raw_text[:500]
        })
    payload = {
        'fight_id': battle.fight_id,
        'participants': [x[0] for x in participants],
        'events_included': len(event_rows),
        'events_total': len(event_rows),
        'events': event_rows,
    }
    schema = {
        'type': 'object', 'additionalProperties': False,
        'properties': {
            'summary': {'type': 'string'},
            'findings': {'type': 'array', 'items': {'type': 'string'}},
            'quality_notes': {'type': 'array', 'items': {'type': 'string'}},
        },
        'required': ['summary', 'findings', 'quality_notes']
    }
    model = os.environ.get('OPENAI_MODEL', 'gpt-4.1-mini')
    instructions = (
        'Ты аналитик боёв браузерной игры TerraWars. Анализируй только переданные данные. '
        'Не выдумывай события, мотивы, тактику или зоны. Учитывай, что распознанные события '
        'могут быть неполными или ошибочными. Не называй событие подтверждённым попаданием, '
        'если тип не hit. Для каждого численного вывода опирайся на переданные события. '
        'Если событий больше, чем передано, явно укажи, что анализ охватывает только переданный набор. '
        'Отмечай несоответствия и недостаток данных. Пиши по-русски, кратко и предметно.'
    )
    client = OpenAI(api_key=api_key, timeout=45.0, max_retries=1)
    response = client.responses.create(
        model=model,
        instructions=instructions,
        input='Проанализируй бой и верни вывод по заданной JSON-схеме. Данные боя:\n' + json.dumps(payload, ensure_ascii=False),
        text={'format': {'type': 'json_schema', 'name': 'terrawars_battle_analysis', 'strict': True, 'schema': schema}},
        max_output_tokens=1400,
    )
    if not response.output_text:
        raise RuntimeError('OpenAI API вернул пустой ответ.')
    result = json.loads(response.output_text)
    analysis = BattleAnalysis(
        battle_id=battle.id,
        summary=result['summary'],
        findings_json=json.dumps(result['findings'], ensure_ascii=False),
        quality_json=json.dumps(result['quality_notes'], ensure_ascii=False),
        model=model,
    )
    db.session.add(analysis)
    db.session.commit()
    return analysis, None

def profile_stats(player):
    events = BattleEvent.query.filter((BattleEvent.actor_id == player.id) | (BattleEvent.target_id == player.id)).all()
    stats = Counter(); outgoing_zones = Counter(); incoming_zones = Counter(); damage_out = 0; damage_in = 0; heals = Counter(); items = Counter()
    for e in events:
        if e.actor_id == player.id:
            stats[e.event_type] += 1
            if e.event_type in ('hit', 'block', 'dodge', 'attack_attempt'):
                stats['attack_total'] += 1
                if e.zone: outgoing_zones[e.zone] += 1
            if e.event_type == 'hit' and e.damage is not None: damage_out += e.damage
            if e.event_type == 'heal' and e.amount is not None: heals[e.item_name or 'Лечение'] += e.amount
            if e.event_type in ('consumable', 'boost_received') and e.item_name: items[e.item_name] += 1
        if e.target_id == player.id:
            if e.event_type == 'hit':
                stats['received_hit'] += 1
                if e.damage is not None: damage_in += e.damage
                if e.zone: incoming_zones[e.zone] += 1
            elif e.event_type == 'block':
                stats['blocks_placed'] += 1
            elif e.event_type == 'dodge':
                stats['dodges_made'] += 1
    battle_count = BattleParticipant.query.filter_by(player_id=player.id).count()
    return {'events': stats, 'outgoing_zones': outgoing_zones, 'incoming_zones': incoming_zones, 'damage_out': damage_out, 'damage_in': damage_in, 'heals': heals, 'items': items, 'battle_count': battle_count}

@app.route('/', methods=['GET', 'POST'])
def index():
    result = None; error = None; url = request.form.get('battle_url', '').strip()
    if request.method == 'POST':
        try:
            fight_id, title, events, pages, participants, diagnostics = parse_battle(url)
            if not events: raise BattleParseError('Страницы и состав загружены, но анализатор не распознал события журнала.', diagnostics)
            battle, created = save_battle(fight_id, title, url, events, participants)
            ai_error = None
            try:
                ai_analysis, ai_error = analyze_battle_with_ai(battle)
            except Exception as ai_exc:
                db.session.rollback()
                ai_error = f'ИИ-анализ не выполнен: {str(ai_exc)[:240]}'
            result = {'fight_id': fight_id, 'title': title, 'pages': pages, 'event_count': len(events), 'created': created, 'battle_id': battle.id, 'ai_ready': bool(ai_analysis) if 'ai_analysis' in locals() else False, 'diagnostics': diagnostics}
            if not created: flash('Бой обновлён: участники и события перечитаны. Повторных записей не создано.', 'success')
            else: flash('Бой добавлен в общую базу. Профили участников обновлены.', 'success')
            if ai_error: flash(ai_error, 'info')
        except Exception as e:
            db.session.rollback(); error = str(e)
            diagnostics = getattr(e, 'diagnostics', None)
    recent = Battle.query.order_by(Battle.id.desc()).limit(8).all()
    return render_template('index.html', result=result, error=error, diagnostics=locals().get('diagnostics'), url=url, recent=recent, player_count=Player.query.count(), battle_count=Battle.query.count())

@app.route('/players')
def players():
    query = clean(request.args.get('q', ''))
    q = Player.query
    if query: q = q.filter(Player.display_name.ilike(f'%{query}%'))
    items = q.order_by(Player.display_name.asc()).limit(200).all()
    rows = []
    for p in items:
        rows.append((p, BattleParticipant.query.filter_by(player_id=p.id).count()))
    return render_template('players.html', rows=rows, query=query)

@app.route('/player/<int:player_id>')
def player_detail(player_id):
    player = Player.query.get_or_404(player_id); stats = profile_stats(player)
    battles = (db.session.query(Battle).join(BattleParticipant, Battle.id == BattleParticipant.battle_id).filter(BattleParticipant.player_id == player.id).order_by(Battle.id.desc()).all())
    # Show every journal row attributed to this player as the actor. This is
    # deliberately separate from the narrower attack counter: unclassified
    # rows must remain visible so parser misses can be diagnosed instead of
    # silently disappearing from the profile.
    action_rows = []
    for battle in battles:
        rows = (BattleEvent.query.filter(
                    BattleEvent.battle_id == battle.id,
                    (BattleEvent.actor_id == player.id) | (BattleEvent.target_id == player.id))
                .order_by(BattleEvent.id.asc()).all())
        for event in rows:
            role = 'Атаковал' if event.actor_id == player.id else 'Защищался'
            action_rows.append({'battle': battle, 'event': event, 'role': role})
    action_type_counts = Counter(row['event'].event_type for row in action_rows)
    return render_template('player.html', player=player, stats=stats, battles=battles,
                           action_rows=action_rows, action_type_counts=action_type_counts)

@app.route('/battle/<int:battle_id>')
def battle_detail(battle_id):
    battle = Battle.query.get_or_404(battle_id)
    events = BattleEvent.query.filter_by(battle_id=battle.id).order_by(BattleEvent.id.asc()).all()
    analysis = BattleAnalysis.query.filter_by(battle_id=battle.id).first()
    findings = json.loads(analysis.findings_json or '[]') if analysis else []
    quality_notes = json.loads(analysis.quality_json or '[]') if analysis else []
    return render_template('battle.html', battle=battle, events=events, analysis=analysis, findings=findings, quality_notes=quality_notes)

@app.route('/battle/<int:battle_id>/analyze', methods=['POST'])
def battle_analyze(battle_id):
    battle = Battle.query.get_or_404(battle_id)
    try:
        old = BattleAnalysis.query.filter_by(battle_id=battle.id).first()
        if old:
            db.session.delete(old); db.session.flush()
        analysis, error = analyze_battle_with_ai(battle)
        if error: flash(error, 'error')
        else: flash('ИИ-анализ боя готов.', 'success')
    except Exception as exc:
        db.session.rollback()
        flash(f'Не удалось выполнить ИИ-анализ: {str(exc)[:240]}', 'error')
    return redirect(url_for('battle_detail', battle_id=battle.id))

@app.route('/health')
def health(): return {'status': 'ok'}

with app.app_context():
    db.create_all()

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', '5000')), debug=False)
