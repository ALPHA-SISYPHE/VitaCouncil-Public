import { useId } from 'react';
import type { ExpertId } from '../types';

// One original illustration with a distinct accessory for each specialist.
export function GuideArt({ expert }: { expert?: ExpertId }) {
  const id = useId();
  const fill = (key: string) => 'url(#' + id + key + ')';
  const colors = expert === 'risk_auditor' ? ['#d5f1ff', '#83c9ee', '#2b6491']
    : expert === 'fitness_schedule' ? ['#eee6ff', '#af94f4', '#634799']
    : expert === 'nutritionist' ? ['#ffedcd', '#fac370', '#a45614']
    : ['#d7f5d9', '#64dfbc', '#078774'];
  return (
    <svg className="guide-art" viewBox="0 0 144 80" aria-hidden>
      <defs>
        <linearGradient id={id+'s'} x2="0.5" y2="1">
          <stop stopColor={colors[0]} /><stop offset="1" stopColor={colors[1]} stopOpacity=".65" />
        </linearGradient>
        <radialGradient id={id+'b'} cx=".35" cy=".22" r=".8">
          <stop offset=".33" stopColor="white" /><stop offset=".78" stopColor="#ebf3ee"/>
          <stop offset="1" stopColor="#a2c6c1" />
        </radialGradient>
        <linearGradient id={id+'d'} x1=".15" y1="0" x2=".8" y2="1">
          <stop stopColor="#466061" /><stop offset=".55" stopColor="#112e34" /><stop offset="1" stopColor="#0d222b" />
        </linearGradient>
        <linearGradient id={id+'l'} x2="1" y2="1">
          <stop stopColor={colors[1]} /><stop offset="1" stopColor={colors[2]} />
        </linearGradient>
        <linearGradient id={id+'leaf'} x2=".4" y2="1">
          <stop stopColor="#a7ed64" /><stop offset="1" stopColor="#039762" />
        </linearGradient>
      </defs>
      <rect width="144" height="80" fill={fill('s')} />
      <circle cx="14" cy="85" r="43" fill="#fff" opacity=".22" />
      <circle cx="135" cy="79" r="51" fill="#fff" opacity=".2" />
      <g stroke="white" strokeWidth="2" strokeLinecap="round" opacity=".89">
        <path d="M20 26h7m-3.5-3.5v7m90-15h9m-4.5-4.5v9" />
        <circle cx="34" cy="13" r="1" /><circle cx="124" cy="46" r="1.4" />
      </g>
      <ellipse cx="72" cy="84" rx="27" ry="26" fill={fill('b')} />
      <path d="M52 71Q72 78 92 71" fill="none" stroke={colors[2]} strokeWidth="4"/>
      <g transform="rotate(-7,72,44)">
        <path d="M70 20Q70 7 57 5Q57 17 70 20M71 20Q70 3 90 4Q88 18 71 20" fill={fill('leaf')} />
        <rect x="32" y="34" width="80" height="24" rx="9" fill={fill('l')}/>
        <rect x="37" y="17" width="70" height="54" rx="24" fill={fill('b')}/>
        <rect x="45" y="27" width="54" height="36" rx="16" fill={fill('d')} />
        <path d="M50 39Q52 30 64 30h12" fill="none" stroke="#fff" opacity=".22" strokeWidth="2" strokeLinecap="round"/>
        <g fill="#98ffdf" className="guide-eyes">
          <rect x="59" y="39" rx="2.8" width="5.6" height="10"/>
          <rect x="82" y="39" rx="2.8" width="5.6" height="10"/>
        </g>
        <path d="M70 50q3 4 7 0" stroke="#98ffdf" strokeWidth="2" strokeLinecap="round" fill="none" />
        <path d="M56 50h5m25 0h5" stroke="#ffaa95" strokeWidth="2" opacity=".7" strokeLinecap="round" />
      </g>
      <g transform="rotate(24,108,64)">
        <rect x="98" y="51" width="18" height="29" rx="9" fill={fill('b')}/>
        <rect x="98" y="66" width="18" height="5" rx="2" fill={fill('l')}/>
      </g>
      {expert === 'risk_auditor' && <path d="M28 50v16m-8-8h16" stroke={colors[2]} strokeWidth="5" strokeLinecap="round"/>}
      {expert === 'nutritionist' && <g><circle cx="32" cy="64" r="10" fill="#fc785c"/><path d="M32 57q0-10 10-9-2 10-10 9" fill="#459353"/></g>}
      {expert === 'fitness_schedule' && <path d="M30 45 18 60h9l-3 13 14-17h-9Z" fill={colors[2]}/>}
    </svg>
  );
}
