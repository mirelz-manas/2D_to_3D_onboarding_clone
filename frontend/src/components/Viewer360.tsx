import { useEffect, useRef, useState } from 'react'
import * as THREE from 'three'
import { OrbitControls } from 'three/examples/jsm/controls/OrbitControls.js'
import { buildJewel, contactShadow, frameForDisplay, loadGltf, studioEnvironment, type Jewel } from '../three/jewel'

type Backdrop = 'noir' | 'ivory' | 'sand'
const BACKDROPS: Record<Backdrop, { top: string; bottom: string; label: string }> = {
  noir: { top: '#2a2622', bottom: '#0e0d0c', label: 'Noir' },
  ivory: { top: '#fbf8f3', bottom: '#e6e0d6', label: 'Ivory' },
  sand: { top: '#e9dccb', bottom: '#c9b49a', label: 'Sand' },
}

interface Props {
  url: string
  category: string
  /** Real-world size used for the dimension readout. */
  trueSizeM?: number
  autoRotate?: boolean
  compact?: boolean
  onJewel?: (j: Jewel) => void
}

export default function Viewer360({ url, category, trueSizeM, autoRotate = true, compact = false, onJewel }: Props) {
  const host = useRef<HTMLDivElement>(null)
  const controlsRef = useRef<OrbitControls | null>(null)
  const [progress, setProgress] = useState(0)
  const [ready, setReady] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [spin, setSpin] = useState(autoRotate)
  const [backdrop, setBackdrop] = useState<Backdrop>('noir')

  useEffect(() => {
    const el = host.current!
    let disposed = false
    const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true })
    renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2))
    renderer.toneMapping = THREE.ACESFilmicToneMapping
    renderer.toneMappingExposure = 1.1
    renderer.outputColorSpace = THREE.SRGBColorSpace
    el.appendChild(renderer.domElement)

    const scene = new THREE.Scene()
    scene.environment = studioEnvironment(renderer)
    const key = new THREE.DirectionalLight('#fff3e0', 1.6)
    key.position.set(2.5, 4, 3)
    const rim = new THREE.DirectionalLight('#c9d8ff', 0.6)
    rim.position.set(-3, 1.5, -2)
    scene.add(key, rim, new THREE.AmbientLight('#ffffff', 0.15))

    const camera = new THREE.PerspectiveCamera(30, 1, 0.01, 50)
    camera.position.set(1.15, 0.7, 2.55)
    const controls = new OrbitControls(camera, renderer.domElement)
    controls.enableDamping = true
    controls.dampingFactor = 0.08
    controls.autoRotate = autoRotate
    controls.autoRotateSpeed = 2.2
    controls.minDistance = 1.2
    controls.maxDistance = 4
    controls.enablePan = false
    controlsRef.current = controls

    const resize = () => {
      const { clientWidth: w, clientHeight: h } = el
      renderer.setSize(w, h, false)
      camera.aspect = w / Math.max(h, 1)
      // keep the horizontal field of view on portrait screens so the piece is never cropped
      const base = THREE.MathUtils.degToRad(30)
      camera.fov = camera.aspect < 1 ? THREE.MathUtils.radToDeg(2 * Math.atan(Math.tan(base / 2) / camera.aspect)) : 30
      camera.updateProjectionMatrix()
    }
    const ro = new ResizeObserver(resize)
    ro.observe(el)
    resize()

    loadGltf(url, setProgress)
      .then((gltf) => {
        if (disposed) return
        const jewel = buildJewel(gltf, category)
        frameForDisplay(jewel, 1)
        scene.add(jewel.root)
        const sh = contactShadow(0.75, 0.45)
        sh.position.y = -0.5 * (jewel.size.y / jewel.maxDim) - 0.02
        scene.add(sh)
        onJewel?.(jewel)
        setReady(true)
      })
      .catch((e) => setError(String(e?.message ?? e)))

    let raf = 0
    const tick = () => {
      raf = requestAnimationFrame(tick)
      controls.update()
      renderer.render(scene, camera)
    }
    tick()

    return () => {
      disposed = true
      cancelAnimationFrame(raf)
      ro.disconnect()
      controls.dispose()
      renderer.dispose()
      el.removeChild(renderer.domElement)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [url, category])

  useEffect(() => {
    if (controlsRef.current) controlsRef.current.autoRotate = spin
  }, [spin])

  const b = BACKDROPS[backdrop]
  return (
    <div className={`viewer ${compact ? 'viewer--compact' : ''}`} style={{ background: `radial-gradient(120% 90% at 50% 30%, ${b.top}, ${b.bottom})` }} data-backdrop={backdrop}>
      <div ref={host} className="viewer__canvas" />
      {!ready && !error && (
        <div className="viewer__loading">
          <div className="ring-loader" />
          <span>Loading model · {Math.round(progress * 100)}%</span>
        </div>
      )}
      {error && <div className="viewer__loading viewer__error">Could not load model — {error}</div>}
      {!compact && ready && (
        <>
          <div className="viewer__hud viewer__hud--tl">
            <span className="chip chip--glass">360° · drag to orbit</span>
            {trueSizeM ? <span className="chip chip--glass">{(trueSizeM * 1000).toFixed(1)} mm</span> : null}
          </div>
          <div className="viewer__hud viewer__hud--br">
            <div className="seg seg--glass">
              {(Object.keys(BACKDROPS) as Backdrop[]).map((k) => (
                <button key={k} className={k === backdrop ? 'on' : ''} onClick={() => setBackdrop(k)} title={BACKDROPS[k].label}>
                  <i style={{ background: BACKDROPS[k].top }} />
                </button>
              ))}
            </div>
            <button className="icon-btn icon-btn--glass" onClick={() => setSpin((s) => !s)} title={spin ? 'Pause rotation' : 'Auto-rotate'}>
              {spin ? '❚❚' : '↻'}
            </button>
          </div>
        </>
      )}
    </div>
  )
}
