import { useRef, useState } from 'react'

/** Before/after comparison with a draggable divider. */
export default function CompareSlider({ before, after, beforeLabel = 'Model', afterLabel = 'Result' }: { before: string; after: string; beforeLabel?: string; afterLabel?: string }) {
  const [pos, setPos] = useState(50)
  const ref = useRef<HTMLDivElement>(null)
  const move = (clientX: number) => {
    const r = ref.current!.getBoundingClientRect()
    setPos(Math.min(100, Math.max(0, ((clientX - r.left) / r.width) * 100)))
  }
  return (
    <div
      ref={ref}
      className="compare"
      onPointerDown={(e) => {
        ;(e.target as HTMLElement).setPointerCapture(e.pointerId)
        move(e.clientX)
      }}
      onPointerMove={(e) => e.buttons && move(e.clientX)}
    >
      <img src={after} alt={afterLabel} draggable={false} />
      <img src={before} alt={beforeLabel} draggable={false} className="compare__before" style={{ clipPath: `inset(0 ${100 - pos}% 0 0)` }} />
      <div className="compare__handle" style={{ left: `${pos}%` }}>
        <span>‹ ›</span>
      </div>
      <span className="compare__tag compare__tag--l">{beforeLabel}</span>
      <span className="compare__tag compare__tag--r">{afterLabel}</span>
    </div>
  )
}
