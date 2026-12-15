import { FaceLandmarker, FilesetResolver, HandLandmarker } from '@mediapipe/tasks-vision'

// WASM runtime and models are served locally from /public so the try-on works offline.
type Mode = 'IMAGE' | 'VIDEO'
let fileset: ReturnType<typeof FilesetResolver.forVisionTasks> | null = null
const vision = () => (fileset ??= FilesetResolver.forVisionTasks('/mediapipe-wasm'))

const hands = new Map<Mode, Promise<HandLandmarker>>()
const faces = new Map<Mode, Promise<FaceLandmarker>>()

async function withGpuFallback<T>(make: (delegate: 'GPU' | 'CPU') => Promise<T>): Promise<T> {
  try {
    return await make('GPU')
  } catch {
    return make('CPU')
  }
}

export function handLandmarker(mode: Mode) {
  let p = hands.get(mode)
  if (!p) {
    p = vision().then((fs) =>
      withGpuFallback((delegate) =>
        HandLandmarker.createFromOptions(fs, {
          baseOptions: { modelAssetPath: '/models/hand_landmarker.task', delegate },
          runningMode: mode,
          numHands: 1,
          minHandDetectionConfidence: 0.5,
          minTrackingConfidence: 0.5,
        }),
      ),
    )
    hands.set(mode, p)
  }
  return p
}

export function faceLandmarker(mode: Mode) {
  let p = faces.get(mode)
  if (!p) {
    p = vision().then((fs) =>
      withGpuFallback((delegate) =>
        FaceLandmarker.createFromOptions(fs, {
          baseOptions: { modelAssetPath: '/models/face_landmarker.task', delegate },
          runningMode: mode,
          numFaces: 1,
          outputFacialTransformationMatrixes: false,
        }),
      ),
    )
    faces.set(mode, p)
  }
  return p
}

/**
 * Check that an uploaded model photo shows what the piece is placed on: a hand for rings,
 * a face (for the ear lobes) for earrings. Runs MediaPipe locally on the image.
 */
export async function checkModelPhoto(img: HTMLImageElement, category: string): Promise<{ ok: boolean; message: string }> {
  await img.decode().catch(() => undefined)
  if (category === 'rings') {
    const res = (await handLandmarker('IMAGE')).detect(img)
    const score = res.handedness[0]?.[0]?.score ?? 0
    if (!res.landmarks.length || score < 0.6)
      return { ok: false, message: 'No hand detected in this photo. Use a clear photo of one hand, fingers visible.' }
    return { ok: true, message: 'Hand detected' }
  }
  const res = (await faceLandmarker('IMAGE')).detect(img)
  if (!res.faceLandmarks.length)
    return { ok: false, message: 'No face detected in this photo. Use a clear photo of a face with an ear visible.' }
  return { ok: true, message: 'Face detected' }
}
