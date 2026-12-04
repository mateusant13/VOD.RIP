/**
 * The caption overlay shared by the live player and the YouTube VOD preview.
 * Extracted verbatim from LivePlayerPopup so both surfaces paint the SAME
 * captions: same clamp, same drag, same reveal styling, same font-size setting.
 * Timing and cue construction stay with the caller (live wall-clock vs VOD
 * video clock) — this component only renders already-revealed lines.
 */
import { useEffect, useRef, useState } from 'react';

export interface CaptionOverlayProps {
  lines: string[];
  fontSize: number;
  /** Changing this resets the drag offset (new stream / new video). */
  resetKey?: string;
  /** Keep the live test/telemetry hook; VOD uses its own data attribute. */
  dataAttr?: string;
}

type Offset = { x: number; y: number };
type DragStart = { pointerX: number; pointerY: number; offsetX: number; offsetY: number };

export default function CaptionOverlay({
  lines,
  fontSize,
  resetKey = '',
  dataAttr = 'live-captions-overlay',
}: CaptionOverlayProps) {
  const dragRef = useRef<Offset>({ x: 0, y: 0 });
  const startRef = useRef<DragStart | null>(null);
  const cleanupRef = useRef<(() => void) | null>(null);
  const [offset, setOffset] = useState<Offset>({ x: 0, y: 0 });

  useEffect(() => {
    dragRef.current = { x: 0, y: 0 };
    setOffset({ x: 0, y: 0 });
  }, [resetKey]);

  useEffect(() => () => cleanupRef.current?.(), []);

  if (lines.length === 0) return null;

  return (
    <div
      {...{ ["data-" + dataAttr]: '' }}
      className="pointer-events-auto absolute inset-x-0 bottom-16 z-[5] flex justify-center px-4 select-none"
      style={{
        transform: offset.x !== 0 || offset.y !== 0
          ? `translate(${offset.x}px, ${offset.y}px)`
          : undefined,
      }}
      onPointerDown={(e) => {
        e.stopPropagation();
        startRef.current = {
          pointerX: e.clientX,
          pointerY: e.clientY,
          offsetX: dragRef.current.x,
          offsetY: dragRef.current.y,
        };
        const onMove = (ev: PointerEvent) => {
          const st = startRef.current;
          if (!st) return;
          const nx = Math.max(-200, Math.min(200, st.offsetX + ev.clientX - st.pointerX));
          const ny = Math.max(-100, Math.min(100, st.offsetY + ev.clientY - st.pointerY));
          dragRef.current = { x: nx, y: ny };
          setOffset({ x: nx, y: ny });
        };
        const onUp = () => {
          startRef.current = null;
          window.removeEventListener('pointermove', onMove);
          window.removeEventListener('pointerup', onUp);
          cleanupRef.current = null;
        };
        cleanupRef.current = onUp;
        window.addEventListener('pointermove', onMove);
        window.addEventListener('pointerup', onUp);
      }}
    >
      {lines.map((line, i) => (
        <p
          key={i}
          className={`${fontSize >= 34 ? 'line-clamp-4' : fontSize >= 24 ? 'line-clamp-3' : 'line-clamp-2'} max-w-[95%] rounded bg-black/60 px-3 py-1.5 text-center font-semibold leading-snug text-zinc-100 [text-shadow:0_1px_2px_rgba(0,0,0,0.9)] backdrop-blur-[2px] cursor-grab active:cursor-grabbing`}
          style={{ fontSize }}
          onPointerDown={(e) => e.stopPropagation()}
        >
          {line}
        </p>
      ))}
    </div>
  );
}
