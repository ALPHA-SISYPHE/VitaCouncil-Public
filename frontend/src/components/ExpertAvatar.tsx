import { EXPERTS, getExpertMeta } from '../constants';
import type { ExpertId } from '../types';

interface ExpertAvatarProps {
  expertId: ExpertId;
  size?: number;
  muted?: boolean;
  ring?: boolean;
  className?: string;
}

export function ExpertAvatar({ expertId, size = 42, muted = false, ring = true, className = '' }: ExpertAvatarProps) {
  const meta = getExpertMeta(expertId);
  const Icon = meta.Icon;
  return (
    <span
      className={`expert-avatar ${className}`}
      style={{
        width: size,
        height: size,
        background: muted ? meta.softColor : meta.gradient,
        color: muted ? meta.color : '#fff',
        boxShadow: ring ? `0 0 0 ${Math.max(2, Math.round(size * 0.07))}px rgba(255,255,255,.92), 0 8px 18px ${meta.color}26` : 'none',
      }}
      aria-hidden="true"
    >
      <Icon size={Math.max(16, Math.round(size * 0.48))} strokeWidth={2.1} />
    </span>
  );
}

export function ExpertStack({ size = 56 }: { size?: number }) {
  return (
    <div className="expert-stack" style={{ width: size * 2.2, height: size * 1.25 }}>
      {EXPERTS.map((expert, index) => (
        <span
          key={expert.id}
          className="expert-stack-item"
          style={{
            transform: `translate(${index * size * 0.62}px, ${index === 1 ? 0 : size * 0.12}px) rotate(${index === 0 ? -6 : index === 2 ? 6 : 0}deg)`,
            zIndex: index === 1 ? 3 : 2,
          }}
        >
          <ExpertAvatar expertId={expert.id} size={size} />
        </span>
      ))}
    </div>
  );
}
