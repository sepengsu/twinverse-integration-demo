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
  constructor({length_mm: length, width_mm: width, thickness_mm: thickness, holes = []}) {
    super();
    Object.assign(this, {holes, thickness});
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
    const top = new THREE.Mesh(shape, metal(0xe3e9ed, 0.4, {vertexColors: true, flatShading: true, metalness: .77}));
    top.receiveShadow = true;
    const side = metal(0xaab2ba, 0.4), open = new THREE.MeshBasicMaterial({visible: false});
    this.add(top, box([width, thickness, length], [width / 2, -thickness / 2, length / 2], [side, side, open, side, side, side]));
    this.heal();
  }
  heal() {
    // 결 방향으로 아주 옅고 가는 줄을 넣어 금속판처럼 보이게 합니다.
    const grain = Array.from({length: this.columns}, () => 0.43 + 0.065 * Math.random());
    for (let k = 0; k < this.place.count; k++) {
      const x = Math.floor(k / this.columns) * this.stepX, y = k % this.columns * this.stepY;
      const hole = this.holes.some(([hx, hy, size]) => (x - hx) ** 2 + (y - hy) ** 2 < size * size / 4);
      const shade = hole ? 0.05 : grain[k % this.columns];
      this.place.setY(k, hole ? -this.thickness : 0);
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
        tint.setXYZ(k, 0.26, 0.32, 0.36);
      }
    }
    place.needsUpdate = tint.needsUpdate = true;
  }
}

/** 2날 평엔드밀. 원점은 날 끝이고 자루는 CAD의 ER20 안까지 이어집니다. */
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
  const tool = new THREE.Group();
  const shank = new THREE.Mesh(new THREE.CylinderGeometry(radius, radius, STICK_OUT + 10 - FLUTE, 48), metal(0x728398, 0.25));
  shank.position.y = (FLUTE + STICK_OUT + 10) / 2;
  tool.add(new THREE.Mesh(shape, metal(0xe3a446, 0.28, {metalness: .75})), shank);
  for (const part of tool.children) part.castShadow = true;
  return tool;
}

/** 점을 잇는 굵은 선. 시편 속에 있는 경로도 비쳐 보입니다. */
function tubes(pairs, radius, color, opacity) {
  const mesh = new THREE.InstancedMesh(new THREE.CylinderGeometry(1, 1, 1, 8), new THREE.MeshBasicMaterial({color, transparent: true, opacity, depthTest: false, toneMapped: false}), pairs.length);
  const up = new THREE.Vector3(0, 1, 0), where = new THREE.Matrix4();
  pairs.forEach(([from, to], k) => {
    const way = to.clone().sub(from), length = way.length();
    mesh.setMatrixAt(k, where.compose(from.clone().add(to).multiplyScalar(0.5), new THREE.Quaternion().setFromUnitVectors(up, way.normalize()), new THREE.Vector3(radius, length, radius)));
  });
  mesh.renderOrder = 2;
  return mesh;
}

/** 갠트리가 가 본 적 없는 곳을 빗금으로 덮습니다. outline은 Y마다 [Y, 닿기 시작하는 X, 끝나는 X]입니다. */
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
    const note = words("이동 범위 확인 전", 7, {color: "#8c2f26", flat: true});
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

/** 금속 공구의 원통형 표면에 밝은 면과 어두운 면이 번갈아 비치도록 조명을 배치합니다. */
function studio(renderer) {
  const room = new RoomEnvironment(), pmrem = new THREE.PMREMGenerator(renderer);
  room.position.y = -8;
  for (let k = 0; k < 14; k++) {
    const angle = k * Math.PI / 7 + Math.sin(k * 1.7) * .09;
    const light = k % 2 === 0;
    const surface = new THREE.MeshBasicMaterial({color: light ? 0xeef8ff : 0x091322});
    if (light) surface.color.multiplyScalar(3);
    const panel = box([light ? .35 + (k % 5) * .18 : 1.6, 6, .1],
      [Math.sin(angle) * 4, 5, Math.cos(angle) * 4], surface);
    panel.rotation.y = angle;
    room.add(panel);
  }
  const texture = pmrem.fromScene(room, .025).texture;
  room.dispose();
  pmrem.dispose();
  return texture;
}

export class MillingScene {
  constructor(host, onTime, gantry, detail) {
    this.host = host;
    this.onTime = onTime;
    this.renderer = new THREE.WebGLRenderer({antialias: true, alpha: true});
    this.renderer.setPixelRatio(Math.min(devicePixelRatio, 2));
    this.renderer.toneMapping = THREE.ACESFilmicToneMapping;
    this.renderer.shadowMap.enabled = true;
    this.renderer.shadowMap.type = THREE.PCFSoftShadowMap;
    host.append(this.renderer.domElement);
    this.scene = new THREE.Scene();
    this.scene.environment = studio(this.renderer);
    this.scene.environmentIntensity = .68;
    this.gantry = gantry;
    this.detail = detail;
    this.detailCamera = new THREE.PerspectiveCamera(24, 1.55, 3, 3000);
    this.root = new THREE.Group();  // 시편을 기준으로 놓은 모든 것. place가 통째로 앞뒤로 옮깁니다.
    this.root.add(this.detailCamera);
    this.scene.add(this.root);
    if (gantry) {
      // 바닥은 장비 틀에 붙어 있습니다. 모델 안이라 단위가 m입니다.
      const floor = new THREE.Mesh(new THREE.PlaneGeometry(16, 16), new THREE.ShadowMaterial({opacity: .16}));
      floor.rotation.x = -Math.PI / 2;
      floor.position.y = -.774;
      floor.receiveShadow = true;
      const grid = new THREE.GridHelper(16, 160, 0x698ba3, 0x698ba3);
      grid.material.transparent = true;
      grid.material.opacity = .065;
      grid.position.y = floor.position.y + .001;
      gantry.Frame.add(floor, grid);
      this.root.add(gantry.model);
    }
    this.camera = new THREE.PerspectiveCamera(24, 1, 3, 20000);
    this.controls = new OrbitControls(this.camera, this.renderer.domElement);
    Object.assign(this.controls, {enableDamping: true, maxPolarAngle: Math.PI * 0.49, minDistance: 80, maxDistance: 13000});
    const sun = this.sun = new THREE.DirectionalLight(0xffffff, 2.2);
    sun.position.set(-1280, 2280, 940);
    sun.target.position.set(50, 0, 60);
    sun.castShadow = true;
    sun.shadow.mapSize.set(2048, 2048);
    Object.assign(sun.shadow.camera, {near: 400, far: 5300});
    sun.shadow.bias = -0.00012;
    sun.shadow.normalBias = .32;
    const fill = new THREE.HemisphereLight(0xe2f1ff, 0x778da0, .55);
    const rim = new THREE.DirectionalLight(0xe6f2ff, 1.7);
    rim.position.set(100, 50, -120);
    this.scene.add(sun, sun.target, fill, rim);
    this.duration = this.time = 0;
    this.rate = 1;
    this.playing = false;
    this.layers = {};
    this.side = gantry ? "로봇" : "기본";
    this.dirty = true;
    this.controls.addEventListener("change", () => { this.dirty = true; });
    new ResizeObserver(() => this.fit()).observe(host);
    let before = performance.now();
    this.renderer.setAnimationLoop(now => {
      const passed = Math.min(0.1, (now - before) / 1000);
      before = now;
      if (!this.host.clientWidth || document.hidden) return;
      if (this.playing) {
        this.seek(this.time + passed * this.rate);
        this.tool.rotation.y -= passed * 14;
        if (this.time >= this.duration) { this.playing = false; this.onTime(this); }
      }
      this.controls.update();
      if (!this.dirty) return;
      this.dirty = false;
      if (this.tool) {
        // 수직으로 내려다볼 때는 스핀들과 팔이 홈을 가리지 않게 합니다.
        this.tool.visible = this.controls.getPolarAngle() > 0.18 || this.side === "전체" || this.side === "로봇";
        if (gantry) {
          gantry.Arm.visible = this.tool.visible && this.hasPose;
          gantry.Collet.rotation.y = this.tool.rotation.y;
        }
      }
      this.renderer.render(this.scene, this.camera);
      if (this.detail?.offsetWidth) this.drawDetail();
    });
  }

  /** 같은 시편과 공구를 두 번째 카메라로 크게 봅니다. 별도 재생 시계나 절삭 데이터는 없습니다. */
  frameDetail() {
    const bounds = new THREE.Box3();
    for (const leg of this.legs) if (leg.cuts) {
      bounds.expandByPoint(leg.from);
      bounds.expandByPoint(leg.to);
    }
    const aim = bounds.getCenter(new THREE.Vector3()), size = bounds.getSize(new THREE.Vector3());
    const span = Math.max(74, size.x * .74 + size.z * .38 + 25, size.z * .76 + size.x * .18 + 28);
    aim.y += 8;
    const distance = span / (2 * Math.tan(THREE.MathUtils.degToRad(this.detailCamera.fov / 2)));
    this.detailCamera.position.copy(aim).addScaledVector(new THREE.Vector3(-.28, .8, 1).normalize(), distance);
    this.detailCamera.lookAt(aim);
  }

  drawDetail() {
    const {renderer, detail, host} = this;
    const {offsetLeft: x, offsetTop: top, offsetWidth: w, offsetHeight: h} = detail;
    const y = host.clientHeight - top - h;
    renderer.setViewport(x, y, w, h);
    renderer.setScissor(x, y, w, h);
    renderer.setScissorTest(true);
    renderer.shadowMap.autoUpdate = false;
    try {
      renderer.render(this.scene, this.detailCamera);
    } finally {
      renderer.shadowMap.autoUpdate = true;
      renderer.setScissorTest(false);
      renderer.setViewport(0, 0, host.clientWidth, host.clientHeight);
    }
  }

  fit() {
    const {clientWidth: width, clientHeight: height} = this.host;
    if (!width || !height) return;
    this.dirty = true;
    this.renderer.setSize(width, height);
    this.camera.aspect = width / height;
    this.camera.updateProjectionMatrix();
    if (this.size) this.look(this.side);
  }

  /** 가공 조건이 바뀌어도 장비는 재사용하고 시편과 경로만 교체합니다. */
  show(specimen, plan) {
    this.root.position.z = 0;
    if (this.stage) {
      this.root.remove(this.stage);
      this.stage.traverse(part => { part.geometry?.dispose(); for (const item of [part.material].flat()) { item?.map?.dispose(); item?.dispose(); } });
    }
    const {length_mm: length, width_mm: width} = specimen;
    const stage = this.stage = new THREE.Group();
    this.size = {length, width};
    this.plate = new Plate(specimen);
    stage.add(this.plate);

    this.gantry?.mount(specimen);
    const axes = new THREE.Group();
    stage.add(axes);
    const origin = new THREE.Mesh(new THREE.SphereGeometry(1.7, 24, 16), new THREE.MeshBasicMaterial({color: 0xffa51f, depthTest: false}));
    origin.renderOrder = 5;
    axes.add(origin);
    for (const [name, way, color] of [["X", at(1, 0), 0xe0523f], ["Y", at(0, 1), 0x3fa653], ["Z", at(0, 0, 1), 0x3a7fe0]]) {
      const arrow = tubes([[new THREE.Vector3(), way.clone().multiplyScalar(17)]], 0.6, color, 1), letter = words(name, 7.5, {color: "#ffffff", back: `#${color.toString(16).padStart(6, "0")}`});
      letter.position.copy(way.multiplyScalar(21));
      axes.add(arrow, letter);
    }
    // 축 표시는 주 카메라에만 보이고 작은 가공 확대창에서는 숨깁니다.
    axes.traverse(part => part.layers.set(1));
    this.camera.layers.enable(1);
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
      this.frameDetail();
      const path = this.layers.path = new THREE.Group();
      path.add(tubes(this.legs.filter(leg => !leg.cuts).map(leg => [leg.from, leg.to]), 0.15, 0x59abbf, 0.24), tubes(this.legs.filter(leg => leg.cuts).map(leg => [leg.from, leg.to]), 0.40, 0x00d9c3, 0.99));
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
    this.root.add(stage);
    this.next = 0;
    this.rate = Math.max(1, Math.round(this.duration / 16));
    this.look(this.side);
    this.playing = this.duration > 0;
    this.seek(0);
  }

  /** 가공을 시작한 지 seconds초 뒤의 모습으로 바꿉니다. */
  seek(seconds) {
    this.dirty = true;
    this.time = Math.min(Math.max(0, seconds), this.duration);
    if (this.next && this.bites[this.next - 1][3] > this.time) { this.plate.heal(); this.next = 0; }
    while (this.next < this.bites.length && this.bites[this.next][3] <= this.time) this.plate.cut(...this.bites[this.next++].slice(0, 3), this.radius);
    const leg = this.legs.find(item => this.time <= item.start + item.takes) || this.legs.at(-1);
    if (leg) this.tool.position.lerpVectors(leg.from, leg.to, leg.takes ? Math.min(1, (this.time - leg.start) / leg.takes) : 1);
    else this.tool.position.copy(at(this.size.length * .20, this.size.width * .5, 12));
    if (this.gantry) this.hasPose = this.gantry.move(this.tool.position);
    this.place();
    this.onTime(this);
  }

  /** 장비를 볼 때는 실제처럼 틀이 서 있고 테이블, 바이스, 시편이 함께 앞뒤로 움직입니다. 시편을 가까이 볼 때는 시편을 화면에 붙들어 둡니다. */
  place() {
    this.root.position.z = this.gantry && (this.side === "전체" || this.side === "로봇") ? -this.tool.position.z : 0;
  }

  /** Supervisor에게 보여 줄 그림 두 장. 다 깎은 뒤의 모습을 위에서와 비스듬히 찍고, 보던 화면으로 되돌립니다. */
  photos() {
    const {time, side, layers, camera, controls, renderer, scene, tool, gantry} = this;
    const eye = camera.position.clone(), aim = controls.target.clone(), ratio = renderer.getPixelRatio();
    const shown = Object.entries(layers).map(([name, layer]) => [name, layer.visible]);
    const toolVisible = tool.visible, background = scene.background;
    try {
      this.seek(this.duration);
      for (const [name] of shown) this.toggle(name, name !== "path");
      tool.visible = false;
      if (gantry) gantry.model.visible = false;
      scene.background = new THREE.Color(0x33414d);
      renderer.setPixelRatio(1);
      renderer.setSize(960, 800, false);
      camera.aspect = 1.2;
      camera.updateProjectionMatrix();
      return ["위", "기본"].map(name => {
        this.look(name, true);
        controls.update();
        renderer.render(scene, camera);
        return renderer.domElement.toDataURL("image/jpeg", 0.85);
      });
    } finally {
      scene.background = background;
      tool.visible = toolVisible;
      if (gantry) gantry.model.visible = true;
      for (const [name, visible] of shown) this.toggle(name, visible);
      renderer.setPixelRatio(ratio);
      this.side = side;
      this.fit();
      controls.target.copy(aim);
      camera.position.copy(eye);
      this.seek(time);
    }
  }

  toggle(name, on) {
    if (this.layers[name]) this.layers[name].visible = on;
    this.dirty = true;
  }

  /** 전체 장비 / 관절과 바이스 / 시편 단위로 카메라와 그림자 범위를 맞춥니다. */
  look(name, whole = false) {
    this.dirty = true;
    this.side = name;
    this.place();
    const full = name === "전체", robot = name === "로봇";
    const playingArea = this.duration > 0 && !whole;
    if (this.detail) this.detail.hidden = !(playingArea && (full || robot));
    const extent = full ? 1660 : robot ? 980 : 200;
    const shadow = this.sun.shadow.camera;
    Object.assign(shadow, {left: -extent, right: extent, top: extent, bottom: -extent});
    shadow.updateProjectionMatrix();
    if (this.gantry && (full || robot)) {
      const aim = full ? new THREE.Vector3(0, playingArea ? -210 : -85, -265) : new THREE.Vector3(0, playingArea ? 165 : 210, -260);
      const direction = full ? new THREE.Vector3(-.75, .58, 1.32) : new THREE.Vector3(-1, .53, .88);
      const span = full ? Math.max(playingArea ? 2590 : 2300, 2590 / this.camera.aspect) : Math.max(playingArea ? 1260 : 1190, 1630 / this.camera.aspect);
      if (playingArea && this.detail?.offsetWidth) {
        const shift = Math.min(260, (span * this.camera.aspect - 1400) * .1);
        aim.addScaledVector(new THREE.Vector3(direction.z, 0, -direction.x).normalize(), -shift);
      }
      const distance = span / (2 * Math.tan(THREE.MathUtils.degToRad(this.camera.fov / 2)));
      this.controls.target.copy(aim);
      this.camera.position.copy(aim).addScaledVector(direction.normalize(), distance);
      return;
    }
    const {length, width} = this.size, close = name === "기본" && !whole;
    const middle = at(length * (close ? .39 : .5), width / 2, close ? 8 : 0);
    const tall = this.camera.fov / 360 * Math.PI;
    const half = Math.hypot(length, width) / 2;
    const frame = Math.min(tall, Math.atan(Math.tan(tall) * this.camera.aspect));
    const far = close ? half / Math.tan(tall) * Math.max(.74, 1.21 / this.camera.aspect)
                      : half / Math.sin(frame) * 1.04;
    const way = {"기본": new THREE.Vector3(-.8, .83, 1), "위": new THREE.Vector3(0, 1, .001), "옆": new THREE.Vector3(.92, .3, .25)}[name];
    this.controls.target.copy(middle);
    this.camera.position.copy(middle).add(way.normalize().multiplyScalar(far));
  }
}
