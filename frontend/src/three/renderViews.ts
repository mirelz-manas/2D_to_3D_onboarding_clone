import * as THREE from 'three'
import { api, type Asset } from '../api'
import { buildJewel, frameForDisplay, loadGltf, studioEnvironment } from './jewel'

/**
 * Dev tool (used only by /tools/renders): renders product-style reference images from a
 * library GLB in the browser and stores them as backend fixtures. The product flow never
 * loads a GLB before 2D->3D generation; it only shows these 2D images.
 * Jobs are serialised: the ring GLBs are ~56 MB each.
 */

const VIEWS: { az: number; el: number }[] = [
  { az: 35, el: 22 },
  { az: 0, el: 6 },
  { az: 90, el: 6 },
  { az: -40, el: 48 },
  { az: 180, el: 14 },
  { az: 0, el: 82 },
]

let chain: Promise<unknown> = Promise.resolve()
const inflight = new Map<string, Promise<Asset>>()

export function renderAsset(asset: Asset, onProgress?: (p: number) => void, force = false): Promise<Asset> {
  if (!force && asset.renders.length >= VIEWS.length) return Promise.resolve(asset)
  let p = inflight.get(asset.id)
  if (!p) {
    p = chain.then(() => renderAndStore(asset, onProgress))
    chain = p.catch(() => undefined)
    inflight.set(asset.id, p)
    p.finally(() => inflight.delete(asset.id))
  }
  return p
}

async function renderAndStore(asset: Asset, onProgress?: (p: number) => void): Promise<Asset> {
  const gltf = await loadGltf(`/api/dev/assets/${encodeURIComponent(asset.id)}/source.glb`, (p) => onProgress?.(p * 0.8))
  const size = 720
  const renderer = new THREE.WebGLRenderer({ antialias: true, preserveDrawingBuffer: true, alpha: false })
  renderer.setSize(size, size, false)
  renderer.setPixelRatio(1)
  renderer.toneMapping = THREE.ACESFilmicToneMapping
  renderer.toneMappingExposure = 1.05
  renderer.outputColorSpace = THREE.SRGBColorSpace

  const scene = new THREE.Scene()
  scene.background = new THREE.Color('#f1ede6')
  scene.environment = studioEnvironment(renderer)
  const key = new THREE.DirectionalLight('#fff6e8', 1.4)
  key.position.set(2, 3, 2)
  scene.add(key, new THREE.AmbientLight('#ffffff', 0.25))

  const jewel = buildJewel(gltf, asset.category)
  frameForDisplay(jewel, 1)
  scene.add(jewel.root)

  const camera = new THREE.PerspectiveCamera(28, 1, 0.01, 100)
  const dist = 0.5 / Math.tan(THREE.MathUtils.degToRad(28 / 2)) * 1.12
  const images: string[] = []
  for (const v of VIEWS) {
    const az = THREE.MathUtils.degToRad(v.az)
    const el = THREE.MathUtils.degToRad(v.el)
    camera.position.set(Math.sin(az) * Math.cos(el), Math.sin(el), Math.cos(az) * Math.cos(el)).multiplyScalar(dist)
    camera.lookAt(0, 0, 0)
    renderer.render(scene, camera)
    images.push(renderer.domElement.toDataURL('image/png'))
  }
  renderer.dispose()
  renderer.forceContextLoss()
  onProgress?.(0.95)
  const updated = await api.saveRenders(asset.id, images)
  onProgress?.(1)
  return updated
}
