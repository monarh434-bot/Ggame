import * as THREE from 'https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.js';

const canvas = document.getElementById('game');
const renderer = new THREE.WebGLRenderer({ canvas, antialias: true });
renderer.setSize(window.innerWidth, window.innerHeight);
renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));

const scene = new THREE.Scene();
scene.background = new THREE.Color(0x87ceeb);

const camera = new THREE.PerspectiveCamera(75, window.innerWidth / window.innerHeight, 0.1, 1000);
scene.add(new THREE.AmbientLight(0xffffff, 0.75));
const light = new THREE.DirectionalLight(0xffffff, 1.2);
light.position.set(8, 14, 6);
scene.add(light);

const blockGeo = new THREE.BoxGeometry(1, 1, 1);
const materials = {
  grass: new THREE.MeshLambertMaterial({ color: 0x3cb043 }),
  stone: new THREE.MeshLambertMaterial({ color: 0x858585 }),
  wood: new THREE.MeshLambertMaterial({ color: 0x8b5a2b }),
  leaf: new THREE.MeshLambertMaterial({ color: 0x2b7a2b }),
};

const blocks = new Map();
const players = new Map();
let socket = null;
let myId = null;
let mode = 'place';

const state = {
  pos: new THREE.Vector3(0, 2.1, 5),
  vel: new THREE.Vector3(0, 0, 0),
  grounded: false,
  yaw: 0,
  pitch: -0.35,
  dragging: false,
  dragStartX: 0,
  dragStartY: 0,
  touchMoved: false,
  joystickX: 0,
  joystickY: 0,
  joystickActive: false,
};

const clock = new THREE.Clock();
const cameraDistance = 7.5;
let targetCursor = { x: 0, y: 1, z: 0 };

const cursor = new THREE.Mesh(new THREE.BoxGeometry(1.02,1.02,1.02), new THREE.MeshBasicMaterial({ color: 0xffff00, wireframe: true }));
scene.add(cursor);

const aiSphere = new THREE.Mesh(
  new THREE.SphereGeometry(0.45, 24, 24),
  new THREE.MeshStandardMaterial({ color: 0xff2222, emissive: 0x440000 })
);
aiSphere.position.set(2, 2.5, 2);
scene.add(aiSphere);

function key(x, y, z) { return `${x},${y},${z}`; }
function addLog(msg) {
  const log = document.getElementById('log');
  const div = document.createElement('div');
  div.textContent = msg;
  log.appendChild(div);
  log.scrollTop = log.scrollHeight;
}
function setStatus(msg) { document.getElementById('status').textContent = msg; }
function taskTitle(task) {
  if (!task) return 'нет';
  const m = { build_house:'строит дом', spawn_resources:'создаёт ресурсы', expand_world:'расширяет мир', grow_forest:'сажает лес', balance_economy:'балансирует экономику' };
  return m[task.kind] || task.kind;
}
function updateStats(ai) {
  document.getElementById('aiMood').textContent = `Настроение ИИ: ${ai?.mood || '...'}`;
  document.getElementById('aiTask').textContent = `Задача ИИ: ${taskTitle(ai?.active_task)}`;
  document.getElementById('aiStrategy').textContent = `Стратегия ИИ: ${ai?.last_strategy || '...'}`;
  const inv = ai?.inventory || {};
  document.getElementById('aiInventory').textContent = `Запасы ИИ: дерево ${inv.wood || 0}, камень ${inv.stone || 0}, листья ${inv.leaf || 0}`;
}
function setBlock(x, y, z, blockType) {
  const k = key(x, y, z);
  const old = blocks.get(k);
  if (old) { scene.remove(old); blocks.delete(k); }
  if (blockType === 'air') return;
  const mesh = new THREE.Mesh(blockGeo, materials[blockType] || materials.grass);
  mesh.position.set(x, y, z);
  scene.add(mesh);
  blocks.set(k, mesh);
}
function rebuildWorld(list) {
  for (const mesh of blocks.values()) scene.remove(mesh);
  blocks.clear();
  list.forEach(b => setBlock(b.x, b.y, b.z, b.block_type));
}
function setPlayer(player) {
  if (player.id === myId) return;
  let mesh = players.get(player.id);
  if (!mesh) {
    mesh = new THREE.Mesh(new THREE.BoxGeometry(0.7,1.6,0.7), new THREE.MeshLambertMaterial({ color: 0x3366ff }));
    scene.add(mesh);
    players.set(player.id, mesh);
  }
  mesh.position.set(player.x, player.y, player.z);
}
function isSolidAt(x, y, z) { return blocks.has(key(Math.round(x), Math.floor(y), Math.round(z))); }
function updateCamera() {
  const cosPitch = Math.cos(state.pitch);
  camera.position.x = state.pos.x + Math.sin(state.yaw) * cosPitch * cameraDistance;
  camera.position.y = state.pos.y + 2.0 + Math.sin(-state.pitch) * cameraDistance;
  camera.position.z = state.pos.z + Math.cos(state.yaw) * cosPitch * cameraDistance;
  camera.lookAt(state.pos.x, state.pos.y + 0.8, state.pos.z);
  const fx = Math.sin(state.yaw), fz = Math.cos(state.yaw);
  targetCursor = { x: Math.round(state.pos.x - fx * 2), y: 1, z: Math.round(state.pos.z - fz * 2) };
  cursor.position.set(targetCursor.x, targetCursor.y, targetCursor.z);
}
function tryJump() {
  if (state.grounded) { state.vel.y = 6.2; state.grounded = false; }
}
function applyMovement(dt) {
  const forward = -state.joystickY, strafe = state.joystickX;
  const sin = Math.sin(state.yaw), cos = Math.cos(state.yaw), speed = 4.2;
  state.pos.x += (sin * forward + cos * strafe) * speed * dt;
  state.pos.z += (cos * forward - sin * strafe) * speed * dt;
  state.vel.y -= 14 * dt;
  let nextY = state.pos.y + state.vel.y * dt;
  const footSolid = isSolidAt(state.pos.x, nextY - 1.8, state.pos.z);
  if (state.vel.y <= 0 && footSolid) {
    nextY = Math.floor(nextY - 0.8) + 1.9;
    state.vel.y = 0;
    state.grounded = true;
  } else state.grounded = false;
  if (nextY < 2.1) {
    nextY = 2.1;
    state.vel.y = 0;
    state.grounded = true;
  }
  state.pos.y = nextY;
}
function sendMove() {
  if (socket?.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify({ type:'move', x:state.pos.x, y:state.pos.y, z:state.pos.z }));
  }
}
async function loadWorld() {
  const res = await fetch('/api/world');
  const data = await res.json();
  rebuildWorld(data.blocks);
  if (data.ai?.position) aiSphere.position.set(data.ai.position.x, data.ai.position.y, data.ai.position.z);
  updateStats(data.ai || {});
  addLog(`ИИ: состояние "${data.ai?.mood || 'неизвестно'}"`);
}
function connect(nickname) {
  socket = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/default/${encodeURIComponent(nickname)}`);
  socket.onopen = () => setStatus('Подключено');
  socket.onclose = () => setStatus('Отключено');
  socket.onmessage = (event) => {
    const data = JSON.parse(event.data);
    if (data.type === 'welcome') {
      myId = data.id;
      rebuildWorld(data.world);
      if (data.ai?.position) aiSphere.position.set(data.ai.position.x, data.ai.position.y, data.ai.position.z);
      updateStats(data.ai || {});
      addLog(`Система: вы вошли как ${nickname}`);
    } else if (data.type === 'player_sync' || data.type === 'player_join' || data.type === 'player_leave') {
      (data.players || []).forEach(setPlayer);
    } else if (data.type === 'block') {
      setBlock(data.x, data.y, data.z, data.block_type);
    } else if (data.type === 'chat') {
      addLog(`${data.nickname}: ${data.message}`);
    } else if (data.type === 'ai_message') {
      addLog(data.message);
    } else if (data.type === 'world_snapshot') {
      rebuildWorld(data.blocks || []);
    } else if (data.type === 'ai_state') {
      if (data.ai?.position) aiSphere.position.set(data.ai.position.x, data.ai.position.y, data.ai.position.z);
      updateStats(data.ai || {});
    }
  };
}
async function postBlock(blockType) {
  await fetch('/api/block', {
    method:'POST',
    headers:{ 'Content-Type':'application/json' },
    body:JSON.stringify({ ...targetCursor, block_type:blockType })
  });
  setBlock(targetCursor.x, targetCursor.y, targetCursor.z, blockType);
  if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type:'block', ...targetCursor, block_type:blockType }));
}
function animate() {
  requestAnimationFrame(animate);
  const dt = Math.min(clock.getDelta(), 0.05);
  applyMovement(dt);
  updateCamera();
  sendMove();
  renderer.render(scene, camera);
}
updateCamera();
animate();

window.addEventListener('resize', () => {
  renderer.setSize(window.innerWidth, window.innerHeight);
  camera.aspect = window.innerWidth / window.innerHeight;
  camera.updateProjectionMatrix();
});
['gesturestart','gesturechange','gestureend'].forEach(name => {
  document.addEventListener(name, e => e.preventDefault(), { passive:false });
});
document.addEventListener('touchmove', e => { if (e.scale && e.scale !== 1) e.preventDefault(); }, { passive:false });

document.getElementById('joinBtn').onclick = async () => {
  const nickname = document.getElementById('nickname').value.trim() || 'Игрок';
  await fetch('/api/join', { method:'POST', headers:{ 'Content-Type':'application/json' }, body:JSON.stringify({ nickname }) });
  document.getElementById('joinBox').classList.add('hidden');
  document.getElementById('hud').classList.remove('hidden');
  await loadWorld();
  connect(nickname);
};
document.getElementById('placeBtn').onclick = () => mode = 'place';
document.getElementById('removeBtn').onclick = () => mode = 'remove';
document.getElementById('jumpBtn').onclick = () => tryJump();
document.getElementById('chatToggleBtn').onclick = () => {
  const chat = document.getElementById('chatBox');
  chat.classList.toggle('hidden');
  document.getElementById('chatToggleBtn').textContent = chat.classList.contains('hidden') ? 'Показать чат' : 'Скрыть чат';
};
document.getElementById('sendBtn').onclick = () => {
  const input = document.getElementById('chatInput');
  const message = input.value.trim();
  if (!message) return;
  if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type:'chat', message }));
  input.value = '';
};
canvas.addEventListener('pointerdown', e => {
  state.dragging = true; state.touchMoved = false; state.dragStartX = e.clientX; state.dragStartY = e.clientY;
});
canvas.addEventListener('pointermove', e => {
  if (!state.dragging) return;
  const dx = e.clientX - state.dragStartX, dy = e.clientY - state.dragStartY;
  if (Math.abs(dx) > 2 || Math.abs(dy) > 2) state.touchMoved = true;
  state.dragStartX = e.clientX; state.dragStartY = e.clientY;
  state.yaw -= dx * 0.01; state.pitch -= dy * 0.008;
  state.pitch = Math.max(-1.2, Math.min(0.9, state.pitch));
});
canvas.addEventListener('pointerup', () => { state.dragging = false; });
canvas.addEventListener('pointercancel', () => { state.dragging = false; });
canvas.addEventListener('click', async () => { if (!state.touchMoved) await postBlock(mode === 'place' ? 'wood' : 'air'); });

const joystickBase = document.getElementById('joystickBase');
const joystickKnob = document.getElementById('joystickKnob');
function updateKnob(x, y) {
  const center = { x:70, y:70 };
  let dx = x - center.x, dy = y - center.y;
  const len = Math.hypot(dx, dy), maxLen = 42;
  if (len > maxLen) { dx = dx / len * maxLen; dy = dy / len * maxLen; }
  joystickKnob.style.left = `${40 + dx}px`;
  joystickKnob.style.top = `${40 + dy}px`;
  state.joystickX = dx / maxLen;
  state.joystickY = dy / maxLen;
}
function resetJoystick() {
  joystickKnob.style.left = '40px'; joystickKnob.style.top = '40px';
  state.joystickX = 0; state.joystickY = 0; state.joystickActive = false;
}
joystickBase.addEventListener('pointerdown', e => {
  state.joystickActive = true;
  const r = joystickBase.getBoundingClientRect();
  updateKnob(e.clientX - r.left, e.clientY - r.top);
});
joystickBase.addEventListener('pointermove', e => {
  if (!state.joystickActive) return;
  const r = joystickBase.getBoundingClientRect();
  updateKnob(e.clientX - r.left, e.clientY - r.top);
});
joystickBase.addEventListener('pointerup', resetJoystick);
joystickBase.addEventListener('pointercancel', resetJoystick);
