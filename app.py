from flask import Flask, render_template, request, redirect, url_for, flash
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import func
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
from hashlib import sha256
from collections import Counter, defaultdict
import requests, re, time, os
from bs4 import BeautifulSoup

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
ZONE_RE = r"голову|голова|грудь|корпус|живот|пах|ноги|ногу|ниже пояса"
# Safety gate: never turn arbitrary fragments of battle text into player records.
PLAYER_NAME_RE = re.compile(r"^[A-Za-zА-Яа-яЁё0-9_-]{2,24}$")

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

def parse_page(html):
    soup = BeautifulSoup(html, 'html.parser')
    blocks = []
    for node in soup.select('td, div, p, tr'):
        txt = clean(node.get_text(' ', strip=True))
        if txt and len(txt) > 12 and txt not in blocks:
            blocks.append(txt)
    if not blocks:
        blocks = [clean(x) for x in soup.get_text('\n').splitlines() if clean(x)]
    events, current_time = [], ''
    keywords = ['получил усиление', 'принял ', 'почувствовал эффект', 'метил', 'зарядил', 'попытался', 'пробил', 'достал', 'увернулся', 'сместился', 'закрыл', 'блок', 'напал на', 'проиграл бой', 'победил']
    for b in blocks:
        if TIME_RE.match(b):
            current_time = b
        elif any(k in b.lower() for k in keywords):
            events.append({'time': current_time, 'text': b})
    unique, seen = [], set()
    for e in events:
        key = (e['time'], e['text'])
        if key not in seen:
            seen.add(key); unique.append(e)
    return soup, unique

def parse_battle(url):
    p = urlparse(url)
    q = parse_qs(p.query)
    fight_id = q.get('fight_id', [None])[0]
    if p.scheme != 'https' or p.hostname != 'terrawars.ru' or p.port not in (None, 443) or not fight_id or not re.fullmatch(r'\d+', fight_id) or p.path != '/fight2_info.php':
        raise ValueError('Нужна HTTPS-ссылка вида https://terrawars.ru/fight2_info.php?fight_id=...')
    session = requests.Session(); session.headers.update({'User-Agent': UA})
    first_html = get_page(url, session)
    first_soup, _ = parse_page(first_html)
    original_start = int(q.get('start', ['0'])[0])
    offsets = {0, original_start}
    for a in first_soup.select('a[href]'):
        href = a.get('href', '')
        if 'fight2_info.php' in href and 'fight_id' in href:
            full = requests.compat.urljoin(url, href); qs = parse_qs(urlparse(full).query)
            if qs.get('fight_id', [None])[0] == fight_id:
                try: offsets.add(int(qs.get('start', ['0'])[0]))
                except ValueError: pass
    if len(offsets) == 1: offsets.update(range(20, 201, 20))
    all_events, pages_read, empty_streak = [], 0, 0
    for start in sorted(offsets):
        try:
            html = first_html if start == original_start else get_page(make_page_url(url, start), session)
            _, ev = parse_page(html); pages_read += 1
            if ev: all_events.extend(ev); empty_streak = 0
            else: empty_streak += 1
            if empty_streak >= 2 and start >= 40: break
            time.sleep(0.1)
        except requests.RequestException:
            continue
    seen, deduped = set(), []
    for e in all_events:
        key = (e['time'], e['text'])
        if key not in seen: seen.add(key); deduped.append(e)
    title_text = clean(first_soup.get_text(' ', strip=True))
    m = re.search(r'ИСТОРИЯ БОЯ:\s*#?(\d+)\s*(.*?)(?:Начало боя:|$)', title_text, re.I)
    title = m.group(2).strip() if m else f'Бой #{fight_id}'
    return fight_id, title, deduped, pages_read

def classify_event(ev):
    """Conservative event extraction. Unknown wording is retained as 'other', never guessed."""
    t, tm = ev['text'], ev.get('time', '')
    result = {'time': tm, 'text': t, 'type': 'other', 'actor': None, 'target': None, 'zone': None, 'damage': None, 'amount': None, 'item': None}
    hm = HEAL_RE.search(t)
    if hm:
        result.update(type='heal', actor=clean(t.split(' почувствовал эффект', 1)[0]), item=clean(hm.group(1)), amount=int(hm.group(2)))
        return result
    bg = BOOST_GOT_RE.search(t)
    if bg:
        result.update(type='boost_received', actor=clean(bg.group(1)), item=clean(bg.group(2)))
        return result
    bu = BOOST_USE_RE.search(t)
    if bu:
        result.update(type='consumable', actor=clean(bu.group(1)), item=clean(bu.group(2)))
        return result
    # Recognize an explicit named target and body zone only when wording is unambiguous.
    hit = re.search(rf'^(.+?)\s+(?:пробил|достал|попал)\s+(.+?)\s+(?:в|по)\s+({ZONE_RE})', t, re.I)
    dm = DAMAGE_RE.search(t)
    if hit:
        result.update(type='hit', actor=clean(hit.group(1)), target=clean(hit.group(2)), zone=hit.group(3).lower())
        if dm: result['damage'] = int(dm.group(1))
        return result
    attempt = re.search(rf'^(.+?)\s+(?:метил|зарядил|попытался.*?)\s+(?:в|по)\s+({ZONE_RE})', t, re.I)
    if attempt:
        result.update(type='attack_attempt', actor=clean(attempt.group(1)), zone=attempt.group(2).lower())
        return result
    block = re.search(r'^(.+?)\s+(?:поставил блок|заблокировал|закрылся|закрыл удар)', t, re.I)
    if block:
        result.update(type='block', actor=clean(block.group(1))); return result
    dodge = re.search(r'^(.+?)\s+(?:увернулся|ушел корпусом|сместился|отпрыгнул)', t, re.I)
    if dodge:
        result.update(type='dodge', actor=clean(dodge.group(1))); return result
    return result

def valid_player_name(name):
    name = clean(name or '')
    return name if PLAYER_NAME_RE.fullmatch(name) else None

def get_or_create_player(name):
    name = valid_player_name(name)
    if not name: return None
    key = name.casefold()
    player = Player.query.filter_by(name=key).first()
    if not player:
        player = Player(name=key, display_name=name); db.session.add(player); db.session.flush()
    return player

def save_battle(fight_id, title, url, events):
    battle = Battle.query.filter_by(fight_id=str(fight_id)).first()
    if battle:
        return battle, False
    battle = Battle(fight_id=str(fight_id), title=title[:255], source_url=url, event_count=len(events))
    db.session.add(battle); db.session.flush()
    participants = set()
    accepted_events = 0
    for ev in events:
        item = classify_event(ev)
        # Reject the whole event if a supposed participant is actually a sentence fragment.
        actor_name = valid_player_name(item['actor'])
        target_name = valid_player_name(item['target'])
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
        key = sha256((ev.get('time', '') + '\0' + ev['text']).encode('utf-8')).hexdigest()
        db.session.add(BattleEvent(battle_id=battle.id, event_key=key, event_time=ev.get('time', ''), raw_text=ev['text'], event_type=item['type'], actor_id=actor.id if actor else None, target_id=target.id if target else None, zone=item['zone'], damage=item['damage'], amount=item['amount'], item_name=item['item']))
    # Fail closed: a battle with no safely identified participants must not pollute the shared DB.
    if len(participants) < 2 or accepted_events == 0:
        db.session.rollback()
        raise ValueError('Не удалось безопасно определить обоих участников боя. Ничего не сохранено. Нужна проверка HTML журнала и адаптация парсера.')
    for pid in participants:
        db.session.add(BattleParticipant(battle_id=battle.id, player_id=pid))
    db.session.commit()
    return battle, True

def profile_stats(player):
    events = BattleEvent.query.filter((BattleEvent.actor_id == player.id) | (BattleEvent.target_id == player.id)).all()
    stats = Counter(); outgoing_zones = Counter(); incoming_zones = Counter(); damage_out = 0; damage_in = 0; heals = Counter(); items = Counter()
    for e in events:
        if e.actor_id == player.id:
            stats[e.event_type] += 1
            if e.event_type == 'hit' and e.damage is not None: damage_out += e.damage
            if e.event_type == 'attack_attempt' and e.zone: outgoing_zones[e.zone] += 1
            if e.event_type == 'hit' and e.zone: outgoing_zones[e.zone] += 1
            if e.event_type == 'heal' and e.amount is not None: heals[e.item_name or 'Лечение'] += e.amount
            if e.event_type in ('consumable', 'boost_received') and e.item_name: items[e.item_name] += 1
        if e.target_id == player.id:
            if e.event_type == 'hit':
                stats['received_hit'] += 1
                if e.damage is not None: damage_in += e.damage
                if e.zone: incoming_zones[e.zone] += 1
    battle_count = BattleParticipant.query.filter_by(player_id=player.id).count()
    return {'events': stats, 'outgoing_zones': outgoing_zones, 'incoming_zones': incoming_zones, 'damage_out': damage_out, 'damage_in': damage_in, 'heals': heals, 'items': items, 'battle_count': battle_count}

@app.route('/', methods=['GET', 'POST'])
def index():
    result = None; error = None; url = request.form.get('battle_url', '').strip()
    if request.method == 'POST':
        try:
            fight_id, title, events, pages = parse_battle(url)
            if not events: raise ValueError('Страницы загрузились, но анализатор пока не распознал события журнала.')
            battle, created = save_battle(fight_id, title, url, events)
            result = {'fight_id': fight_id, 'title': title, 'pages': pages, 'event_count': len(events), 'created': created, 'battle_id': battle.id}
            if not created: flash('Этот бой уже есть в общей базе. Повторно статистика не начислялась.', 'info')
            else: flash('Бой добавлен в общую базу. Профили участников обновлены.', 'success')
        except Exception as e:
            db.session.rollback(); error = str(e)
    recent = Battle.query.order_by(Battle.id.desc()).limit(8).all()
    return render_template('index.html', result=result, error=error, url=url, recent=recent, player_count=Player.query.count(), battle_count=Battle.query.count())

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
    return render_template('player.html', player=player, stats=stats, battles=battles)

@app.route('/battle/<int:battle_id>')
def battle_detail(battle_id):
    battle = Battle.query.get_or_404(battle_id)
    events = BattleEvent.query.filter_by(battle_id=battle.id).order_by(BattleEvent.id.asc()).all()
    return render_template('battle.html', battle=battle, events=events)

@app.route('/health')
def health(): return {'status': 'ok'}

with app.app_context():
    db.create_all()

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', '5000')), debug=False)
