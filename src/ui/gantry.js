// UNIST GantryRobotArm.unity의 관절 중심과 연결 순서를 보존한 모델.
// GLB는 m, 대시보드는 mm입니다. 화면 좌표 (오른쪽, 위, 앞) = G-code (Y, Z, X).
import { GLTFLoader } from "./vendor/loaders/GLTFLoader.js";

const MM = 1000;
const HOME = {x: 768.9, y: -1, z: -502.247}; // skku/reach.py의 HOME + 밀링 공구 보정

export async function loadGantry() {
  // v=2는 테이블을 나누기 전의 모델을 받아 둔 브라우저도 새 모델을 받게 합니다.
  const url = new URL("./models/unist-gantry.glb?v=2", import.meta.url);
  const {scene} = await new GLTFLoader().loadAsync(url.href);
  return new Gantry(scene);
}

class Gantry {
  constructor(model) {
    this.model = model;
    model.scale.setScalar(MM);
    for (const name of ["Frame", "Table", "Arm", "Fixture", "JawL", "JawR", "A1", "A2", "A3", "A4", "A5", "ABack1", "ABack2", "Collet"]) {
      const part = model.getObjectByName(name);
      if (!part) throw new Error("UNIST CAD 부품 누락 " + name);
      this[name] = part;
    }
    model.traverse(part => {
      if (part.isMesh) part.receiveShadow = part.castShadow = true;
    });
    // GLB에서 각 링크 길이와 손목에서 공구 끝까지의 변위를 직접 읽습니다.
    this.shoulder = this.A1.position.clone().multiplyScalar(MM);
    this.upper = -this.A2.position.y * MM;
    this.elbow = this.A3.position.z * MM;
    this.fore = (this.A4.position.z + this.A5.position.z) * MM;
    this.tip = this.Collet.position.clone().multiplyScalar(MM);
  }

  mount(specimen) {
    const {length_mm, width_mm, thickness_mm, x_mm = HOME.x, y_mm = HOME.y, z_mm = HOME.z} = specimen;
    const home = this.Arm.position.set(HOME.y - y_mm, HOME.z - z_mm, HOME.x - x_mm).divideScalar(MM);
    // 시편 밑면 → 그립 받침(116) → Kistler(60) → 테이블. 바이스 기본 벌림은 100 mm.
    const fixtureY = -thickness_mm - 116;
    this.Fixture.position.set(width_mm / 2, fixtureY, length_mm / 2).divideScalar(MM);
    this.JawR.position.x = (width_mm - 100) / (2 * MM);
    this.JawL.position.x = -this.JawR.position.x;
    this.Frame.position.set(home.x, (fixtureY - 60 + 291.75) / MM, home.z);
    this.Table.position.copy(this.Frame.position);
    this.home = home.clone();
  }

  // UNIST에서 실제로 깎은 방식대로 앞뒤(X)와 높이(Z)는 갠트리가, 좌우(Y)만 로봇팔이 움직입니다.
  // 실제 장비는 X에서 테이블, 바이스, 시편이 한 묶음으로 움직입니다(UNIST 장면의 GantrySys_x). 여기 자리는 모두 시편을 기준으로
  // 적으므로 틀과 팔이 반대로 갑니다. 화면에서 틀을 세워 두고 묶음을 움직이는 일은 scene.js의 place가 합니다.
  // 손목 중심의 수평 변위가 팔 각도에 따라 달라져 수렴할 때까지 다시 계산합니다.
  move(target) {
    const {shoulder, upper, elbow, fore, tip, Arm, home} = this;
    this.Frame.position.z = home.z + target.z / MM;
    Arm.position.set(home.x, home.y + target.y / MM, home.z + target.z / MM);
    const x = target.x - Arm.position.x * MM - shoulder.x;
    const y = target.y - Arm.position.y * MM - shoulder.y - tip.y;
    const z = target.z - Arm.position.z * MM - shoulder.z;
    let b = 0, c = 0;
    for (let i = 0; i < 40; i++) {
      const front = Math.cos(c) * Math.cos(b), right = Math.sin(c);
      const flat = Math.hypot(front, right);
      const wristX = (tip.z * right + tip.x * front) / flat;
      const wristZ = (tip.z * front - tip.x * right) / flat;
      const yaw = Math.asin((x - wristX) / fore);
      const reach = elbow + fore * Math.cos(yaw);
      const a = Math.asin((reach * Math.cos(b) + wristZ - z) / upper);
      const pitch = Math.asin((y + upper * Math.cos(a)) / reach);
      if (!Number.isFinite(pitch)) return false;
      const change = Math.abs(pitch - b) + Math.abs(yaw - c);
      b = pitch;
      c = yaw;
      if (change > 1e-9) continue;

      // Unity의 축을 Three.js로 변환한 영점 기준 상대 회전. 뒤쪽 평행 링크도 함께 구동합니다.
      this.A1.rotation.x = a;
      this.A2.rotation.x = -a - b;
      this.A3.rotation.y = c;
      this.A4.rotation.z = Math.atan2(Math.sin(c) * Math.sin(b), Math.cos(b));
      this.A5.rotation.x = Math.asin(Math.cos(c) * Math.sin(b));
      this.ABack1.rotation.x = -b;
      this.ABack2.rotation.x = a + b;
      return true;
    }
    return false;
  }
}
