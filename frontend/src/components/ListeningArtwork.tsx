import { useEffect, useRef, useState } from "react";
import listeningField from "../assets/listening-field.svg";
import traces from "../assets/listening-traces.json";

/** Abstract brand artwork; never represents live audio or patient data. */
export function ListeningArtwork({ animated = false }: { animated?: boolean }) {
  const container = useRef<HTMLDivElement>(null);
  const [visible, setVisible] = useState(false);
  const [reducedMotion, setReducedMotion] = useState(true);

  useEffect(() => {
    if (!animated || !container.current) return;
    const preference = window.matchMedia("(prefers-reduced-motion: reduce)");
    const syncPreference = () => setReducedMotion(preference.matches);
    let inView = false;
    const syncVisibility = () => setVisible(inView && !document.hidden);
    const observer = new IntersectionObserver(([entry]) => {
      inView = entry.isIntersecting;
      syncVisibility();
    }, { threshold: 0 });
    observer.observe(container.current);
    syncPreference();
    preference.addEventListener("change", syncPreference);
    document.addEventListener("visibilitychange", syncVisibility);
    return () => {
      observer.disconnect();
      preference.removeEventListener("change", syncPreference);
      document.removeEventListener("visibilitychange", syncVisibility);
    };
  }, [animated]);

  return <div ref={container} className="listening-composition" data-running={animated && visible && !reducedMotion}>
    <div className="listening-art" aria-hidden="true">
      <img src={listeningField} alt="" width="640" height="300" />
      {animated && <svg className="listening-flow" viewBox="0 0 640 300" fill="none" focusable="false">
        {traces.map((d, index) => <g key={index} style={{ animationDelay: `${-index * 2.4}s` }}>
          <path className="listening-trail" d={d} pathLength="1000" />
          <path className="listening-point" d={d} pathLength="1000" />
        </g>)}
      </svg>}
      <div className="listening-stages"><span>倾听对话</span><span>整理线索</span><span>核对成文</span></div>
    </div>
  </div>;
}
