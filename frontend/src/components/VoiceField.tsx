import { useEffect, useRef } from "react";

// The illustration is independent of audio capture and patient data.
export function VoiceField() {
  const ref = useRef<HTMLCanvasElement>(null);
  useEffect(() => {
    const canvas = ref.current!;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    let frame = 0, last = -Infinity, width = 0, height = 0;
    const reduce = matchMedia("(prefers-reduced-motion: reduce)");
    const render = (time: number) => {
      if (!reduce.matches) frame = requestAnimationFrame(render);
      if (time - last < 42) return;
      last = time;
      const t = reduce.matches ? 0 : time * .00048;
      const w = width, h = height;
      if (!w || !h) return;
      ctx.clearRect(0, 0, w, h);
      const tau = Math.PI * 2;
      const arc = (x: number, u: number, j: number) => {
        const a = x * tau;
        const drift = .035 * Math.sin(t + a + 2.8*u);
        if (j === 0) return .51 + .19 * Math.cos(a * .94 + .38 + .38 * Math.sin(t*.7)) + .31 * (u-.5) * Math.sin(a*.77+1.4) + drift;
        if (j === 1) return .57 + .16 * Math.sin(a*1.04-1.6+u*.36) + .27*(u-.5)*Math.cos(a*.88+1.18) - drift;
        if (j === 2) return .57 + .17*Math.sin(a*.96-.43 + Math.cos(t*.8)*.29) + (.39*Math.cos(a*.67+.67)+.09)*(u-.5) + .03*Math.sin(t+a+u);
        return .72 + .125*Math.sin(a*1.12-.98+u*.6) - .22*(u-.5)*Math.sin(a*.6+.32)+drift;
      };
      // A quiet pulse behind the filaments.
      for (let i=0; i<w; i+=6) {
        const x=i/w, e=.5-.5*Math.cos(tau*x);
        const peak = Math.pow(.5+.5*Math.cos(x*29+t*.65),2);
        const mag = 1+e*(.15+.85*peak)*(6+Math.pow(.5+.5*Math.sin(i*53+t*1.5),1.2)*h*.125);
        ctx.fillStyle="rgba(66,125,236,"+(.08+.17*e)+")";
        ctx.beginPath();ctx.roundRect(i, h*.33-mag,2.4,mag*2,1.2);ctx.fill();
      }
      const colors = [["#61C5FF","#3A85FC","#5DD1FC"],["#6AA7FF","#5890FF","#506EF6"],["#194FEC","#2B8DFE","#2253EB"],["#6DE3F7","#769FFA","#70D4FC"]];
      colors.forEach((inks,j) => {
        const ink = ctx.createLinearGradient(0,0,w,h*.24);
        ink.addColorStop(0,inks[0]); ink.addColorStop(.52,inks[1]); ink.addColorStop(1,inks[2]);
        const n = j===2?96:62;
        for(let k=0;k<n;k++){
          const u=k/(n-1);
          ctx.beginPath();
          for(let i=0;i<=150;i++){
            const x=i/150;
            ctx.lineTo(x*w, h*arc(x,u,j));
          }
          ctx.lineWidth=j===2?1.12:.9;
          ctx.strokeStyle = k%8===7 ? "#fff" : ink;
          ctx.globalAlpha=(j===2?.95:j===3?.46:.54)*(.15+.78*Math.pow(1-u,.82));
          ctx.stroke();
        }
      });
      ctx.globalAlpha=1;
      for(let i=0;i<80;i++){
        const x=(i*.618034 + t*.021)%1;
        const y=arc(x,(i*17%35)/35,2)+.18*Math.sin(i*1.6+t*.43);
        ctx.fillStyle=i%3===0?"#ffffffc0":"#306efc54";
        ctx.beginPath();ctx.arc(w*x,h*y,i%5===1?1.6:1,0,tau);ctx.fill();
      }
    };
    const resize=()=>{
      cancelAnimationFrame(frame);
      const d=Math.min(devicePixelRatio||1,2);
      width=canvas.clientWidth;height=canvas.clientHeight;
      canvas.width=width*d;canvas.height=height*d;ctx.setTransform(d,0,0,d,0,0);
      last=-Infinity; render(performance.now());
    };
    const watcher=new ResizeObserver(resize);watcher.observe(canvas);
    reduce.addEventListener("change",resize);
    resize();
    return ()=>{watcher.disconnect();cancelAnimationFrame(frame);reduce.removeEventListener("change",resize)};
  },[]);
  return <canvas className="voice-field" ref={ref} aria-hidden="true"/>;
}
