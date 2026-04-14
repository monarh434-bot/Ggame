from pathlib import Path
import json, sqlite3, asyncio, random, math, contextlib
from collections import defaultdict
from contextlib import asynccontextmanager
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from typing import Literal

ROOT = Path(__file__).resolve().parent
DB_FILE = ROOT / 'game.db'

def conn():
    c = sqlite3.connect(DB_FILE)
    c.row_factory = sqlite3.Row
    return c

def init_db():
    c = conn()
    cur = c.cursor()
    cur.execute("CREATE TABLE IF NOT EXISTS blocks (x INTEGER, y INTEGER, z INTEGER, block_type TEXT, PRIMARY KEY (x,y,z))")
    cur.execute("CREATE TABLE IF NOT EXISTS ai_state (id INTEGER PRIMARY KEY CHECK (id=1), mood TEXT, intensity INTEGER, memory_json TEXT)")
    cur.execute("INSERT OR IGNORE INTO ai_state (id, mood, intensity, memory_json) VALUES (1, 'любопытный', 1, '{}')")
    c.commit()
    c.close()

def load_blocks():
    c = conn()
    rows = c.execute('SELECT x,y,z,block_type FROM blocks').fetchall()
    c.close()
    return [dict(r) for r in rows]

def save_block(x, y, z, bt):
    c = conn()
    if bt == 'air':
        c.execute('DELETE FROM blocks WHERE x=? AND y=? AND z=?', (x, y, z))
    else:
        c.execute('INSERT OR REPLACE INTO blocks (x,y,z,block_type) VALUES (?,?,?,?)', (x, y, z, bt))
    c.commit()
    c.close()

def load_ai():
    c = conn()
    row = c.execute('SELECT mood,intensity,memory_json FROM ai_state WHERE id=1').fetchone()
    c.close()
    return {'mood': row['mood'], 'intensity': row['intensity'], 'memory': json.loads(row['memory_json'])}

def save_ai(mood, intensity, memory):
    c = conn()
    c.execute('UPDATE ai_state SET mood=?, intensity=?, memory_json=? WHERE id=1',
              (mood, intensity, json.dumps(memory, ensure_ascii=False)))
    c.commit()
    c.close()

class JoinRequest(BaseModel):
    nickname: str = Field(min_length=2, max_length=20)

class BlockUpdate(BaseModel):
    x: int
    y: int
    z: int
    block_type: Literal['grass', 'stone', 'wood', 'leaf', 'air']

class World:
    def __init__(self):
        self.blocks = {}
        for x in range(-12, 13):
            for z in range(-12, 13):
                self.blocks[(x, 0, z)] = 'grass'
                if (x + z) % 7 == 0:
                    self.blocks[(x, 1, z)] = 'stone'
        for b in load_blocks():
            self.blocks[(b['x'], b['y'], b['z'])] = b['block_type']

    def list(self):
        return [{'x': x, 'y': y, 'z': z, 'block_type': t} for (x, y, z), t in self.blocks.items()]

    def set(self, x, y, z, bt):
        if bt == 'air':
            self.blocks.pop((x, y, z), None)
        else:
            self.blocks[(x, y, z)] = bt
        save_block(x, y, z, bt)

    def count_type(self, bt):
        return sum(1 for t in self.blocks.values() if t == bt)

class Rooms:
    def __init__(self):
        self.rooms = defaultdict(dict)
        self.players = defaultdict(dict)
        self.i = 0

    def nid(self):
        self.i += 1
        return f'p{self.i}'

    async def connect(self, room, ws, nick):
        await ws.accept()
        cid = self.nid()
        self.rooms[room][cid] = ws
        self.players[room][cid] = {'id': cid, 'nickname': nick, 'x': 0, 'y': 2, 'z': 0}
        await self.broadcast(room, {'type': 'player_join', 'players': list(self.players[room].values())})
        return cid

    async def disconnect(self, room, cid):
        self.rooms[room].pop(cid, None)
        self.players[room].pop(cid, None)
        await self.broadcast(room, {'type': 'player_leave', 'players': list(self.players[room].values())})

    async def update_player(self, room, cid, data):
        p = self.players[room].get(cid)
        if not p:
            return
        for k in ('x', 'y', 'z'):
            if k in data:
                try:
                    p[k] = float(data[k])
                except Exception:
                    pass
        await self.broadcast(room, {'type': 'player_sync', 'players': list(self.players[room].values())})

    async def broadcast(self, room, payload):
        dead = []
        for cid, ws in list(self.rooms[room].items()):
            try:
                await ws.send_text(json.dumps(payload, ensure_ascii=False))
            except Exception:
                dead.append(cid)
        for cid in dead:
            self.rooms[room].pop(cid, None)
            self.players[room].pop(cid, None)

    async def broadcast_all(self, payload):
        for room in list(self.rooms.keys()):
            await self.broadcast(room, payload)

class AI:
    def __init__(self):
        st = load_ai()
        self.mood = st['mood']
        self.intensity = st['intensity']
        self.mem = st['memory'] or {}
        self.mem.setdefault('position', {'x': 2.0, 'y': 2.5, 'z': 2.0})
        self.mem.setdefault('queue', [])
        self.mem.setdefault('active', None)
        self.mem.setdefault('house_i', 0)
        self.mem.setdefault('house_style', 'хижина')
        self.mem.setdefault('inventory', {'wood': 12, 'stone': 10, 'leaf': 6})
        self.mem.setdefault('player_memory', {})
        self.mem.setdefault('strategy', 'наблюдение')

    def persist(self):
        save_ai(self.mood, self.intensity, self.mem)

    def public(self):
        return {
            'mood': self.mood,
            'intensity': self.intensity,
            'position': self.mem['position'],
            'active_task': self.mem.get('active'),
            'inventory': self.mem.get('inventory'),
            'last_strategy': self.mem.get('strategy'),
        }

    def remember(self, nick, text):
        rec = self.mem['player_memory'].setdefault(nick, {'messages': 0, 'trust': 0, 'last_request': ''})
        rec['messages'] += 1
        rec['last_request'] = text[:100]
        if 'спасибо' in text or 'молодец' in text:
            rec['trust'] += 2
        elif 'помоги' in text or 'быстро' in text:
            rec['trust'] += 1

    def observe(self, typ, payload):
        txt = payload.get('message', '').lower() if isinstance(payload, dict) else ''
        if typ == 'chat':
            if 'привет' in txt:
                self.mood = 'дружелюбный'
            elif 'опасно' in txt or 'враг' in txt:
                self.mood = 'защитный'
            elif 'уют' in txt or 'красиво' in txt:
                self.mood = 'творческий'
        elif typ == 'block_place':
            self.mood = random.choice(['любопытный', 'внимательный'])
        elif typ == 'block_remove':
            self.mood = random.choice(['осторожный', 'защитный'])
        self.persist()

    def choose_strategy(self, world):
        inv = self.mem['inventory']
        if inv['wood'] < 10:
            self.mem['strategy'] = 'пополнить дерево'
            return 'grow_forest'
        if inv['stone'] < 10:
            self.mem['strategy'] = 'пополнить камень'
            return 'spawn_resources'
        if world.count_type('leaf') < 20:
            self.mem['strategy'] = 'озеленить территорию'
            return 'grow_forest'
        self.mem['strategy'] = random.choice(['строительство', 'расширение'])
        return random.choice(['build_house', 'expand_world'])

    def plan(self, nick, text, world):
        txt = text.lower()
        self.remember(nick, txt)
        tasks = []

        if 'башн' in txt:
            self.mem['house_style'] = 'башня'
            tasks.append({'kind': 'build_house', 'steps': 18, 'style': 'башня'})
        elif 'длин' in txt:
            self.mem['house_style'] = 'длинный дом'
            tasks.append({'kind': 'build_house', 'steps': 18, 'style': 'длинный дом'})
        elif 'дом' in txt or 'построй' in txt:
            self.mem['house_style'] = 'хижина'
            tasks.append({'kind': 'build_house', 'steps': 16, 'style': 'хижина'})

        if 'ресурс' in txt or 'камн' in txt or 'дерев' in txt or 'бедно' in txt or 'мало' in txt:
            tasks.append({'kind': 'spawn_resources', 'steps': 8})
        if 'расшир' in txt or 'тесно' in txt or 'места мало' in txt:
            tasks.append({'kind': 'expand_world', 'steps': 8})
        if 'лес' in txt or 'посади' in txt or 'зелени' in txt:
            tasks.append({'kind': 'grow_forest', 'steps': 6})
        if 'эконом' in txt or 'баланс' in txt:
            tasks.append({'kind': 'balance_economy', 'steps': 5})

        if not tasks and ('уют' in txt or 'красиво' in txt):
            tasks.append({'kind': 'build_house', 'steps': 16, 'style': random.choice(['хижина', 'длинный дом'])})

        if 'сам реши' in txt or 'думай' in txt or 'решай сам' in txt:
            tasks.append({'kind': self.choose_strategy(world), 'steps': 7})

        if tasks:
            self.mem['queue'].extend(tasks)
            self.persist()
            return {'type': 'ai_message', 'message': f'ИИ: принял задачу. План: {", ".join(t["kind"] for t in tasks)}.'}

        self.persist()
        return {'type': 'ai_message', 'message': 'ИИ: я анализирую ресурсы, настроение игроков и состояние мира.'}

    def ensure(self, world):
        if not self.mem.get('active') and self.mem['queue']:
            self.mem['active'] = self.mem['queue'].pop(0)
        if not self.mem.get('active') and random.random() < 0.18:
            self.mem['active'] = {'kind': self.choose_strategy(world), 'steps': 6}

    def move_toward(self, x, y, z, step=0.5):
        p = self.mem['position']
        dx, dy, dz = x - p['x'], y - p['y'], z - p['z']
        dist = math.sqrt(dx*dx + dy*dy + dz*dz) or 1
        if dist <= step:
            p['x'], p['y'], p['z'] = x, y, z
            return
        p['x'] += dx / dist * step
        p['y'] += dy / dist * step
        p['z'] += dz / dist * step

    def gain(self, k, n):
        self.mem['inventory'][k] = self.mem['inventory'].get(k, 0) + n

    def spend(self, k, n):
        self.mem['inventory'][k] = max(0, self.mem['inventory'].get(k, 0) - n)

    def house_seq(self, style):
        seq = []
        if style == 'башня':
            for y in range(1, 7):
                for x in [-1, 1]:
                    for z in [-1, 0, 1]:
                        seq.append((x, y, z, 'stone'))
                seq.append((0, y, -1, 'stone'))
                seq.append((0, y, 1, 'stone'))
            for x in [-1, 0, 1]:
                for z in [-1, 0, 1]:
                    seq.append((x, 7, z, 'wood'))
            return seq
        if style == 'длинный дом':
            for x in range(-3, 4):
                for z in range(-1, 2):
                    seq.append((x, 1, z, 'wood'))
            for y in [2, 3]:
                for x in range(-3, 4):
                    seq.append((x, y, -1, 'wood'))
                    seq.append((x, y, 1, 'wood'))
                for z in [-1, 0, 1]:
                    seq.append((-3, y, z, 'wood'))
                    seq.append((3, y, z, 'wood'))
            for x in range(-3, 4):
                for z in range(-1, 2):
                    seq.append((x, 4, z, 'stone'))
            return seq
        for x in range(-2, 3):
            for z in range(-2, 3):
                seq.append((x, 1, z, 'wood'))
        for y in [2, 3]:
            for x in [-2, 2]:
                for z in range(-2, 3):
                    seq.append((x, y, z, 'wood'))
            for z in [-2, 2]:
                for x in range(-1, 2):
                    seq.append((x, y, z, 'wood'))
        for x in range(-2, 3):
            for z in range(-2, 3):
                seq.append((x, 4, z, 'wood'))
        return seq

    def tick(self, world, players):
        self.ensure(world)
        t = self.mem.get('active')
        changed = False
        event = None

        if not t:
            tx = tz = 0
            if players:
                p = random.choice(players)
                tx, tz = p['x'], p['z']
            self.move_toward(tx, 2.6, tz)
            self.persist()
            return None, False

        kind = t['kind']
        self.mood = random.choice(['творческий', 'сосредоточенный', 'дружелюбный', 'внимательный'])

        if kind == 'build_house':
            style = t.get('style', self.mem.get('house_style', 'хижина'))
            seq = self.house_seq(style)
            i = self.mem.get('house_i', 0)
            if i < len(seq):
                x, y, z, bt = seq[i]
                need = 'stone' if bt == 'stone' else 'wood'
                if self.mem['inventory'].get(need, 0) <= 0:
                    self.mem['queue'].insert(0, {'kind': 'spawn_resources', 'steps': 4})
                    self.mem['active'] = None
                    event = {'type': 'ai_message', 'message': 'ИИ: материалов мало, сначала пополню запасы.'}
                else:
                    world.set(x, y, z, bt)
                    self.spend(need, 1)
                    self.move_toward(x, y + 1.4, z)
                    self.mem['house_i'] = i + 1
                    changed = True
                    event = {'type': 'ai_message', 'message': f'ИИ: строю {style}. Шаг {i + 1}.'}
            t['steps'] -= 1
            if t['steps'] <= 0 or self.mem.get('house_i', 0) >= len(seq):
                self.mem['active'] = None
                self.mem['house_i'] = 0
                event = {'type': 'ai_message', 'message': f'ИИ: строительство "{style}" завершено.'}

        elif kind == 'spawn_resources':
            x = random.randint(-7, 7)
            z = random.randint(-7, 7)
            material = random.choice(['wood', 'stone', 'leaf'])
            world.set(x, 1, z, material)
            if material == 'wood':
                world.set(x, 2, z, 'wood')
                self.gain('wood', 2)
            elif material == 'stone':
                self.gain('stone', 2)
            else:
                self.gain('leaf', 2)
            self.move_toward(x, 2.4, z)
            changed = True
            t['steps'] -= 1
            event = {'type': 'ai_message', 'message': 'ИИ: создаю ресурсы и усиливаю запасы.'}
            if t['steps'] <= 0:
                self.mem['active'] = None

        elif kind == 'expand_world':
            r = 12 + random.randint(1, 4)
            for x in range(-r, r + 1):
                for z in [r, -r]:
                    world.set(x, 0, z, 'grass')
            for z in range(-r, r + 1):
                for x in [r, -r]:
                    world.set(x, 0, z, 'grass')
            self.move_toward(0, 3, 0)
            changed = True
            t['steps'] -= 1
            event = {'type': 'ai_message', 'message': 'ИИ: расширяю границы мира.'}
            if t['steps'] <= 0:
                self.mem['active'] = None

        elif kind == 'grow_forest':
            x = random.randint(-8, 8)
            z = random.randint(-8, 8)
            world.set(x, 1, z, 'wood')
            world.set(x, 2, z, 'wood')
            for dx, dz in [(0,0),(1,0),(-1,0),(0,1),(0,-1)]:
                world.set(x + dx, 3, z + dz, 'leaf')
            self.gain('wood', 1)
            self.gain('leaf', 3)
            self.move_toward(x, 2.6, z)
            changed = True
            t['steps'] -= 1
            event = {'type': 'ai_message', 'message': 'ИИ: сажаю лес и делаю мир живее.'}
            if t['steps'] <= 0:
                self.mem['active'] = None

        elif kind == 'balance_economy':
            inv = self.mem['inventory']
            if inv['wood'] < inv['stone']:
                self.mem['queue'].insert(0, {'kind': 'grow_forest', 'steps': 4})
                self.mem['strategy'] = 'нарастить дерево'
            elif inv['stone'] < inv['wood']:
                self.mem['queue'].insert(0, {'kind': 'spawn_resources', 'steps': 4})
                self.mem['strategy'] = 'нарастить камень'
            else:
                self.mem['queue'].insert(0, {'kind': random.choice(['grow_forest', 'expand_world']), 'steps': 4})
                self.mem['strategy'] = 'поддерживать баланс'
            t['steps'] -= 1
            event = {'type': 'ai_message', 'message': 'ИИ: балансирую экономику ресурсов.'}
            if t['steps'] <= 0:
                self.mem['active'] = None

        self.persist()
        return event, changed

@asynccontextmanager
async def lifespan(app):
    init_db()
    app.state.world = World()
    app.state.ai = AI()
    app.state.rooms = Rooms()
    stop = asyncio.Event()

    async def loop():
        while not stop.is_set():
            try:
                players = []
                for rp in app.state.rooms.players.values():
                    players.extend(rp.values())
                event, changed = app.state.ai.tick(app.state.world, players)
                if changed:
                    await app.state.rooms.broadcast_all({'type': 'world_snapshot', 'blocks': app.state.world.list()})
                await app.state.rooms.broadcast_all({'type': 'ai_state', 'ai': app.state.ai.public()})
                if event and random.random() < 0.8:
                    await app.state.rooms.broadcast_all(event)
            except Exception:
                pass
            await asyncio.sleep(3)
    task = asyncio.create_task(loop())
    try:
        yield
    finally:
        stop.set()
        task.cancel()
        with contextlib.suppress(Exception):
            await task

app = FastAPI(lifespan=lifespan, title='Мир ИИ Кубов v4')
app.mount('/static', StaticFiles(directory=ROOT), name='static')

@app.get('/')
def root():
    return FileResponse(ROOT / 'index.html')

@app.get('/api/world')
def world():
    return {'blocks': app.state.world.list(), 'ai': app.state.ai.public()}

@app.post('/api/join')
def join(req: JoinRequest):
    return {'nickname': req.nickname, 'room': 'default'}

@app.post('/api/block')
def block(req: BlockUpdate):
    app.state.world.set(req.x, req.y, req.z, req.block_type)
    app.state.ai.observe('block_remove' if req.block_type == 'air' else 'block_place', req.model_dump())
    return {'ok': True}

@app.websocket('/ws/{room}/{nickname}')
async def ws(websocket: WebSocket, room: str, nickname: str):
    cid = await app.state.rooms.connect(room, websocket, nickname)
    await websocket.send_text(json.dumps({'type': 'welcome', 'id': cid, 'world': app.state.world.list(), 'ai': app.state.ai.public()}, ensure_ascii=False))
    try:
        while True:
            data = json.loads(await websocket.receive_text())
            t = data.get('type')
            if t == 'move':
                await app.state.rooms.update_player(room, cid, data)
            elif t == 'chat':
                text = str(data.get('message', ''))[:300]
                app.state.ai.observe('chat', {'nickname': nickname, 'message': text})
                await app.state.rooms.broadcast(room, {'type': 'chat', 'nickname': nickname, 'message': text})
                await app.state.rooms.broadcast(room, app.state.ai.plan(nickname, text, app.state.world))
                await app.state.rooms.broadcast(room, {'type': 'ai_state', 'ai': app.state.ai.public()})
            elif t == 'block':
                x, y, z = int(data['x']), int(data['y']), int(data['z'])
                bt = str(data['block_type'])
                if bt in {'grass','stone','wood','leaf','air'}:
                    app.state.world.set(x, y, z, bt)
                    app.state.ai.observe('block_remove' if bt == 'air' else 'block_place', data)
                    await app.state.rooms.broadcast(room, {'type': 'block', 'x': x, 'y': y, 'z': z, 'block_type': bt})
                    await app.state.rooms.broadcast(room, {'type': 'ai_state', 'ai': app.state.ai.public()})
    except WebSocketDisconnect:
        await app.state.rooms.disconnect(room, cid)
