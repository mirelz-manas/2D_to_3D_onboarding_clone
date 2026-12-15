import { useCallback, useEffect, useRef, useState } from 'react'
import * as THREE from 'three'
import { buildJewel, loadGltf, makeOccluder, studioEnvironment, type Jewel } from '../three/jewel'
import { earringPoses, PoseSmoother, ringPose, type Pose } from '../tryon/placement'
import { faceLandmarker, handLandmarker } from '../tryon/tracking'

type Mode = 'camera' | 'photo'
type Phase = 'idle' | 'loading' | 'searching' | 'tracking' | 'error'

interface Props {
  url: string
  category: string
  trueSizeM: number
  /** 'camera': live video (the 3D stage). 'photo': the piece placed on one still photo (2D placement). */
  mode: Mode
  /** The photo for 'photo' mode. */
  photo?: string
  /** Dev aid (?fakecam): a still photo fed through the live-video path. */
  fakecamPhoto?: string
  /** Used in the file name of a saved capture (live mode). */
  captureName?: string
}

type Capture = { image: string; state: 'review' | 'saved' }

const GUIDE: Record<string, { search: string; track: string }> = {
  rings: { search: 'Hold up your hand, back towards the camera, fingers spread', track: 'Ring locked to your ring finger' },
  earrings: { search: 'Face the camera, then turn slightly to show an ear', track: 'Earrings anchored to your lobes' },
}

export default function TryOn({ url, category, trueSizeM, mode, photo, fakecamPhoto, captureName }: Props) {
  const isRing = category === 'rings'
  const [phase, setPhase] = useState<Phase>('idle')
  const [message, setMessage] = useState('')
  const [fit, setFit] = useState(1)
  const [dims, setDims] = useState({ w: 1280, h: 720 })
  // Live mode: a frozen frame under review. Tracking pauses while it is shown.
  const [capture, setCapture] = useState<Capture | null>(null)
  const frozen = useRef(false)
  frozen.current = !!capture

  const stageRef = useRef<HTMLDivElement>(null)
  const canvasRef = useRef<HTMLCanvasElement>(null)
  const videoRef = useRef<HTMLVideoElement>(null)
  const imgRef = useRef<HTMLImageElement>(null)
  const three = useRef<{
    renderer: THREE.WebGLRenderer
    scene: THREE.Scene
    camera: THREE.OrthographicCamera
    jewels: Jewel[]
    smoothers: PoseSmoother[]
  } | null>(null)
  const lastPoses = useRef<(Pose | null)[] | null>(null)
  const fitRef = useRef(fit)
  fitRef.current = fit
  const sizeRef = useRef(trueSizeM)
  sizeRef.current = trueSizeM

  // ---------------------------------------------------------------- three setup
  useEffect(() => {
    const canvas = canvasRef.current!
    const renderer = new THREE.WebGLRenderer({ canvas, alpha: true, antialias: true, preserveDrawingBuffer: true })
    renderer.setPixelRatio(1)
    renderer.toneMapping = THREE.ACESFilmicToneMapping
    renderer.toneMappingExposure = 1.15
    renderer.outputColorSpace = THREE.SRGBColorSpace
    const scene = new THREE.Scene()
    scene.environment = studioEnvironment(renderer)
    const key = new THREE.DirectionalLight('#fff4e4', 1.2)
    key.position.set(0.3, 1, 1)
    scene.add(key, new THREE.AmbientLight('#ffffff', 0.3))
    const camera = new THREE.OrthographicCamera(-640, 640, 360, -360, -1e5, 1e5)
    camera.position.z = 1000
    three.current = { renderer, scene, camera, jewels: [], smoothers: [] }
    let disposed = false
    loadGltf(url).then((gltf) => {
      if (disposed) return
      const count = isRing ? 1 : 2
      for (let i = 0; i < count; i++) {
        const j = buildJewel(gltf, category)
        makeOccluder(j)
        if (isRing) {
          j.model.position.copy(j.ring!.center).multiplyScalar(-1)
        } else {
          j.model.position.copy(j.earring!.attach).multiplyScalar(-1)
        }
        j.root.visible = false
        scene.add(j.root)
        three.current!.jewels.push(j)
        three.current!.smoothers.push(new PoseSmoother(0.5))
      }
    })
    return () => {
      disposed = true
      renderer.dispose()
      three.current = null
    }
  }, [url, category, isRing])

  const setStageSize = useCallback((w: number, h: number) => {
    const t = three.current
    if (!t) return
    t.renderer.setSize(w, h, false)
    t.camera.left = -w / 2
    t.camera.right = w / 2
    t.camera.top = h / 2
    t.camera.bottom = -h / 2
    t.camera.updateProjectionMatrix()
    setDims({ w, h })
  }, [])

  const applyPoses = useCallback((poses: (Pose | null)[], instant: boolean) => {
    const t = three.current
    if (!t) return
    t.jewels.forEach((j, i) => {
      const pose = poses[i]
      if (!pose || !pose.visible) {
        j.root.visible = false
        t.smoothers[i].reset()
        return
      }
      const p = instant ? pose : t.smoothers[i].push(pose)
      j.root.visible = true
      j.root.position.copy(p.position)
      j.root.quaternion.copy(p.quaternion)
      j.root.scale.setScalar(p.scale * fitRef.current)
    })
  }, [])

  /** Run the right landmarker on a frame and return per-jewel poses. */
  const detect = useCallback(
    async (source: HTMLVideoElement | HTMLImageElement, kind: 'IMAGE' | 'VIDEO', w: number, h: number) => {
      const t = three.current
      if (!t || !t.jewels.length) return null
      const size = sizeRef.current
      if (isRing) {
        const lm = await handLandmarker(kind)
        const res = kind === 'VIDEO' ? lm.detectForVideo(source, performance.now()) : lm.detect(source)
        if (!res.landmarks.length) return null
        const hand = res.handedness[0]?.[0]?.categoryName ?? 'Right'
        return [ringPose(t.jewels[0], res.landmarks[0], res.worldLandmarks[0], hand, w, h, size)]
      }
      const fl = await faceLandmarker(kind)
      const res = kind === 'VIDEO' ? fl.detectForVideo(source, performance.now()) : fl.detect(source)
      if (!res.faceLandmarks.length) return null
      const poses = earringPoses(t.jewels[0], res.faceLandmarks[0], w, h, size)
      return [poses[0], poses[1]]
    },
    [isRing],
  )

  // ---------------------------------------------------------------- photo mode
  useEffect(() => {
    if (mode !== 'photo' || !photo) return
    let cancelled = false
    let raf = 0
    setPhase('loading')
    setMessage('Detecting landmarks…')
    const img = imgRef.current!
    const run = async () => {
      await img.decode().catch(() => undefined)
      if (cancelled) return
      const w = img.naturalWidth
      const h = img.naturalHeight
      setStageSize(w, h)
      // wait for the GLB to be ready
      while (!cancelled && !three.current?.jewels.length) await new Promise((r) => setTimeout(r, 100))
      const poses = await detect(img, 'IMAGE', w, h).catch((e) => {
        setPhase('error')
        setMessage(String(e?.message ?? e))
        return undefined
      })
      if (cancelled || poses === undefined) return
      lastPoses.current = poses
      if (!poses) {
        applyPoses([], true)
        setPhase('searching')
        setMessage(isRing ? 'No hand found in this photo' : 'No face found in this photo')
      } else {
        applyPoses(poses, true)
        setPhase('tracking')
        setMessage(GUIDE[category]?.track ?? 'Placed')
      }
      const loop = () => {
        raf = requestAnimationFrame(loop)
        const t = three.current
        if (!t) return
        t.renderer.render(t.scene, t.camera)
      }
      loop()
    }
    run()
    return () => {
      cancelled = true
      cancelAnimationFrame(raf)
    }
  }, [mode, photo, detect, applyPoses, setStageSize, category, isRing, trueSizeM])

  // fit slider in photo mode: re-apply the last poses with the new scale
  useEffect(() => {
    if (mode === 'photo' && lastPoses.current) applyPoses(lastPoses.current, true)
  }, [fit, mode, applyPoses])

  // ---------------------------------------------------------------- camera mode
  useEffect(() => {
    if (mode !== 'camera') return
    let stream: MediaStream | null = null
    let raf = 0
    let stopped = false
    let lastTime = -1
    let busy = false
    const video = videoRef.current!
    applyPoses([], true)
    lastPoses.current = null
    setPhase('loading')
    setMessage('Starting camera…')
    ;(async () => {
      try {
        const fake = new URLSearchParams(location.search).get('fakecam')
        stream =
          fake !== null && fakecamPhoto
            ? await fakeCameraStream(fakecamPhoto)
            : await navigator.mediaDevices.getUserMedia({ video: { facingMode: 'user', width: { ideal: 1280 }, height: { ideal: 720 } }, audio: false })
        if (stopped) return
        video.srcObject = stream
        await video.play()
        setStageSize(video.videoWidth, video.videoHeight)
        setMessage('Loading tracker…')
        await (isRing ? handLandmarker('VIDEO') : faceLandmarker('VIDEO'))
        setPhase('searching')
        setMessage(GUIDE[category]?.search ?? '')
        const loop = async () => {
          if (stopped) return
          raf = requestAnimationFrame(loop)
          const t = three.current
          if (!t || busy || frozen.current || video.currentTime === lastTime || video.readyState < 2) return
          lastTime = video.currentTime
          busy = true
          try {
            const poses = await detect(video, 'VIDEO', video.videoWidth, video.videoHeight)
            applyPoses(poses ?? [], false)
            setPhase(poses && poses.some((p) => p?.visible) ? 'tracking' : 'searching')
            t.renderer.render(t.scene, t.camera)
          } finally {
            busy = false
          }
        }
        loop()
      } catch (e) {
        const err = e as Error
        setPhase('error')
        setMessage(err.name === 'NotAllowedError' ? 'Camera permission was denied' : err.name === 'NotFoundError' ? 'No camera found — try a photo instead' : err.message)
      }
    })()
    return () => {
      stopped = true
      cancelAnimationFrame(raf)
      stream?.getTracks().forEach((tr) => tr.stop())
      video.srcObject = null
    }
  }, [mode, detect, applyPoses, setStageSize, category, isRing, fakecamPhoto])

  useEffect(() => {
    if (mode === 'camera' && (phase === 'searching' || phase === 'tracking')) {
      setMessage(phase === 'tracking' ? GUIDE[category].track : GUIDE[category].search)
    }
  }, [phase, mode, category])

  /** Freeze the current frame exactly as shown: mirrored video with the jewel drawn over it. */
  const takeCapture = () => {
    const t = three.current
    const video = videoRef.current
    if (!t || !video || video.readyState < 2) return
    const { w, h } = dims
    const c = document.createElement('canvas')
    c.width = w
    c.height = h
    const g = c.getContext('2d')!
    g.translate(w, 0)
    g.scale(-1, 1)
    g.drawImage(video, 0, 0, w, h)
    t.renderer.render(t.scene, t.camera)
    g.drawImage(t.renderer.domElement, 0, 0, w, h)
    setCapture({ image: c.toDataURL('image/png'), state: 'review' })
  }

  /** Download the frozen frame as a PNG. */
  const saveCapture = () => {
    if (!capture) return
    const d = new Date()
    const p2 = (n: number) => String(n).padStart(2, '0')
    const stamp = `${d.getFullYear()}-${p2(d.getMonth() + 1)}-${p2(d.getDate())}-${p2(d.getHours())}${p2(d.getMinutes())}${p2(d.getSeconds())}`
    const base = (captureName || 'try-on').replace(/[^\w.-]+/g, '_')
    const a = document.createElement('a')
    a.href = capture.image
    a.download = `${base}-try-on-${stamp}.png`
    a.click()
    setCapture({ ...capture, state: 'saved' })
  }

  const canCapture = mode === 'camera' && !capture && (phase === 'searching' || phase === 'tracking')

  return (
    <div className="tryon">
      <div className="tryon__bar">
        <span className="tryon__label">{mode === 'camera' ? 'Live camera' : 'Virtual placement'}</span>
        <span className={`status status--${phase}`}>
          <i />
          {message || (mode === 'camera' ? 'Camera off' : 'Choose a photo')}
        </span>
      </div>

      <div className="tryon__stagewrap">
        <div
          ref={stageRef}
          className={`tryon__stage ${mode === 'camera' ? 'is-mirrored' : ''}`}
          style={{ aspectRatio: `${dims.w} / ${dims.h}` }}
        >
          <video ref={videoRef} playsInline muted style={{ display: mode === 'camera' ? 'block' : 'none' }} />
          {mode === 'photo' && photo && <img ref={imgRef} src={photo} alt="Try-on subject" crossOrigin="anonymous" />}
          <canvas ref={canvasRef} />
          {capture && <img className="tryon__frozen" src={capture.image} alt="Captured frame" />}
          {(canCapture || capture) && (
            <div className="tryon__dock">
              {/* centre: Capture while live, Back to live while frozen (same spot) */}
              {capture ? (
                <button className="tryon__ctl" onClick={() => setCapture(null)} aria-label="Back to live">
                  <span className="tryon__ctl-icon">
                    <BackIcon />
                  </span>
                  <span className="tryon__ctl-label">Back to live</span>
                </button>
              ) : (
                <button className="tryon__ctl" onClick={takeCapture} aria-label="Capture">
                  <span className="tryon__ctl-icon">
                    <ShutterIcon />
                  </span>
                  <span className="tryon__ctl-label">Capture</span>
                </button>
              )}
              {/* right: the frozen frame as a thumbnail, with a download mark over it */}
              {capture && (
                <button
                  className={`tryon__save ${capture.state === 'saved' ? 'is-saved' : ''}`}
                  onClick={saveCapture}
                  aria-label={capture.state === 'saved' ? 'Downloaded, download again' : 'Save (download) this capture'}
                  title={capture.state === 'saved' ? 'Downloaded' : 'Save'}
                >
                  <img src={capture.image} alt="" />
                  <span className="tryon__save-mark">{capture.state === 'saved' ? <CheckIcon /> : <DownloadIcon />}</span>
                </button>
              )}
            </div>
          )}
          {phase === 'loading' && (
            <div className="tryon__overlay">
              <div className="ring-loader" />
            </div>
          )}
          {phase === 'error' && mode === 'camera' && (
            <div className="tryon__overlay tryon__overlay--msg">
              <p>{message}</p>
              <p className="muted">Allow camera access in your browser and reload. To see the piece on a photo, use Place on model.</p>
            </div>
          )}
        </div>
      </div>

      <div className="tryon__foot">
        <div className="tryon__fit">
          <label>
            Fit <b>{(trueSizeM * fit * 1000).toFixed(1)} mm</b>
          </label>
          <input type="range" min={0.7} max={1.3} step={0.01} value={fit} onChange={(e) => setFit(+e.target.value)} />
        </div>
      </div>
    </div>
  )
}

const svg = { width: 22, height: 22, viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor', strokeWidth: 1.8, strokeLinecap: 'round' as const, strokeLinejoin: 'round' as const }
function ShutterIcon() {
  return (
    <svg {...svg} aria-hidden>
      <circle cx="12" cy="12" r="10" />
      <path d="m14.31 8 5.74 9.94M9.69 8h11.48M7.38 12l5.74-9.94M9.69 16 3.95 6.06M14.31 16H2.83M16.62 12l-5.74 9.94" />
    </svg>
  )
}
function BackIcon() {
  return (
    <svg {...svg} aria-hidden>
      <path d="M19 12H5M11 6l-6 6 6 6" />
    </svg>
  )
}
function DownloadIcon() {
  return (
    <svg {...svg} aria-hidden>
      <path d="M12 4v11M7 10l5 5 5-5M4 16v3a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-3" />
    </svg>
  )
}
function CheckIcon() {
  return (
    <svg {...svg} aria-hidden>
      <path d="M5 12.5l4.5 4.5L19 7" />
    </svg>
  )
}

/** Dev aid (?fakecam): feeds a still photo with slight motion through the live-video path. */
async function fakeCameraStream(url: string): Promise<MediaStream> {
  const img = new Image()
  img.crossOrigin = 'anonymous'
  img.src = url
  await img.decode()
  const c = document.createElement('canvas')
  c.width = img.naturalWidth
  c.height = img.naturalHeight
  const g = c.getContext('2d')!
  const t0 = performance.now()
  const draw = () => {
    const t = (performance.now() - t0) / 1000
    g.setTransform(1, 0, 0, 1, 0, 0)
    g.fillStyle = '#000'
    g.fillRect(0, 0, c.width, c.height)
    g.translate(c.width / 2, c.height / 2)
    g.rotate(Math.sin(t * 0.8) * 0.06)
    g.translate(-c.width / 2 + Math.sin(t * 1.3) * 10, -c.height / 2)
    g.drawImage(img, 0, 0)
    requestAnimationFrame(draw)
  }
  draw()
  return c.captureStream(30)
}
