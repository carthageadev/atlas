import { useCallback, useEffect, useMemo, useRef } from "react";
import { POPULAR, type Scope, type System, type SystemIndex } from "../lib/systems";

export function Chip({ label, count, onClick, title, strong, tabIndex }: { label: string; count?: number; onClick: () => void; title?: string; strong?: boolean; tabIndex?: number }) {
	return (
		<button
			className={`shrink-0 whitespace-nowrap border px-2.5 py-1 text-[11px] transition-colors hover:border-acc hover:text-acc ${strong ? "border-neutral-700 text-neutral-200" : "border-neutral-800 text-neutral-400"}`}
			onClick={onClick}
			tabIndex={tabIndex}
			title={title}
			type="button"
		>
			{label}
			{count !== undefined ? <span className="ml-2 tabular-nums text-neutral-700">{count.toLocaleString()}</span> : null}
		</button>
	);
}

interface Props {
	index: SystemIndex;
	onPick: (scope: Scope) => void;
}

/** Landing picks: one endlessly drifting row of popular systems (no
 * scrollbar). It moves on its own, pauses while hovered/focused, and can
 * be dragged or swiped with mouse or touch; a plain click still picks. */
export function SystemPicker({ index, onPick }: Props) {
	const trackRef = useRef<HTMLDivElement>(null);
	const groupRef = useRef<HTMLDivElement>(null);
	const setWRef = useRef(0);
	const offsetRef = useRef(0);
	const movedRef = useRef(0);
	const dragRef = useRef<{ x: number; pos: number } | null>(null);
	const pausedRef = useRef(false);
	const reducedRef = useRef(false);

	const popular = useMemo(
		() => POPULAR.map((key) => index.byKey.get(key)).filter((system): system is System => Boolean(system)),
		[index],
	);

	const wrap = useCallback((value: number) => {
		const w = setWRef.current;
		if (w <= 0) return value;
		const o = value % w;
		return o > 0 ? o - w : o;
	}, []);

	const apply = useCallback(() => {
		if (trackRef.current) trackRef.current.style.transform = `translateX(${offsetRef.current}px)`;
	}, []);

	const measure = useCallback(() => {
		const g = groupRef.current;
		if (!g) return;
		const first = setWRef.current === 0;
		setWRef.current = g.offsetWidth;
		if (first && setWRef.current > 0) offsetRef.current = -setWRef.current;
		offsetRef.current = wrap(offsetRef.current);
		apply();
	}, [apply, wrap]);

	useEffect(() => {
		reducedRef.current = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
		measure();
		const ro = typeof ResizeObserver !== "undefined" ? new ResizeObserver(measure) : null;
		if (groupRef.current && ro) ro.observe(groupRef.current);
		window.addEventListener("resize", measure);
		document.fonts?.ready.then(measure).catch(() => {});
		return () => {
			ro?.disconnect();
			window.removeEventListener("resize", measure);
		};
	}, [measure, popular]);

	useEffect(() => {
		let raf = 0;
		let last = performance.now();
		const tick = (now: number) => {
			const dt = Math.min(now - last, 100);
			last = now;
			if (!reducedRef.current && !pausedRef.current && !dragRef.current && setWRef.current > 0) {
				offsetRef.current = wrap(offsetRef.current + (dt / 1000) * 40);
				apply();
			}
			raf = requestAnimationFrame(tick);
		};
		raf = requestAnimationFrame(tick);
		return () => cancelAnimationFrame(raf);
	}, [apply, wrap]);

	const pick = (system: System) => onPick({ company: system.company, console: system.console });
	const chips = (tabIndex?: number) =>
		popular.map((system) => <Chip count={system.count} key={system.key} label={system.label} onClick={() => pick(system)} tabIndex={tabIndex} title={system.key} />);

	return (
		<section className="fade-in mx-auto w-full max-w-4xl px-5 pb-20 sm:px-8">
			<div
				aria-label="Popular systems"
				className="cursor-grab overflow-hidden [mask-image:linear-gradient(to_right,transparent,black_28px,black_calc(100%-28px),transparent)] [touch-action:pan-y] active:cursor-grabbing"
				onBlurCapture={() => { pausedRef.current = false; }}
				onClickCapture={(event) => {
					if (movedRef.current > 6) {
						event.preventDefault();
						event.stopPropagation();
					}
					movedRef.current = 0;
				}}
				onFocusCapture={() => { pausedRef.current = true; }}
				onPointerCancel={() => { dragRef.current = null; }}
				onPointerDown={(event) => {
					if (event.pointerType === "mouse" && event.button !== 0) return;
					dragRef.current = { x: event.clientX, pos: offsetRef.current };
					movedRef.current = 0;
					try {
						event.currentTarget.setPointerCapture(event.pointerId);
					} catch {
						// Synthetic or already-released pointer; dragging still works via hover tracking.
					}
				}}
				onPointerLeave={() => { if (!dragRef.current) pausedRef.current = false; }}
				onPointerEnter={() => { pausedRef.current = true; }}
				onPointerMove={(event) => {
					const drag = dragRef.current;
					if (!drag) return;
					const dx = event.clientX - drag.x;
					movedRef.current = Math.max(movedRef.current, Math.abs(dx));
					offsetRef.current = wrap(drag.pos + dx);
					apply();
				}}
				onPointerUp={() => { dragRef.current = null; }}
			>
				<div className="flex w-max will-change-transform" ref={trackRef}>
					<div className="flex shrink-0 gap-2 pr-2" ref={groupRef}>
						{chips()}
					</div>
					<div aria-hidden="true" className="flex shrink-0 gap-2 pr-2">
						{chips(-1)}
					</div>
				</div>
			</div>
		</section>
	);
}
