// 성균관대가 만든 G-code를 글자 그대로 다시 읽어 3D로 보여 줍니다. 그래서 G-code가 잘못되면 그림도 이상하게 나옵니다.
// 시편 윗면을 잘게 나눈 격자로 두고, 공구가 지나간 자리를 그 깊이만큼 낮춥니다. 실제 장비나 UNIST 화면의 상태가 아닙니다.
import * as THREE from "three";
import { OrbitControls } from "./vendor/OrbitControls.js";
import { RoomEnvironment } from "./vendor/RoomEnvironment.js";

const CELL = 0.3;           // 격자 간격(mm)
const FLUTE = 15, STICK_OUT = 25;  // UNIST 기본 엔드밀의 날 길이와 튀어나온 길이(mm)
// G-code의 X(앞), Y(오른쪽), Z(위)를 화면의 앞, 오른쪽, 위로 옮깁니다. 로봇 앞에 서서 로봇을 바라보는 방향입니다.
const at = (x, y, z = 0) => new THREE.Vector3(y, z, x);
const metal = (color, roughness = 0.32, more = {}) => new THREE.MeshStandardMaterial({color, roughness, metalness: 0.95, ...more});

/** G01 줄마다 [X, Y, Z, 이송속도]. 적지 않은 축은 앞의 값을 이어 쓰고, 처음 자리는 시편 모서리입니다. */
function readMoves(gcode) {
  const at = {X: 0, Y: 0, Z: 0, F: 600}, points = [[0, 0, 0, 600]];
  for (const line of gcode.split("\n")) if (/^G0?[01]\b/.test(line)) {
    for (const [, name, value] of line.matchAll(/([XYZF])(-?\d+(?:\.\d*)?)/g)) at[name] = Number(value);
    points.push([at.X, at.Y, at.Z, at.F]);
  }
  return points;
}

function box(size, center, material) {
  const mesh = new THREE.Mesh(new THREE.BoxGeometry(...size), material);
  mesh.position.set(...center);
  mesh.castShadow = mesh.receiveShadow = true;
  return mesh;
}

/** 글자가 적힌 판. flat이면 바닥에 눕히고, 아니면 언제나 카메라를 봅니다. */
function words(text, height, {color = "#1d2a33", back = "", flat = false} = {}) {
  const canvas = document.createElement("canvas"), pen = canvas.getContext("2d"), font = "600 64px 'Malgun Gothic','Segoe UI',sans-serif";
  pen.font = font;
  canvas.width = Math.ceil(pen.measureText(text).width) + 56;
  canvas.height = 104;
  if (back) { pen.fillStyle = back; pen.beginPath(); pen.roundRect(0, 0, canvas.width, canvas.height, 26); pen.fill(); }
  pen.font = font; pen.fillStyle = color; pen.textBaseline = "middle"; pen.fillText(text, 28, 55);
  const map = new THREE.CanvasTexture(canvas), width = height * canvas.width / canvas.height;
  map.colorSpace = THREE.SRGBColorSpace;
  map.anisotropy = 8;
  if (flat) {
    const mesh = new THREE.Mesh(new THREE.PlaneGeometry(width, height), new THREE.MeshBasicMaterial({map, transparent: true, depthWrite: false}));
    mesh.rotation.x = -Math.PI / 2;
    return mesh;
  }
  const sprite = new THREE.Sprite(new THREE.SpriteMaterial({map, depthTest: false, transparent: true}));
  sprite.scale.set(width, height, 1);
  sprite.renderOrder = 6;
  return sprite;
}

/** 시편. cut으로 깎고 heal로 처음 모양으로 되돌립니다. */
class Plate extends THREE.Group {
  constructor({length_mm: length, width_mm: width, thickness_mm: thickness}) {
    super();
    const rows = this.rows = Math.round(length / CELL) + 1, columns = this.columns = Math.round(width / CELL) + 1;
    this.stepX = length / (rows - 1);
    this.stepY = width / (columns - 1);
    const place = new Float32Array(rows * columns * 3), index = new Uint32Array((rows - 1) * (columns - 1) * 6);
    for (let i = 0, k = 0, n = 0; i < rows; i++) for (let j = 0; j < columns; j++, k++) {
      place[k * 3] = j * this.stepY;
      place[k * 3 + 2] = i * this.stepX;
      if (i < rows - 1 && j < columns - 1) for (const corner of [k, k + columns, k + 1, k + 1, k + columns, k + columns + 1]) index[n++] = corner;
    }
    const shape = new THREE.BufferGeometry();
    this.place = new THREE.BufferAttribute(place, 3).setUsage(THREE.DynamicDrawUsage);
    this.tint = new THREE.BufferAttribute(new Float32Array(place.length), 3).setUsage(THREE.DynamicDrawUsage);
    shape.setAttribute("position", this.place).setAttribute("color", this.tint).setIndex(new THREE.BufferAttribute(index, 1));
    shape.computeBoundingSphere();
    const top = new THREE.Mesh(shape, metal(0xffffff, 0.36, {vertexColors: true, flatShading: true}));
    top.receiveShadow = true;
    const side = metal(0xaab2ba, 0.4), open = new THREE.MeshBasicMaterial({visible: false});
    this.add(top, box([width, thickness, length], [width / 2, -thickness / 2, length / 2], [side, side, open, side, side, side]));
    this.heal();
  }
  heal() {
    // 결 방향으로 아주 옅고 가는 줄을 넣어 금속판처럼 보이게 합니다.
    const grain = Array.from({length: this.columns}, () => 0.46 + 0.03 * Math.random());
    for (let k = 0; k < this.place.count; k++) {
      const shade = grain[k % this.columns];
      this.place.setY(k, 0);
      this.tint.setXYZ(k, shade, shade * 1.03, shade * 1.07);
    }
    this.place.needsUpdate = this.tint.needsUpdate = true;
  }
  /** 공구가 a에서 b로 곧게 갈 때 지나는 자리를 깎습니다. 원을 띄엄띄엄 찍으면 폭이 군데군데 좁아져, 선까지의 거리로 셈합니다. */
  cut([ax, ay], [bx, by], z, radius) {
    const {stepX, stepY, rows, columns, place, tint} = this, dx = bx - ax, dy = by - ay, long = dx * dx + dy * dy || 1;
    for (let i = Math.max(0, Math.ceil((Math.min(ax, bx) - radius) / stepX)); i <= Math.min(rows - 1, Math.floor((Math.max(ax, bx) + radius) / stepX)); i++) {
      for (let j = Math.max(0, Math.ceil((Math.min(ay, by) - radius) / stepY)); j <= Math.min(columns - 1, Math.floor((Math.max(ay, by) + radius) / stepY)); j++) {
        const px = i * stepX - ax, py = j * stepY - ay, share = Math.max(0, Math.min(1, (px * dx + py * dy) / long)), k = i * columns + j;
        if ((px - share * dx) ** 2 + (py - share * dy) ** 2 > radius * radius + 1e-6 || place.getY(k) <= z) continue;
        place.setY(k, z);
        tint.setXYZ(k, 0.86, 0.88, 0.9);
      }
    }
    place.needsUpdate = tint.needsUpdate = true;
  }
}

/** 2날 평엔드밀과 스핀들 끝. 날 끝이 원점입니다. 스핀들은 뒤가 비쳐 보이게 그립니다. */
function endMill(diameter) {
  const radius = diameter / 2, around = 40, up = 44, points = [0, 0, 0], faces = [];
  const twist = FLUTE * Math.tan(Math.PI / 6) / radius; // 비틀림각 30도
  for (let row = 0; row <= up; row++) for (let k = 0; k < around; k++) {
    const angle = k / around * Math.PI * 2, r = radius * (0.5 + 0.5 * Math.abs(Math.cos(angle)) ** 0.55), turned = angle + twist * row / up;
    points.push(r * Math.cos(turned), FLUTE * row / up, r * Math.sin(turned));
  }
  for (let k = 0; k < around; k++) {
    faces.push(0, 1 + k, 1 + (k + 1) % around);
    for (let row = 0; row < up; row++) {
      const a = 1 + row * around + k, b = 1 + row * around + (k + 1) % around;
      faces.push(a, a + around, b, b, a + around, b + around);
    }
  }
  const shape = new THREE.BufferGeometry().setAttribute("position", new THREE.Float32BufferAttribute(points, 3)).setIndex(faces);
  shape.computeVertexNormals();
  const tool = new THREE.Group(), nut = Math.max(12, radius + 5);
  tool.add(new THREE.Mesh(shape, metal(0xe2ad45, 0.22)));
  for (const [low, high, bottom, top, color] of [[FLUTE, STICK_OUT, radius, radius, 0xdfe4ea], [STICK_OUT, STICK_OUT + 4, nut - 4, nut, 0x59646f], [STICK_OUT + 4, STICK_OUT + 18, nut, nut, 0x59646f], [STICK_OUT + 18, STICK_OUT + 56, nut + 5, nut + 5, 0xc3cad2]]) {
    const clear = low >= STICK_OUT + 4 ? {transparent: true, opacity: low > STICK_OUT + 4 ? 0.22 : 0.5, depthWrite: false} : {};
    const part = new THREE.Mesh(new THREE.CylinderGeometry(top, bottom, high - low, 48), metal(color, 0.28, clear));
    part.position.y = (low + high) / 2;
    part.castShadow = !clear.transparent;
    part.renderOrder = clear.transparent ? 4 : 0;
    tool.add(part);
  }
  tool.children[0].castShadow = true;
  return tool;
}

/** 점을 잇는 굵은 선. 시편 속에 있는 경로도 비쳐 보입니다. */
function tubes(pairs, radius, color, opacity) {
  const mesh = new THREE.InstancedMesh(new THREE.CylinderGeometry(1, 1, 1, 8), new THREE.MeshBasicMaterial({color, transparent: true, opacity, depthTest: false}), pairs.length);
  const up = new THREE.Vector3(0, 1, 0), where = new THREE.Matrix4();
  pairs.forEach(([from, to], k) => {
    const way = to.clone().sub(from), length = way.length();
    mesh.setMatrixAt(k, where.compose(from.clone().add(to).multiplyScalar(0.5), new THREE.Quaternion().setFromUnitVectors(up, way.normalize()), new THREE.Vector3(radius, length, radius)));
  });
  mesh.renderOrder = 2;
  return mesh;
}

/** 로봇팔이 닿지 않는 곳을 빗금으로 덮습니다. outline은 Y마다 [Y, 닿기 시작하는 X, 끝나는 X]입니다. */
function outOfReach(outline, {length_mm: length, width_mm: width}) {
  const lines = Array.from({length: 21}, (_, k) => outline.find(row => Math.abs(row[0] - width * k / 20) < 0.1) || [width * k / 20, length, length]);
  const points = [], spots = [], faces = [];
  for (const edge of [row => [0, row[1]], row => [row[2], length]]) {
    const first = points.length / 3;
    lines.forEach((row, k) => {
      for (const x of edge(row)) { points.push(row[0], 0.08, x); spots.push((row[0] + x) / 7, (row[0] - x) / 7); }
      if (k) { const n = first + k * 2; faces.push(n - 2, n - 1, n, n, n - 1, n + 1); }
    });
  }
  const canvas = document.createElement("canvas"), pen = canvas.getContext("2d");
  canvas.width = canvas.height = 32;
  pen.fillStyle = "rgba(206,70,58,.13)"; pen.fillRect(0, 0, 32, 32);
  pen.fillStyle = "rgba(206,70,58,.3)"; pen.fillRect(0, 0, 6, 32);
  const map = new THREE.CanvasTexture(canvas);
  map.wrapS = map.wrapT = THREE.RepeatWrapping;
  map.colorSpace = THREE.SRGBColorSpace;
  const shape = new THREE.BufferGeometry().setAttribute("position", new THREE.Float32BufferAttribute(points, 3)).setAttribute("uv", new THREE.Float32BufferAttribute(spots, 2)).setIndex(faces);
  const group = new THREE.Group(), reach = lines[10][2];
  group.add(new THREE.Mesh(shape, new THREE.MeshBasicMaterial({map, transparent: true, depthWrite: false, side: THREE.DoubleSide})));
  if (length - reach > 25) {
    const note = words("도달 불가", 8, {color: "#8c2f26", flat: true});
    note.position.copy(at((reach + length) / 2, width / 2, 0.2));
    group.add(note);
  }
  return group;
}

/** 치수선과 숫자 */
function dimension(from, to, text) {
  const group = new THREE.Group(), label = words(text, 6.4, {back: "#ffffff", color: "#16324f"});
  label.position.copy(from.clone().add(to).multiplyScalar(0.5)).y += 1;
  group.add(tubes([[from, to]], 0.28, 0x16324f, 0.95), label);
  return group;
}

export class MillingScene {
  constructor(host, onTime) {
    this.host = host;
    this.onTime = onTime;
    this.renderer = new THREE.WebGLRenderer({antialias: true, alpha: true});
    this.renderer.setPixelRatio(Math.min(devicePixelRatio, 2));
    this.renderer.toneMapping = THREE.ACESFilmicToneMapping;
    this.renderer.shadowMap.enabled = true;
    this.renderer.shadowMap.type = THREE.PCFSoftShadowMap;
    host.append(this.renderer.domElement);
    this.scene = new THREE.Scene();
    this.scene.environment = new THREE.PMREMGenerator(this.renderer).fromScene(new RoomEnvironment(), 0.03).texture;
    this.scene.environmentIntensity = 0.75;
    this.camera = new THREE.PerspectiveCamera(24, 1, 10, 3000);
    this.controls = new OrbitControls(this.camera, this.renderer.domElement);
    Object.assign(this.controls, {enableDamping: true, maxPolarAngle: Math.PI * 0.49, minDistance: 80, maxDistance: 1100});
    const sun = new THREE.DirectionalLight(0xffffff, 2.2);
    sun.position.set(-70, 210, 120);
    sun.target.position.set(50, 0, 60);
    sun.castShadow = true;
    sun.shadow.mapSize.set(2048, 2048);
    Object.assign(sun.shadow.camera, {left: -170, right: 170, top: 170, bottom: -170, near: 20, far: 520});
    sun.shadow.bias = -0.0006;
    this.scene.add(sun, sun.target);
    this.duration = this.time = 0;
    this.rate = 1;
    this.playing = false;
    this.layers = {};
    this.side = "기본";
    new ResizeObserver(() => this.fit()).observe(host);
    let before = performance.now();
    this.renderer.setAnimationLoop(now => {
      const passed = Math.min(0.1, (now - before) / 1000);
      before = now;
      if (this.playing) {
        this.seek(this.time + passed * this.rate);
        this.tool.rotation.y -= passed * 14;
        if (this.time >= this.duration) this.playing = false;
      }
      this.controls.update();
      this.renderer.render(this.scene, this.camera);
    });
  }

  fit() {
    const {clientWidth: width, clientHeight: height} = this.host;
    if (!width || !height) return;
    this.renderer.setSize(width, height);
    this.camera.aspect = width / height;
    this.camera.updateProjectionMatrix();
    if (this.size) this.look(this.side);
  }

  /** plan이 없으면 시편만 놓습니다. */
  show(specimen, plan) {
    if (this.stage) {
      this.scene.remove(this.stage);
      this.stage.traverse(part => { part.geometry?.dispose(); for (const item of [part.material].flat()) { item?.map?.dispose(); item?.dispose(); } });
    }
    const {length_mm: length, width_mm: width, thickness_mm: thickness} = specimen, floor = -thickness - 24;
    const stage = this.stage = new THREE.Group(), dark = metal(0x4a545f, 0.55), slate = metal(0x2c353e, 0.6);
    this.size = {length, width};
    this.plate = new Plate(specimen);
    stage.add(this.plate, box([width + 170, 16, length + 150], [width / 2, floor - 8, length / 2], slate));
    for (const x of [0.2, 0.8]) stage.add(box([width + 6, 24, 20], [width / 2, -thickness - 12, length * x], dark));
    for (let k = -2; k <= 2; k++) stage.add(box([5, 0.4, length + 150], [width / 2 + k * 46, floor + 0.1, length / 2], metal(0x151b21, 0.9)));
    for (const [text, x] of [["뒤", -52], ["앞", length + 16]]) {
      const note = words(text, 11, {color: "#dfe8ef", flat: true});
      note.position.copy(at(x, width / 2, floor + 0.6));
      stage.add(note);
    }
    const origin = new THREE.Mesh(new THREE.SphereGeometry(1.7, 24, 16), new THREE.MeshBasicMaterial({color: 0xffa51f, depthTest: false}));
    origin.renderOrder = 5;
    stage.add(origin);
    for (const [name, way, color] of [["X", at(1, 0), 0xe0523f], ["Y", at(0, 1), 0x3fa653], ["Z", at(0, 0, 1), 0x3a7fe0]]) {
      const arrow = tubes([[new THREE.Vector3(), way.clone().multiplyScalar(17)]], 0.6, color, 1), letter = words(name, 7.5, {color: "#ffffff", back: `#${color.toString(16).padStart(6, "0")}`});
      letter.position.copy(way.multiplyScalar(21));
      stage.add(arrow, letter);
    }
    this.layers = {};
    if (plan?.outline?.length) stage.add(this.layers.reach = outOfReach(plan.outline, specimen));
    const points = plan?.gcode ? readMoves(plan.gcode) : [], input = plan?.input;
    this.radius = (input?.tool_diameter_mm || 6) / 2;
    this.tool = endMill(this.radius * 2);
    stage.add(this.tool);

    // 점마다 도착하는 시각(초)과, 깎는 길을 짧게 끊은 목록 [시작, 끝, 깊이, 도착 시각]
    this.legs = [];
    this.bites = [];
    let clock = 0;
    for (let k = 1; k < points.length; k++) {
      const [ax, ay, az] = points[k - 1], [bx, by, bz, feed] = points[k], far = Math.hypot(bx - ax, by - ay, bz - az), takes = far / feed * 60;
      const spot = share => [ax + (bx - ax) * share, ay + (by - ay) * share];
      if (Math.min(az, bz) < 0) for (let n = Math.max(1, Math.ceil(far)), i = 1; i <= n; i++) this.bites.push([spot((i - 1) / n), spot(i / n), az + (bz - az) * i / n, clock + takes * i / n]);
      this.legs.push({from: at(ax, ay, az), to: at(bx, by, bz), start: clock, takes, cuts: Math.min(az, bz) < 0});
      clock += takes;
    }
    this.duration = clock;
    if (this.legs.length) {
      const path = this.layers.path = new THREE.Group();
      path.add(tubes(this.legs.filter(leg => !leg.cuts).map(leg => [leg.from, leg.to]), 0.24, 0x8fd0ff, 0.65), tubes(this.legs.filter(leg => leg.cuts).map(leg => [leg.from, leg.to]), 0.34, 0xff7a2f, 0.75));
      // 길이는 앞쪽(오른쪽) 마지막 슬롯 옆에, 간격은 처음 두 슬롯의 끝에 적습니다.
      const sizes = this.layers.sizes = new THREE.Group(), [x0, y0] = plan.slots[0], [fx, fy, tx, ty] = plan.slots.at(-1), end = this.radius, off = input.slot_width_mm / 2 + 5;
      const length = `${input.length_mm} mm`, pitch = `${input.pitch_mm} mm`, [, second] = plan.slots;
      if (input.direction === "y") {
        sizes.add(dimension(at(tx + off, fy - end, 1), at(tx + off, ty + end, 1), length));
        if (second) sizes.add(dimension(at(x0, y0 - end - 5, 1), at(second[0], y0 - end - 5, 1), pitch));
      } else {
        sizes.add(dimension(at(fx - end, ty + off, 1), at(tx + end, ty + off, 1), length));
        if (second) sizes.add(dimension(at(tx + end + 5, y0, 1), at(tx + end + 5, second[1], 1), pitch));
      }
      stage.add(path, sizes);
    }
    this.scene.add(stage);
    this.next = 0;
    this.rate = Math.max(1, Math.round(this.duration / 16));
    this.look(this.side);
    this.seek(0);
    this.playing = this.duration > 0;
  }

  /** 가공을 시작한 지 seconds초 뒤의 모습으로 바꿉니다. */
  seek(seconds) {
    this.time = Math.min(Math.max(0, seconds), this.duration);
    if (this.next && this.bites[this.next - 1][3] > this.time) { this.plate.heal(); this.next = 0; }
    while (this.next < this.bites.length && this.bites[this.next][3] <= this.time) this.plate.cut(...this.bites[this.next++].slice(0, 3), this.radius);
    const leg = this.legs.find(item => this.time <= item.start + item.takes) || this.legs.at(-1);
    if (leg) this.tool.position.lerpVectors(leg.from, leg.to, leg.takes ? Math.min(1, (this.time - leg.start) / leg.takes) : 1);
    else this.tool.position.copy(at(0, 0, 0));
    this.onTime(this);
  }

  /** Supervisor에게 보여 줄 그림 두 장. 다 깎은 뒤의 모습을 위에서와 비스듬히 찍고, 보던 화면으로 되돌립니다. */
  photos() {
    const {time, side, layers, camera, controls, renderer, scene, tool} = this, eye = camera.position.clone(), aim = controls.target.clone(), ratio = renderer.getPixelRatio();
    const shown = Object.entries(layers).map(([name, layer]) => [name, layer.visible]);
    this.seek(this.duration);
    for (const [name] of shown) this.toggle(name, name !== "path");
    tool.visible = false;
    scene.background = new THREE.Color(0x33414d);
    renderer.setPixelRatio(1);
    renderer.setSize(960, 800, false);
    camera.aspect = 1.2;
    camera.updateProjectionMatrix();
    const shots = ["위", "기본"].map(name => {
      this.look(name);
      controls.update();
      renderer.render(scene, camera);
      return renderer.domElement.toDataURL("image/jpeg", 0.85);
    });
    scene.background = null;
    tool.visible = true;
    for (const [name, visible] of shown) this.toggle(name, visible);
    renderer.setPixelRatio(ratio);
    this.fit();
    this.side = side;
    controls.target.copy(aim);
    camera.position.copy(eye);
    this.seek(time);
    renderer.render(scene, camera);
    return shots;
  }

  toggle(name, on) { if (this.layers[name]) this.layers[name].visible = on; }

  /** 시편이 화면에 꽉 차게 봅니다. */
  look(name) {
    this.side = name;
    const {length, width} = this.size, middle = at(length * 0.62, width / 2, 0), tall = this.camera.fov / 360 * Math.PI;
    const far = Math.hypot(length, width) / 2 / Math.sin(Math.min(tall, Math.atan(Math.tan(tall) * this.camera.aspect)));
    const way = {"기본": new THREE.Vector3(0.2, 0.72, 0.66), "위": new THREE.Vector3(0, 1, 0.001), "옆": new THREE.Vector3(0.92, 0.3, 0.25)}[name];
    this.controls.target.copy(middle);
    this.camera.position.copy(middle).add(way.normalize().multiplyScalar(far * 1.02));
  }
}
