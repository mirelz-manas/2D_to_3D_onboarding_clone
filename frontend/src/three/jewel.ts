import * as THREE from 'three'
import { GLTFLoader, type GLTF } from 'three/examples/jsm/loaders/GLTFLoader.js'
import { RoomEnvironment } from 'three/examples/jsm/environments/RoomEnvironment.js'

// ---------------------------------------------------------------- loading

const loader = new GLTFLoader()
const cache = new Map<string, Promise<GLTF>>()

export function loadGltf(url: string, onProgress?: (p: number) => void): Promise<GLTF> {
  let p = cache.get(url)
  if (!p) {
    p = loader.loadAsync(url, (e) => {
      if (onProgress && e.total) onProgress(e.loaded / e.total)
    })
    cache.set(url, p)
    p.catch(() => cache.delete(url))
  } else if (onProgress) {
    p.then(() => onProgress(1))
  }
  return p
}

// ---------------------------------------------------------------- analysis

/**
 * The GLBs carry AR helper nodes (prefix `M__`):
 *   M__OcclusionMarker   – a proxy of the finger / earlobe used to hide the far side
 *   M__AttachPlaneMarker – where the piece meets the body (piercing / top of band)
 *   M__ConnectionPivot   – hinge of a dangling part (hoops)
 * They are hidden for display and used to anchor and scale the live try-on.
 */
export interface Jewel {
  /** Container whose origin is the anchor point and which is scaled to metres. */
  root: THREE.Group
  /** Raw scene clone (child of root). */
  model: THREE.Object3D
  occluder: THREE.Mesh | null
  pivot: THREE.Object3D | null
  /** Size of visible geometry in model units. */
  size: THREE.Vector3
  center: THREE.Vector3
  /** Longest visible dimension in model units. */
  maxDim: number
  /** Ring only: hole axis, "up" (towards the setting) and inner diameter in model units. */
  ring?: { axis: THREE.Vector3; up: THREE.Vector3; innerDiameter: number; center: THREE.Vector3 }
  /** Earring only: piercing point (model units) and drop length. */
  earring?: { attach: THREE.Vector3; drop: number }
}

const isMarker = (o: THREE.Object3D) => o.name.startsWith('M__') && o.name !== 'M__ConnectionPivot' && o.name !== 'M__ConnectionPivotParent'

function visibleBox(obj: THREE.Object3D): THREE.Box3 {
  const box = new THREE.Box3()
  obj.updateWorldMatrix(true, true)
  obj.traverse((o) => {
    if ((o as THREE.Mesh).isMesh && !isMarker(o) && !hasMarkerAncestor(o)) {
      const m = o as THREE.Mesh
      m.geometry.computeBoundingBox()
      box.union(m.geometry.boundingBox!.clone().applyMatrix4(m.matrixWorld))
    }
  })
  return box
}

function hasMarkerAncestor(o: THREE.Object3D) {
  for (let p = o.parent; p; p = p.parent) if (isMarker(p)) return true
  return false
}

/** Local principal extents of a mesh's bbox, transformed to the model frame. */
function orientedExtents(mesh: THREE.Mesh) {
  mesh.geometry.computeBoundingBox()
  const bb = mesh.geometry.boundingBox!
  const size = bb.getSize(new THREE.Vector3())
  const center = bb.getCenter(new THREE.Vector3()).applyMatrix4(mesh.matrixWorld)
  const basis = [new THREE.Vector3(), new THREE.Vector3(), new THREE.Vector3()]
  mesh.matrixWorld.extractBasis(basis[0], basis[1], basis[2])
  const axes = basis.map((b, i) => ({ dir: b.clone().normalize(), len: size.getComponent(i) * b.length() }))
  return { center, axes }
}

/**
 * The AR exports carry semantic material names (e.g. `metal_gold_yellow_18kt_gloss`) but no PBR
 * values — the AR runtime substitutes its own shaders. Recreate a plausible look from the name.
 */
const METALS: [RegExp, string][] = [
  [/rose/, '#e7b29a'],
  [/white|platinum|silver|steel/, '#e4e4e2'],
  [/gold/, '#f0c46c'],
]
function enhanceMaterial(mat: THREE.MeshStandardMaterial) {
  if (!mat?.isMeshStandardMaterial || mat.userData.enhanced) return
  mat.userData.enhanced = true
  const name = (mat.name || '').toLowerCase()
  if (name.startsWith('metal')) {
    const tone = METALS.find(([re]) => re.test(name))?.[1] ?? '#f0c46c'
    mat.color.set(tone)
    mat.metalness = 1
    mat.roughness = /matte|satin|brush/.test(name) ? 0.38 : 0.13
    mat.envMapIntensity = 1.25
  } else if (name.includes('texture') || name.includes('gem') || name.includes('stone')) {
    mat.metalness = 0.05
    mat.roughness = 0.06
    mat.envMapIntensity = 1.6
  } else if (name.startsWith('tripo') || (mat.map && mat.metalness === 0 && mat.roughness === 0)) {
    // Image-to-3D bakes: colour only. Read as polished metal with the baked tint.
    mat.metalness = 0.75
    mat.roughness = 0.25
    mat.envMapIntensity = 1.2
  } else {
    mat.envMapIntensity = 1.15
  }
  mat.needsUpdate = true
}

export function buildJewel(gltf: GLTF, category: string): Jewel {
  const model = gltf.scene.clone(true)
  const root = new THREE.Group()
  root.add(model)
  model.updateWorldMatrix(true, true)

  let occluder: THREE.Mesh | null = null
  let attach: THREE.Object3D | null = null
  let pivot: THREE.Object3D | null = null
  model.traverse((o) => {
    if (o.name === 'M__OcclusionMarker' && (o as THREE.Mesh).isMesh) occluder = o as THREE.Mesh
    if (o.name === 'M__AttachPlaneMarker') attach = o
    if (o.name === 'M__ConnectionPivot') pivot = o
    if (isMarker(o)) o.visible = false
    const m = o as THREE.Mesh
    if (m.isMesh) {
      m.castShadow = true
      const mats = Array.isArray(m.material) ? m.material : [m.material]
      for (const mat of mats) enhanceMaterial(mat as THREE.MeshStandardMaterial)
    }
  })

  const box = visibleBox(model)
  const size = box.getSize(new THREE.Vector3())
  const center = box.getCenter(new THREE.Vector3())
  const jewel: Jewel = { root, model, occluder, pivot, size, center, maxDim: Math.max(size.x, size.y, size.z) }

  if (category === 'rings') {
    let axis: THREE.Vector3
    let innerDiameter: number
    let ringCenter = center.clone()
    const attachPos = attach ? (attach as THREE.Object3D).getWorldPosition(new THREE.Vector3()) : null
    if (occluder) {
      // The occluder is a finger proxy (a short cylinder). The attach plane sits on top of the
      // band, so occluder-centre -> attach gives "up". Of the two remaining box axes, the one as
      // long as the up-extent is the other diameter; the last one runs along the finger.
      const { center: oc, axes } = orientedExtents(occluder)
      ringCenter = oc
      const upGuess = attachPos ? attachPos.clone().sub(oc) : center.clone().sub(oc)
      if (upGuess.lengthSq() > 1e-12) {
        upGuess.normalize()
        const byUp = [...axes].sort((a, b) => Math.abs(b.dir.dot(upGuess)) - Math.abs(a.dir.dot(upGuess)))
        const upAxis = byUp[0]
        const [d, f] = byUp.slice(1).sort((a, b) => Math.abs(a.len - upAxis.len) - Math.abs(b.len - upAxis.len))
        axis = f.dir
        innerDiameter = (upAxis.len + d.len) / 2
      } else {
        const sorted = [...axes].sort((a, b) => a.len - b.len)
        axis = sorted[0].dir
        innerDiameter = (sorted[1].len + sorted[2].len) / 2
      }
    } else {
      const dims = [size.x, size.y, size.z]
      const i = dims.indexOf(Math.min(...dims))
      axis = new THREE.Vector3().setComponent(i, 1)
      innerDiameter = Math.max(...dims) * 0.8
    }
    // "Up" points from the finger centre towards the setting.
    const up = attachPos && attachPos.distanceTo(ringCenter) > 1e-6 ? attachPos.clone().sub(ringCenter) : center.clone().sub(ringCenter)
    up.addScaledVector(axis, -up.dot(axis))
    if (up.lengthSq() < 1e-10) up.set(0, 1, 0).addScaledVector(axis, -axis.y)
    up.normalize()
    jewel.ring = { axis: axis.normalize(), up, innerDiameter, center: ringCenter }
  } else {
    const ap = new THREE.Vector3()
    if (attach) (attach as THREE.Object3D).getWorldPosition(ap)
    else ap.set(center.x, box.max.y, center.z)
    jewel.earring = { attach: ap, drop: size.y }
  }
  return jewel
}

/** Occluder material: writes depth only so it hides whatever lies behind the finger/lobe. */
export function makeOccluder(jewel: Jewel) {
  if (!jewel.occluder) return
  const occ = jewel.occluder
  occ.visible = true
  occ.material = new THREE.MeshBasicMaterial({ colorWrite: false })
  occ.renderOrder = -1
}

// ---------------------------------------------------------------- environment

const envCache = new WeakMap<THREE.WebGLRenderer, THREE.Texture>()
export function studioEnvironment(renderer: THREE.WebGLRenderer): THREE.Texture {
  let t = envCache.get(renderer)
  if (!t) {
    const pmrem = new THREE.PMREMGenerator(renderer)
    t = pmrem.fromScene(new RoomEnvironment(), 0.04).texture
    pmrem.dispose()
    envCache.set(renderer, t)
  }
  return t
}

/** Soft radial contact shadow, cheap and pleasant under jewellery. */
export function contactShadow(radius: number, opacity = 0.35) {
  const c = document.createElement('canvas')
  c.width = c.height = 128
  const g = c.getContext('2d')!
  const grd = g.createRadialGradient(64, 64, 0, 64, 64, 64)
  grd.addColorStop(0, `rgba(0,0,0,${opacity})`)
  grd.addColorStop(1, 'rgba(0,0,0,0)')
  g.fillStyle = grd
  g.fillRect(0, 0, 128, 128)
  const tex = new THREE.CanvasTexture(c)
  const m = new THREE.Mesh(
    new THREE.PlaneGeometry(radius * 2, radius * 2),
    new THREE.MeshBasicMaterial({ map: tex, transparent: true, depthWrite: false }),
  )
  m.rotation.x = -Math.PI / 2
  return m
}

/** Normalise a jewel for display: centred, longest side = `target` units. */
export function frameForDisplay(jewel: Jewel, target = 1) {
  const s = target / jewel.maxDim
  jewel.model.position.copy(jewel.center).multiplyScalar(-1)
  jewel.root.scale.setScalar(s)
  return s
}
