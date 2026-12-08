import { writeFileSync } from 'node:fs';

// Seeded harmonic bundles converge into five parallel groups: conversation to record.
export function listeningField(seed = 1208, count = 35, amplitude = 1) {
  let state = seed >>> 0;
  const random = () => ((state = (1664525 * state + 1013904223) >>> 0) / 4294967296);
  return Array.from({ length: count }, (_, index) => {
    const group = Math.floor(index * 5 / count);
    const offset = (index - (count - 1) / 2) * 4.5;
    const phase = random() * .3;
    const points = Array.from({ length: 151 }, (_, step) => {
      const t = step / 150;
      const blend = Math.min(1, Math.max(0, (t - .48) / .4));
      const smooth = blend * blend * (3 - 2 * blend);
      const loose = 145 + offset + Math.sin(t * 10 + index * .075 + phase) * 54 * Math.sin(Math.PI * t) * amplitude;
      const ordered = 78 + group * 35 + (index % 7 - 3) * 1.4;
      return [Number((18 + t * 590).toFixed(2)), Number((loose * (1 - smooth) + ordered * smooth).toFixed(2))];
    });
    return { points, color: index % 8 === 0 ? '#d6bf8e' : index % 3 === 0 ? '#c0dfcc' : '#71a890', opacity: index % 3 === 0 ? .9 : .5 };
  });
}
const paths = listeningField().map(({points,color,opacity}) => `<path d="${points.map(([x,y],i)=>`${i?'L':'M'}${x},${y}`).join(' ')}" stroke="${color}" opacity="${opacity}"/>`).join('\n');
const nodes = Array.from({length:5},(_,i)=>`<circle cx="608" cy="${78+i*35}" r="3.5" fill="#d6bf8e"/>`).join('');
const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="640" height="300" viewBox="0 0 640 300"><g fill="none" stroke-width="1.05" stroke-linecap="round">${paths}</g><rect x="453" y="42" width="174" height="213" rx="12" fill="none" stroke="#a7cbb5" opacity=".4"/>${nodes}</svg>\n`;
writeFileSync(new URL('../src/assets/listening-field.svg',import.meta.url),svg);
// A small subset of the same geometry carries the moving light traces.
const traces = listeningField().filter((_, index) => index % 7 === 3).map(({ points }) => points.map(([x,y],i)=>`${i?'L':'M'}${x},${y}`).join(' '));
writeFileSync(new URL('../src/assets/listening-traces.json',import.meta.url), JSON.stringify(traces));
console.log('Generated listening-field.svg with seed 1208.');
