import * as THREE from 'three'
import type { NormalizedLandmark, Landmark } from '@mediapipe/tasks-vision'
import type { Jewel } from '../three/jewel'

/**
 * Converts landmarks into a pose for the jewel root, in "stage pixels":
 * an orthographic camera spans the frame so 1 world unit == 1 source pixel,
 * x right, y up, z towards the camera.
 */
export interface Pose {
  position: THREE.Vector3
  quaternion: THREE.Quaternion
  /** model units -> pixels */
  scale: number
  visible: boolean
}

const v = () => new THREE.Vector3()

export function toStage(l: NormalizedLandmark, W: number, H: number) {
  return new THREE.Vector3(l.x * W - W / 2, H / 2 - l.y * H, -l.z * W)
}

function basis(x: THREE.Vector3, y: THREE.Vector3, z: THREE.Vector3) {
  return new THREE.Matrix4().makeBasis(x, y, z)
}

/** Rotation taking model frame (a,u,a×u) onto target frame (A,U,A×U). */
function alignFrames(a: THREE.Vector3, u: THREE.Vector3, A: THREE.Vector3, U: THREE.Vector3) {
  const M = basis(a, u, v().crossVectors(a, u))
  const T = basis(A, U, v().crossVectors(A, U))
  return new THREE.Quaternion().setFromRotationMatrix(T.multiply(M.transpose()))
}

// ------------------------------------------------------------------ rings

/** Ring finger: MCP = 13, PIP = 14. Palm: wrist 0, index MCP 5, pinky MCP 17. */
export function ringPose(
  jewel: Jewel,
  lm: NormalizedLandmark[],
  world: Landmark[],
  handedness: string,
  W: number,
  H: number,
  trueSizeM: number,
): Pose {
  const P = (i: number) => toStage(lm[i], W, H)
  const Wd = (i: number) => new THREE.Vector3(world[i].x, world[i].y, world[i].z)
  const mcp = P(13)
  const pip = P(14)
  const position = mcp.clone().lerp(pip, 0.36)
  const finger = pip.clone().sub(mcp).normalize()

  // Back-of-hand normal. MediaPipe labels handedness as if the image were mirrored,
  // so for a raw (un-mirrored) frame "Left" means the subject's right hand.
  const n = v().crossVectors(P(5).sub(P(0)), P(17).sub(P(0))).normalize()
  if (handedness === 'Right') n.negate()
  const up = n.addScaledVector(finger, -n.dot(finger)).normalize()

  // Pixels per metre from the metric world landmarks across the knuckles.
  const pxPerM = P(5).distanceTo(P(17)) / Math.max(Wd(5).distanceTo(Wd(17)), 1e-4)
  const r = jewel.ring!
  const scale = (trueSizeM * pxPerM) / r.innerDiameter
  return { position, quaternion: alignFrames(r.axis, r.up, finger, up), scale, visible: true }
}

// ------------------------------------------------------------------ earrings

/**
 * Face mesh has no ear landmarks, so the lobe is extrapolated from the jaw/cheek contour
 * (234 / 454, next to the tragus) in head space, using an average adult geometry.
 */
const FACE_WIDTH_M = 0.142 // distance 234 ↔ 454
const LOBE_DOWN_M = 0.03
const LOBE_BACK_M = 0.012
const LOBE_OUT_M = 0.002

export interface EarPose extends Pose {
  side: 'left' | 'right'
}

export function earringPoses(jewel: Jewel, lm: NormalizedLandmark[], W: number, H: number, trueSizeM: number): EarPose[] {
  const P = (i: number) => toStage(lm[i], W, H)
  const e1 = P(234)
  const e2 = P(454)
  const lateral = e2.clone().sub(e1) // towards 454 side
  const pxPerM = lateral.length() / FACE_WIDTH_M
  lateral.normalize()
  const headUp = P(10).sub(P(152)).normalize()
  const forward = v().crossVectors(lateral, headUp).normalize()
  const mid = e1.clone().add(e2).multiplyScalar(0.5)
  if (forward.dot(P(1).sub(mid)) < 0) forward.negate()
  // re-orthogonalise up
  headUp.copy(v().crossVectors(forward, lateral)).normalize()
  if (headUp.dot(P(10).sub(P(152))) < 0) headUp.negate()

  const e = jewel.earring!
  const scale = ((trueSizeM / e.drop) * pxPerM)
  const screenUp = new THREE.Vector3(0, 1, 0)
  const cam = new THREE.Vector3(0, 0, 1)

  const out: EarPose[] = []
  for (const [side, anchor, outward] of [
    ['right', e1, lateral.clone().negate()],
    ['left', e2, lateral.clone()],
  ] as const) {
    const lobe = anchor
      .clone()
      .addScaledVector(headUp, -LOBE_DOWN_M * pxPerM)
      .addScaledVector(forward, -LOBE_BACK_M * pxPerM)
      .addScaledVector(outward, LOBE_OUT_M * pxPerM)
    // Earrings hang with gravity: mostly screen-up, a little head roll.
    const up = screenUp.clone().multiplyScalar(0.75).addScaledVector(headUp, 0.25).normalize()
    // Face outward from the head, biased towards the camera so the piece reads well.
    const f = outward.clone().multiplyScalar(0.4).addScaledVector(cam, 0.6)
    f.addScaledVector(up, -f.dot(up)).normalize()
    const x = v().crossVectors(up, f).normalize()
    const q = new THREE.Quaternion().setFromRotationMatrix(basis(x, up, f))
    // Hide the ear turned away from the camera.
    const visible = outward.z > -0.35
    out.push({ side, position: lobe, quaternion: q, scale, visible })
  }
  return out
}

// ------------------------------------------------------------------ smoothing

export class PoseSmoother {
  private p: Pose | null = null
  private alpha: number
  constructor(alpha = 0.45) {
    this.alpha = alpha
  }
  push(next: Pose): Pose {
    if (!this.p || !this.p.visible || !next.visible) {
      this.p = { ...next, position: next.position.clone(), quaternion: next.quaternion.clone() }
      return this.p
    }
    const a = this.alpha
    this.p.position.lerp(next.position, a)
    this.p.quaternion.slerp(next.quaternion, a)
    this.p.scale += (next.scale - this.p.scale) * a
    this.p.visible = next.visible
    return this.p
  }
  reset() {
    this.p = null
  }
}
